"""Scheduled sending: time parsing (unit) and the full flow against Dovecot + aiosmtpd (end to end)."""

from __future__ import annotations

import json
import smtplib
from datetime import UTC, datetime, timedelta

import pytest

from icloud_domain_mail import scheduler as sched
from icloud_domain_mail.config import SendPolicy
from icloud_domain_mail.guard import SendBlocked
from icloud_domain_mail.scheduler import ScheduleError, parse_send_at
from icloud_domain_mail.service import MailService
from icloud_domain_mail.smtp import send_raw

from .conftest import parse
from .test_e2e import incoming

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


# -- unit: times ---------------------------------------------------------------
def test_send_at_with_iana_zone_and_offset():
    utc, zone = parse_send_at("2026-12-22T09:00", "Europe/London", now=NOW)
    assert utc == datetime(2026, 12, 22, 9, 0, tzinfo=UTC) and zone == "Europe/London"
    utc, _ = parse_send_at("2026-12-22T09:00", "Australia/Melbourne", now=NOW)
    assert utc == datetime(2026, 12, 21, 22, 0, tzinfo=UTC)  # AEDT is UTC+11 in December
    utc, zone = parse_send_at("2026-12-22T09:00+08:00", None, now=NOW)
    assert utc == datetime(2026, 12, 22, 1, 0, tzinfo=UTC) and zone == "UTC+0800"
    assert parse_send_at("2026-12-22T01:00Z", None, now=NOW)[0] == datetime(2026, 12, 22, 1, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("send_at", "zone", "match"),
    [
        ("2026-12-22T09:00", None, "no time zone"),
        ("next tuesday", "Europe/London", "ISO 8601"),
        ("2026-12-22T09:00", "Mars/Olympus", "unknown timezone"),
        ("2026-12-19T09:00", "UTC", "in the past"),
        ("2027-03-01T09:00", "UTC", "60 days"),
    ],
)
def test_send_at_refusals(send_at, zone, match):
    with pytest.raises(ScheduleError, match=match):
        parse_send_at(send_at, zone, now=NOW)


def test_local_view():
    assert sched.local_view("2026-12-22T09:00:00+00:00", "Europe/London") == "Tue 2026-12-22 09:00 Europe/London"
    assert sched.local_view("2026-12-22T01:00:00+00:00", "UTC+0800") == "Tue 2026-12-22 09:00 UTC+0800"


def test_store_rejects_path_like_ids(tmp_path):
    store = sched.ScheduleStore(tmp_path)
    for bad in ("../x", "sch_../../etc", "nope"):
        with pytest.raises(ScheduleError):
            store.get(bad)


# -- end to end ----------------------------------------------------------------
def _svc(mailserver, name: str, **policy) -> MailService:
    return MailService(
        mailserver.settings(send=SendPolicy(enabled=True, **policy), state_dir=mailserver.root / f"state-{name}")
    )


def _soon(minutes: int = 30) -> tuple[str, datetime]:
    when = (datetime.now(UTC) + timedelta(minutes=minutes)).replace(second=0, microsecond=0)
    return when.isoformat(), when


def test_schedule_then_send_at_time(mailserver):
    svc = _svc(mailserver, "sched-basic")
    send_at, when = _soon()
    before = len(mailserver.received)
    out = svc.schedule_message(
        send_at=send_at,
        to=["Prof <prof@uni.edu>"],
        bcc=["me-copy@example.com"],
        subject="Scheduled hello",
        body="Hi, scheduled.",
        uploads=[{"filename": "note.txt", "content_base64": "aGVsbG8=", "content_type": "text/plain"}],
    )
    assert out["schedule_status"] == "scheduled" and out["status"].startswith("scheduled")
    assert out["attachments"] == ["note.txt"] and out["bcc"] == ["me-copy@example.com"]
    sid = out["id"]
    assert len(mailserver.received) == before  # nothing sent at scheduling time

    assert svc.run_due_scheduled(now=when - timedelta(minutes=1)) == []
    assert len(mailserver.received) == before
    assert [i["id"] for i in svc.list_scheduled()["scheduled"]] == [sid]

    done = svc.run_due_scheduled(now=when + timedelta(seconds=30))
    assert [d["status"] for d in done] == ["sent"]
    env_from, rcpts, raw = mailserver.received[-1]
    assert env_from == "me@beichen.li"
    assert sorted(rcpts) == ["me-copy@example.com", "prof@uni.edu"]
    sent = parse(raw)
    assert "Bcc" not in sent
    assert sent["Message-ID"] == out["message_id"]
    assert abs(sent["Date"].datetime - (when + timedelta(seconds=30))) < timedelta(seconds=2)  # date of sending
    assert svc.search("sent", subject="Scheduled hello")["returned"] == 1

    # finished: not sent again, hidden from the default list, shown with include_finished
    assert svc.run_due_scheduled(now=when + timedelta(minutes=5)) == []
    assert len(mailserver.received) == before + 1
    assert svc.list_scheduled()["count"] == 0
    assert svc.list_scheduled(include_finished=True)["scheduled"][0]["status"] == "sent"
    with pytest.raises(ScheduleError, match="only messages still 'scheduled'"):
        svc.cancel_scheduled(sid)


