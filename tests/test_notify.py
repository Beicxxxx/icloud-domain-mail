"""Unit tests for new-mail cursors, notices and the headers-only fallback (no mail server needed)."""

from __future__ import annotations

import json
import logging

import pytest

from icloud_domain_mail.config import ConfigError
from icloud_domain_mail.cursors import CursorStore, check_consumer
from icloud_domain_mail.imap import Fetched, ImapSession, looks_headers_only
from icloud_domain_mail.notify import NotifySettings, format_notice, load_notify_settings, send_notice


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("ICLOUD_NOTIFY_ENABLED", "ICLOUD_NOTIFY_NTFY_URL", "ICLOUD_NOTIFY_TELEGRAM_CHAT_ID", "TG_TOKEN"):
        monkeypatch.delenv(k, raising=False)


# -- cursors ------------------------------------------------------------------
def test_cursor_store_round_trip(tmp_path):
    store = CursorStore(tmp_path)
    assert store.get("assistant", "INBOX") is None
    store.set("assistant", "INBOX", 7, 120)
    store.set("push", "INBOX", 7, 99)
    assert store.get("assistant", "INBOX") == (7, 120)
    assert CursorStore(tmp_path).get("push", "INBOX") == (7, 99)


def test_cursor_store_survives_a_damaged_file(tmp_path):
    (tmp_path / "new_mail_cursors.json").write_text("{not json")
    store = CursorStore(tmp_path)
    assert store.get("assistant", "INBOX") is None
    store.set("assistant", "INBOX", 1, 2)
    assert json.loads((tmp_path / "new_mail_cursors.json").read_text())["assistant"]["INBOX"] == [1, 2]


@pytest.mark.parametrize("bad", ["", "has space", "a/b", "x" * 41])
def test_consumer_names_are_checked(bad):
    with pytest.raises(ValueError):
        check_consumer(bad)


# -- headers-only fallback (iCloud returns only the header for some older mail) ----
def test_looks_headers_only():
    head = b"From: a@b.c\r\nSubject: hi\r\n\r\n"
    assert looks_headers_only(Fetched(uid=1, flags=(), size=5000, data=head))
    assert not looks_headers_only(Fetched(uid=1, flags=(), size=len(head) + 10, data=head))
    assert not looks_headers_only(Fetched(uid=1, flags=(), size=5000, data=head + b"body text"))
    assert not looks_headers_only(Fetched(uid=1, flags=(), size=None, data=head))


class FakeConn:
    def __init__(self, second):
        self.second = second
        self.calls = []

    def uid(self, cmd, uid, spec):
        self.calls.append(spec)
        if "BODY.PEEK[]" in spec:
            return "OK", [
                (b"1 (UID 5 FLAGS () RFC822.SIZE 4000 BODY[] {30}", b"From: a@b.c\r\nSubject: hi\r\n\r\n"),
                b")",
            ]
        return "OK", self.second


def _session(conn):
    s = ImapSession("h", 993, "l", "p")
    s.conn = conn
    return s


def test_fetch_message_retries_header_and_text():
    conn = FakeConn(
        [
            (b"1 (UID 5 BODY[HEADER] {30}", b"From: a@b.c\r\nSubject: hi\r\n\r\n"),
            (b" BODY[TEXT] {12}", b"Hello there\n"),
            b")",
        ]
    )
    rec = _session(conn).fetch_message(5)
    assert rec.data.endswith(b"Hello there\n") and not rec.incomplete
    assert len(conn.calls) == 2


def test_fetch_message_marks_incomplete_when_retry_fails():
    rec = _session(FakeConn([b"1 (UID 5)"])).fetch_message(5)
    assert rec.incomplete


# -- notices ------------------------------------------------------------------
def test_format_notice_batches_and_cleans():
    msgs = [{"from": f'"Prof {i}" <p{i}@uni.edu>', "subject": f"Re: offer {i}\r\nBcc: x"} for i in range(7)]
    title, body = format_notice(msgs, include_subject=True)
    assert title == "7 new emails"
    lines = body.splitlines()
    assert lines[0] == "Prof 0: Re: offer 0 Bcc: x" and lines[-1] == "+2 more" and len(lines) == 6
    title, body = format_notice(msgs[:1], include_subject=False)
    assert (title, body) == ("1 new email", "Prof 0")


def test_send_notice_to_ntfy_and_telegram(monkeypatch):
    monkeypatch.setenv("TG_TOKEN", "123:secret")
    sent = []
    ns = NotifySettings(
        enabled=True, ntfy_url="https://ntfy.sh/topic-abc", telegram_token_env="TG_TOKEN", telegram_chat_id="42"
    )
    assert send_notice(ns, "1 new email", "王老师: 面试安排", post=lambda u, d, h: sent.append((u, d, h))) == []
    assert sent[0][0] == "https://ntfy.sh/topic-abc" and sent[0][1] == "王老师: 面试安排".encode()
    assert sent[0][2]["Title"] == "1 new email"
    assert sent[1][0] == "https://api.telegram.org/bot123:secret/sendMessage"
    assert json.loads(sent[1][1]) == {
        "chat_id": "42",
        "text": "1 new email\n王老师: 面试安排",
        "disable_web_page_preview": True,
    }


def test_send_notice_failures_are_reported_without_the_token(monkeypatch, caplog):
    monkeypatch.setenv("TG_TOKEN", "123:secret")
    ns = NotifySettings(
        enabled=True, ntfy_url="https://ntfy.sh/t", telegram_token_env="TG_TOKEN", telegram_chat_id="42"
    )

    def boom(url, data, headers):
        raise OSError(f"cannot reach {url}")

    with caplog.at_level(logging.WARNING):
        assert send_notice(ns, "t", "b", post=boom) == ["ntfy", "telegram"]
    assert "secret" not in caplog.text


def test_missing_telegram_token_is_a_failure():
    ns = NotifySettings(enabled=True, telegram_token_env="TG_TOKEN", telegram_chat_id="42")
    assert send_notice(ns, "t", "b", post=lambda *a: None) == ["telegram"]


def test_notify_config(tmp_path, monkeypatch):
    p = tmp_path / "c.toml"
    p.write_text(
        '[notify]\nenabled = true\nntfy_url = "https://ntfy.sh/abc"\nfolders = ["INBOX", "申博"]\n', encoding="utf-8"
    )
    ns = load_notify_settings(p)
    assert ns.channels == ["ntfy"] and ns.folders == ("INBOX", "申博")
    p.write_text("[notify]\nenabled = true\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="no channel"):
        load_notify_settings(p)
    monkeypatch.setenv("ICLOUD_NOTIFY_TELEGRAM_CHAT_ID", "42")
    ns = load_notify_settings(p)
    assert ns.channels == ["telegram"] and ns.telegram_token_env == "TELEGRAM_BOT_TOKEN"
    p.write_text('[notify]\nntfy_url = "http://ntfy.sh/abc"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="https"):
        load_notify_settings(p)
    p.write_text("[notify]\npoll_seconds = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="at least 10"):
        load_notify_settings(p)
    assert not load_notify_settings(tmp_path / "missing.toml").enabled
