"""End-to-end tests for new-mail checks, all-folder search and the push watcher (Dovecot)."""

from __future__ import annotations

import threading
import time

import pytest

from icloud_domain_mail.notify import NotifySettings, Watcher
from icloud_domain_mail.service import MailService

from .test_e2e import incoming


@pytest.fixture
def fresh(mailserver, tmp_path):
    """A service with its own state folder, so cursors start empty."""
    return MailService(mailserver.settings(state_dir=tmp_path))


def test_check_new_mail_reports_each_message_once(mailserver, fresh):
    first = fresh.check_new_mail()
    assert first["messages"] == [] and first["folders"][0]["status"] == "started watching"
    for i in range(2):
        raw, _ = incoming(f"New arrival {i}", sender=f"n{i}@lab.org", date=f"Mon, 14 Dec 2026 1{i}:00:00 +1100")
        mailserver.deliver(raw)
    peek = fresh.check_new_mail(advance=False)
    assert [m["subject"] for m in peek["messages"]] == ["New arrival 1", "New arrival 0"]
    got = fresh.check_new_mail()
    assert len(got["messages"]) == 2 and not any(m["seen"] for m in got["messages"])
    assert fresh.check_new_mail()["messages"] == []
    # Another consumer keeps its own place.
    assert fresh.check_new_mail(consumer="routine-2")["folders"][0]["status"] == "started watching"


def test_check_new_mail_pages_without_losing_mail(mailserver, fresh):
    fresh.check_new_mail(consumer="pager")
    for i in range(3):
        raw, _ = incoming(f"Paged {i}", sender="p@lab.org")
        mailserver.deliver(raw)
    a = fresh.check_new_mail(consumer="pager", max_messages=2)
    assert len(a["messages"]) == 2 and a["folders"][0]["more"]
    b = fresh.check_new_mail(consumer="pager", max_messages=2)
    assert len(b["messages"]) == 1 and not b["folders"][0]["more"]
    assert {m["subject"] for m in a["messages"] + b["messages"]} == {"Paged 0", "Paged 1", "Paged 2"}


def test_search_all_folders_skips_junk(mailserver, fresh):
    for folder in ("INBOX", "Archive", "Sent Messages", "Junk"):
        raw, _ = incoming(f"Everywhere {folder}", sender="all@lab.org")
        mailserver.deliver(raw, folder=folder)
    res = fresh.search("all", subject="Everywhere")
    folders = {m["folder"] for m in res["messages"]}
    assert folders == {"INBOX", "Archive", "Sent Messages"}
    assert "Junk" not in res["folders_searched"]
    one = fresh.search("all", subject="Everywhere", limit=1)
    assert one["returned"] == 1 and one["next_offset"] == 1
    # ids from an all-folder search open the right message
    assert fresh.get_message(res["messages"][0]["id"])["subject"].startswith("Everywhere")


def test_watcher_announces_new_mail_but_not_own(mailserver, fresh):
    posts = []
    ns = NotifySettings(enabled=True, ntfy_url="https://ntfy.example/topic")
    w = Watcher(fresh.settings, ns, service=fresh, post=lambda u, d, h: posts.append(d.decode()))
    assert w.check_once() == 0  # starts watching
    raw, _ = incoming("Interview invitation", sender="HR <hr@company.example>")
    mailserver.deliver(raw)
    raw, _ = incoming("Note to self", sender="Beichen Li <me@beichen.li>")
    mailserver.deliver(raw)
    assert w.check_once() == 1
    assert posts == ["HR: Interview invitation"]
    assert w.check_once() == 0


def test_wait_for_change_sees_new_mail(mailserver, fresh):
    with fresh.session() as imap:
        imap.select("INBOX")
        raw, _ = incoming("Wake up", sender="w@lab.org")
        t = threading.Timer(1.0, mailserver.deliver, args=(raw,))
        t.start()
        start = time.monotonic()
        changed = imap.wait_for_change(4)
        t.join()
        assert changed
        assert time.monotonic() - start < 4.5


def test_watcher_loop_runs_and_stops(mailserver, tmp_path):
    svc = MailService(mailserver.settings(state_dir=tmp_path))
    posts = []
    # Shorter than the config allows, to keep the test quick.
    ns = NotifySettings(enabled=True, ntfy_url="https://ntfy.example/topic", poll_seconds=1, idle_seconds=2)
    w = Watcher(svc.settings, ns, service=svc, post=lambda u, d, h: posts.append(d.decode()))
    th = threading.Thread(target=w.run, daemon=True)
    th.start()
    time.sleep(1.5)
    raw, _ = incoming("Loop test", sender="loop@lab.org")
    mailserver.deliver(raw)
    deadline = time.monotonic() + 8
    while not posts and time.monotonic() < deadline:
        time.sleep(0.2)
    w.stop.set()
    assert posts == ["loop@lab.org: Loop test"]


def test_check_new_mail_tool_keeps_push_for_the_notifier(mailserver, monkeypatch, tmp_path):
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError

    from icloud_domain_mail import server

    monkeypatch.setattr(server, "_service", MailService(mailserver.settings(state_dir=tmp_path)))
    res = asyncio.run(server.mcp.call_tool("check_new_mail", {"consumer": "hourly"}))
    assert "started watching" in str(res)
    with pytest.raises(ToolError, match="phone notifier"):
        asyncio.run(server.mcp.call_tool("check_new_mail", {"consumer": "push"}))