def test_scheduled_reply_threads_and_marks_answered(mailserver):
    svc = _svc(mailserver, "sched-reply")
    raw, mid = incoming("Scheduled reply test", sender="Prof. X <x@uni.edu>")
    mailserver.deliver(raw)
    orig = svc.search("INBOX", subject="Scheduled reply test")["messages"][0]
    send_at, when = _soon()
    out = svc.schedule_message(send_at=send_at, body="Thank you, Professor.", reply_to_id=orig["id"])
    assert out["in_reply_to"] == mid and out["subject"] == "Re: Scheduled reply test"
    assert svc.run_due_scheduled(now=when)[0]["status"] == "sent"
    delivered = parse(mailserver.received[-1][2])
    assert delivered["In-Reply-To"] == mid and mid in delivered["References"]
    assert mailserver.received[-1][1] == ["x@uni.edu"]
    assert svc.search("INBOX", subject="Scheduled reply test")["messages"][0]["answered"] is True


def test_schedule_draft_and_cancel_back_to_drafts(mailserver):
    svc = _svc(mailserver, "sched-draft")
    d = svc.create_draft(to=["a@uni.edu"], bcc=["b@uni.edu"], subject="Draft to schedule", body="Draft body")
    send_at, when = _soon()
    out = svc.schedule_draft(d["draft_id"], send_at, None)
    assert out["draft_removed"] == d["draft_id"]
    assert svc.search("drafts", subject="Draft to schedule")["returned"] == 0

    cancelled = svc.cancel_scheduled(out["id"])
    assert cancelled["status"].startswith("cancelled") and cancelled["draft_id"]
    back = svc.search("drafts", subject="Draft to schedule")["messages"]
    assert len(back) == 1
    folder, _, uid = back[0]["id"].rsplit(":", 2)
    with svc.session() as imap:
        imap.select(folder)
        restored = parse(imap.fetch_message(int(uid)).data)
    assert restored["Bcc"] == "b@uni.edu" and restored["To"] == "a@uni.edu"
    before = len(mailserver.received)
    assert svc.run_due_scheduled(now=when + timedelta(minutes=1)) == []
    assert len(mailserver.received) == before


def test_schedule_refused_when_sending_off_or_not_allowed(mailserver):
    off = MailService(mailserver.settings(state_dir=mailserver.root / "state-sched-off"))
    send_at, _ = _soon()
    with pytest.raises(SendBlocked, match="disabled"):
        off.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="s", body="b")
    svc = _svc(mailserver, "sched-allow", allow_recipients=("@uni.edu",))
    with pytest.raises(SendBlocked, match="allow-list"):
        svc.schedule_message(send_at=send_at, to=["stranger@example.com"], subject="s", body="b")
    assert svc.list_scheduled()["count"] == 0


def test_idempotency_key_schedules_once(mailserver):
    svc = _svc(mailserver, "sched-idem")
    send_at, _ = _soon()
    first = svc.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="once", body="b", idempotency_key="k")
    second = svc.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="once", body="b", idempotency_key="k")
    assert second["id"] == first["id"] and "not scheduled again" in second["status"]
    assert svc.list_scheduled()["count"] == 1


def test_late_message_is_held_not_sent(mailserver):
    svc = _svc(mailserver, "sched-late")
    send_at, when = _soon()
    out = svc.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="late one", body="b")
    before = len(mailserver.received)
    done = svc.run_due_scheduled(now=when + timedelta(hours=4))
    assert [d["status"] for d in done] == ["late"] and "schedule it again" in done[0]["error"]
    assert len(mailserver.received) == before
    assert svc.schedule.get(out["id"])["status"] == "late"


def test_connection_error_is_retried_then_sent(mailserver):
    calls = {"n": 0}

    def flaky(settings, password, env_from, rcpts, raw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise smtplib.SMTPConnectError(421, b"try later")
        return send_raw(settings, password, env_from, rcpts, raw)

    settings = mailserver.settings(send=SendPolicy(enabled=True), state_dir=mailserver.root / "state-sched-retry")
    svc = MailService(settings, sender=flaky)
    send_at, when = _soon()
    out = svc.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="retry me", body="b")
    assert svc.run_due_scheduled(now=when) == []
    meta = svc.schedule.get(out["id"])
    assert meta["status"] == "scheduled" and "SMTPConnectError" in meta["error"]
    assert svc.run_due_scheduled(now=when + timedelta(minutes=1)) == []  # waits for next_try
    done = svc.run_due_scheduled(now=when + timedelta(minutes=6))
    assert done[0]["status"] == "sent" and done[0]["attempts"] == 2 and calls["n"] == 2


def test_ambiguous_error_is_uncertain_and_never_retried(mailserver):
    calls = {"n": 0}

    def dropped(*_args):
        calls["n"] += 1
        raise smtplib.SMTPServerDisconnected("connection lost after DATA")

    settings = mailserver.settings(send=SendPolicy(enabled=True), state_dir=mailserver.root / "state-sched-unc")
    svc = MailService(settings, sender=dropped)
    send_at, when = _soon()
    svc.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="maybe sent", body="b")
    done = svc.run_due_scheduled(now=when)
    assert done[0]["status"] == "uncertain" and "Sent Messages" in done[0]["error"]
    assert svc.run_due_scheduled(now=when + timedelta(minutes=10)) == [] and calls["n"] == 1


def test_daily_cap_at_send_time_fails_cleanly(mailserver):
    svc = _svc(mailserver, "sched-cap", max_per_day=1)
    svc.send_message(to=["a@uni.edu"], subject="uses the cap", body="b")
    send_at, when = _soon()
    svc.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="over the cap", body="b")
    done = svc.run_due_scheduled(now=when)
    assert done[0]["status"] == "failed" and "daily send limit" in done[0]["error"]


def test_claimed_item_is_sent_by_one_process_only(mailserver):
    a = _svc(mailserver, "sched-shared")
    b = MailService(a.settings)  # a second server process with the same state directory
    send_at, when = _soon()
    out = a.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="only once", body="b")
    import os

    assert a.schedule.claim(out["id"])  # another process holds it
    claim = a.schedule.dir / f"{out['id']}.claim"
    os.utime(claim, (when.timestamp(), when.timestamp()))
    before = len(mailserver.received)
    assert b.run_due_scheduled(now=when) == []
    assert len(mailserver.received) == before
    with pytest.raises(ScheduleError, match="being sent"):
        b.cancel_scheduled(out["id"])
    # a claim that nobody finished (the process died before sending) ends as failed, never sent
    done = b.run_due_scheduled(now=when + timedelta(minutes=11))
    assert done[0]["status"] == "failed" and "nothing was sent" in done[0]["error"]
    assert len(mailserver.received) == before


def test_crash_during_send_becomes_uncertain(mailserver):
    svc = _svc(mailserver, "sched-crash")
    send_at, when = _soon()
    out = svc.schedule_message(send_at=send_at, to=["a@uni.edu"], subject="crashed", body="b")
    path = svc.schedule.dir / f"{out['id']}.json"
    meta = json.loads(path.read_text())
    meta.update(status="sending", updated_at=(when - timedelta(minutes=30)).isoformat())
    path.write_text(json.dumps(meta))
    done = svc.run_due_scheduled(now=when)
    assert done[0]["status"] == "uncertain"


def test_tools_take_send_at(mailserver, monkeypatch):
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError

    from icloud_domain_mail import server

    svc = _svc(mailserver, "sched-tools")
    monkeypatch.setattr(server, "_service", svc)
    send_at, _ = _soon(120)
    before = len(mailserver.received)
    res = asyncio.run(
        server.mcp.call_tool(
            "send_message",
            {"to": ["a@uni.edu"], "subject": "via tool", "body": "b", "send_at": send_at[:16], "timezone": "UTC"},
        )
    )
    assert "scheduled" in str(res) and len(mailserver.received) == before
    listed = asyncio.run(server.mcp.call_tool("list_scheduled", {}))
    assert "via tool" in str(listed)
    with pytest.raises(ToolError, match="no time zone"):
        asyncio.run(
            server.mcp.call_tool("send_message", {"to": ["a@uni.edu"], "body": "b", "send_at": "2030-01-01T09:00"})
        )
    sid = svc.list_scheduled()["scheduled"][0]["id"]
    out = asyncio.run(server.mcp.call_tool("cancel_scheduled", {"schedule_id": sid, "keep_as_draft": False}))
    assert "cancelled" in str(out)
