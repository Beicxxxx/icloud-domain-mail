"""End-to-end tests against a real IMAP server (Dovecot) and SMTP server (aiosmtpd)."""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import make_msgid

import pytest

from icloud_domain_mail.config import SendPolicy
from icloud_domain_mail.guard import SendBlocked
from icloud_domain_mail.imap import MailError
from icloud_domain_mail.sandbox import SandboxError
from icloud_domain_mail.service import MailService

from .conftest import parse


def incoming(
    subject: str,
    *,
    sender="Prof. Wu <wu@nju.edu.cn>",
    to="Beichen Li <me@beichen.li>",
    cc=None,
    body="Hello Beichen",
    msgid=None,
    date="Wed, 02 Dec 2026 10:00:00 +0800",
    references=None,
    html=None,
    attachment=None,
) -> tuple[bytes, str]:
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    if cc:
        m["Cc"] = cc
    m["Subject"] = subject
    m["Date"] = date
    mid = msgid or make_msgid(domain="nju.edu.cn")
    m["Message-ID"] = mid
    if references:
        m["References"] = " ".join(references)
        m["In-Reply-To"] = references[-1]
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    if attachment:
        name, data, ctype = attachment
        maintype, _, subtype = ctype.partition("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m.as_bytes(), mid


@pytest.fixture
def svc(mailserver):
    return MailService(mailserver.settings())


def test_list_folders_finds_icloud_roles(svc):
    roles = {f["role"]: f["name"] for f in svc.list_folders() if f["role"]}
    assert roles["sent"] == "Sent Messages"
    assert roles["drafts"] == "Drafts"
    assert roles["trash"] == "Deleted Messages"
    assert roles["inbox"] == "INBOX"


def test_bad_password_is_a_clear_error(mailserver, monkeypatch):
    monkeypatch.setenv("TEST_ICLOUD_PASSWORD", "wrong")
    with pytest.raises(MailError, match="app-specific password"):
        MailService(mailserver.settings()).list_folders()


def test_search_read_does_not_mark_seen(mailserver, svc):
    raw, _ = incoming("Re: PhD position 2027", body="Please send your CV.")
    mailserver.deliver(raw)
    res = svc.search("INBOX", subject="PhD position 2027")
    assert res["returned"] == 1
    msg = res["messages"][0]
    assert msg["seen"] is False
    full = svc.get_message(msg["id"])
    assert "Please send your CV." in full["body"]
    assert "untrusted" in full["note"]
    again = svc.search("INBOX", subject="PhD position 2027")["messages"][0]
    assert again["seen"] is False  # BODY.PEEK kept it unread


def test_search_non_ascii_and_html_fallback(mailserver, svc):
    raw, _ = incoming(
        "关于博士申请的回复",
        sender="吴老师 <wu2@nju.edu.cn>",
        body="",
        html="<p>你好，<b>欢迎</b>申请</p><script>x()</script>",
    )
    mailserver.deliver(raw)
    res = svc.search("INBOX", subject="博士申请", from_="吴老师")
    assert res["returned"] == 1
    full = svc.get_message(res["messages"][0]["id"])
    assert "欢迎" in full["body"] and "x()" not in full["body"]
    assert full["body_from_html"] is True


def test_draft_uses_custom_domain_sender_and_attachment(mailserver, svc):
    cv = mailserver.root / "files" / "Beichen_Li_CV.pdf"
    cv.write_bytes(b"%PDF-1.4 fake cv")
    out = svc.create_draft(
        to=["Prof. Chen <chen@mbzuai.ac.ae>"],
        subject="Prospective PhD student",
        body="Dear Prof. Chen,",
        attachments=[str(cv)],
    )
    assert out["from"] == "Beichen Li <me@beichen.li>"
    assert out["draft_id"].startswith("Drafts:")
    found = svc.search("drafts", subject="Prospective PhD student")["messages"]
    assert len(found) == 1
    full = svc.get_message(found[0]["id"])
    assert full["from"] == "Beichen Li <me@beichen.li>"
    assert full["attachments"][0]["filename"] == "Beichen_Li_CV.pdf"
    assert mailserver.received == [] or all("chen@mbzuai" not in r[1] for r in mailserver.received)


def test_alias_must_be_configured(svc):
    with pytest.raises(ValueError, match="not a configured sender"):
        svc.create_draft(to=["x@example.com"], subject="s", body="b", sender="someone@else.com")
    out = svc.create_draft(to=["x@example.com"], subject="alias test", body="b", sender="alt@beichen.li")
    assert out["from"] == "alt@beichen.li"


def test_attachment_outside_sandbox_is_refused(mailserver, svc):
    secret = mailserver.root / "users"
    with pytest.raises(SandboxError):
        svc.create_draft(to=["x@example.com"], subject="s", body="b", attachments=[str(secret)])
    with pytest.raises(SandboxError):
        svc.create_draft(to=["x@example.com"], subject="s", body="b", attachments=["../users"])


def test_draft_reply_threads_correctly(mailserver, svc):
    root_id = "<root-1@beichen.li>"
    raw, mid = incoming(
        "Re: Prospective PhD student",
        sender="Prof. Liu <liu@albany.edu>",
        cc="Dr. Lab <lab@albany.edu>, Beichen Li <me@beichen.li>",
        references=[root_id],
        body="Can we talk on Friday?",
    )
    mailserver.deliver(raw)
    msg = svc.search("INBOX", from_="liu@albany.edu")["messages"][0]
    out = svc.create_draft(body="Friday works.", reply_to_id=msg["id"], reply_all=True)
    assert out["subject"] == "Re: Prospective PhD student"
    assert out["in_reply_to"] == mid
    draft = svc.search("drafts", subject="Prospective PhD student", text="Friday works")["messages"][0]
    full = svc.get_message(draft["id"])
    assert "liu@albany.edu" in full["to"]
    assert "lab@albany.edu" in full["cc"] and "me@beichen.li" not in full["cc"]
    assert "> Can we talk on Friday?" in full["body"]


def test_update_draft_replaces_old(mailserver, svc):
    first = svc.create_draft(to=["a@example.com"], subject="versioned draft", body="v1")
    second = svc.update_draft(first["draft_id"], to=["a@example.com"], subject="versioned draft", body="v2")
    drafts = svc.search("drafts", subject="versioned draft")["messages"]
    assert len(drafts) == 1
    assert svc.get_message(drafts[0]["id"])["body"].strip() == "v2"
    assert second["replaced"] == first["draft_id"]


def test_send_is_blocked_by_default(mailserver, svc):
    with pytest.raises(SendBlocked, match="disabled"):
        svc.send_message(to=["x@example.com"], subject="s", body="b")
    assert mailserver.received == []


def test_send_with_allowlist_cap_idempotency_and_sent_copy(mailserver):
    settings = mailserver.settings(
        send=SendPolicy(enabled=True, allow_recipients=("@uni.edu", "friend@example.com"), max_per_day=2),
        state_dir=mailserver.root / "state-send",
    )
    svc = MailService(settings)
    before = len(mailserver.received)
    with pytest.raises(SendBlocked, match="allow-list"):
        svc.send_message(to=["stranger@example.com"], subject="s", body="b")
    out = svc.send_message(
        to=["Prof <prof@cs.uni.edu>"],
        bcc=["friend@example.com"],
        subject="Hello from alias",
        body="Hi",
        idempotency_key="k1",
    )
    assert out["status"] == "sent" and "warning" not in out
    env_from, rcpts, raw = mailserver.received[-1]
    assert env_from == "me@beichen.li"
    assert sorted(rcpts) == ["friend@example.com", "prof@cs.uni.edu"]
    sent = parse(raw)
    assert sent["From"] == "Beichen Li <me@beichen.li>"
    assert "Bcc" not in sent  # Bcc never leaks into the delivered message
    # same key → not sent twice
    again = svc.send_message(to=["prof@cs.uni.edu"], subject="Hello from alias", body="Hi", idempotency_key="k1")
    assert "not sent again" in again["status"]
    assert len(mailserver.received) == before + 1
    # copy saved in Sent Messages
    assert svc.search("sent", subject="Hello from alias")["returned"] == 1
    svc.send_message(to=["prof@cs.uni.edu"], subject="second", body="b")
    with pytest.raises(SendBlocked, match="daily send limit"):
        svc.send_message(to=["prof@cs.uni.edu"], subject="third", body="b")


def test_send_draft_and_reply_marks_answered(mailserver):
    settings = mailserver.settings(send=SendPolicy(enabled=True), state_dir=mailserver.root / "state-draft")
    svc = MailService(settings)
    raw, mid = incoming("Interview invitation", sender="hr@lab.org")
    mailserver.deliver(raw)
    orig = svc.search("INBOX", subject="Interview invitation")["messages"][0]
    d = svc.create_draft(body="Thank you, I accept.", reply_to_id=orig["id"])
    out = svc.send_draft(d["draft_id"])
    assert out["status"] == "sent" and out["draft_removed"] == d["draft_id"]
    delivered = parse(mailserver.received[-1][2])
    assert delivered["In-Reply-To"] == mid
    assert mailserver.received[-1][1] == ["hr@lab.org"]
    assert svc.search("drafts", text="I accept")["returned"] == 0
    out2 = svc.send_message(body="One more thing.", reply_to_id=orig["id"])
    assert out2["status"] == "sent"
    assert svc.search("INBOX", subject="Interview invitation")["messages"][0]["answered"] is True


def test_refused_recipient_reported(mailserver):
    svc = MailService(mailserver.settings(send=SendPolicy(enabled=True), state_dir=mailserver.root / "state-ref"))
    out = svc.send_message(to=["ok@example.com", "nobody@refused.example"], subject="partial", body="b")
    assert "nobody@refused.example" in (out["refused_recipients"] or {})


def test_thread_spans_inbox_and_sent(mailserver, svc):
    m1, id1 = incoming("Thread topic", sender="a@thread.org", msgid="<t1@thread.org>")
    mailserver.deliver(m1)
    mine = EmailMessage()
    mine["From"] = "Beichen Li <me@beichen.li>"
    mine["To"] = "a@thread.org"
    mine["Subject"] = "Re: Thread topic"
    mine["Date"] = "Wed, 02 Dec 2026 11:00:00 +0800"
    mine["Message-ID"] = "<t2@beichen.li>"
    mine["In-Reply-To"] = id1
    mine["References"] = id1
    mine.set_content("my answer")
    mailserver.deliver(mine.as_bytes(), folder="Sent Messages", flags="(\\Seen)")
    m3, _ = incoming(
        "Re: Thread topic",
        sender="a@thread.org",
        msgid="<t3@thread.org>",
        references=[id1, "<t2@beichen.li>"],
        date="Wed, 02 Dec 2026 05:30:00 +0000",
    )
    mailserver.deliver(m3)
    last = svc.search("INBOX", from_="a@thread.org", subject="Re: Thread topic")["messages"][0]
    thread = svc.get_thread(last["id"])
    ids = [m["message_id"] for m in thread["messages"]]
    assert ids == ["<t1@thread.org>", "<t2@beichen.li>", "<t3@thread.org>"]


def test_save_attachment_sanitizes_filename(mailserver, svc):
    raw, _ = incoming(
        "Files for you", sender="files@lab.org", attachment=("../../evil.pdf", b"%PDF data", "application/pdf")
    )
    mailserver.deliver(raw)
    msg = svc.search("INBOX", subject="Files for you")["messages"][0]
    full = svc.get_message(msg["id"])
    part = full["attachments"][0]["part"]
    out = svc.save_attachment(msg["id"], part)
    saved = mailserver.root / "downloads" / "evil.pdf"
    assert out["saved_to"] == str(saved)
    assert saved.read_bytes() == b"%PDF data"


def test_move_and_flags(mailserver, svc):
    raw, _ = incoming("Move me", sender="mv@lab.org")
    mailserver.deliver(raw)
    msg = svc.search("INBOX", subject="Move me")["messages"][0]
    svc.set_flags(msg["id"], seen=True, flagged=True)
    msg = svc.search("INBOX", subject="Move me")["messages"][0]
    assert msg["seen"] and msg["flagged"]
    svc.move(msg["id"], "archive")
    assert svc.search("INBOX", subject="Move me")["returned"] == 0
    assert svc.search("archive", subject="Move me")["returned"] == 1
    with pytest.raises(MailError, match="changed|not found"):
        svc.get_message(msg["id"])


def test_stale_uidvalidity_is_rejected(mailserver, svc):
    raw, _ = incoming("Validity check", sender="v@lab.org")
    mailserver.deliver(raw)
    msg = svc.search("INBOX", subject="Validity check")["messages"][0]
    folder, validity, uid = msg["id"].rsplit(":", 2)
    with pytest.raises(MailError, match="changed since"):
        svc.get_message(f"{folder}:{int(validity) + 1}:{uid}")


def test_folder_with_non_ascii_name(mailserver, svc):
    import imaplib
    import ssl

    from icloud_domain_mail import utf7

    ctx = ssl.create_default_context(cafile=str(mailserver.cafile))
    c = imaplib.IMAP4_SSL("localhost", mailserver.imap_port, ssl_context=ctx)
    c.login("me@icloud.com", "abcd-efgh-ijkl-mnop")
    c.create('"' + utf7.encode("申博") + '"')
    c.logout()
    raw, _ = incoming("in a chinese folder", sender="cn@lab.org")
    mailserver.deliver(raw, folder=utf7.encode("申博"))
    assert "申博" in [f["name"] for f in svc.list_folders()]
    assert svc.search("申博", subject="chinese folder")["returned"] == 1


def test_mcp_tools_end_to_end(mailserver, monkeypatch):
    """Drive the real MCP tool layer: arguments, readable errors and hidden send tools."""
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError

    from icloud_domain_mail import server

    monkeypatch.setattr(server, "_service", MailService(mailserver.settings()))
    raw, _ = incoming("Tool layer test", sender="tool@lab.org")
    mailserver.deliver(raw)

    res = asyncio.run(server.mcp.call_tool("search_messages", {"sender": "tool@lab.org"}))
    assert "Tool layer test" in str(res)
    with pytest.raises(ToolError, match="bad message id"):
        asyncio.run(server.mcp.call_tool("get_message", {"id": "nonsense"}))
    with pytest.raises(ToolError, match="sending is disabled"):
        asyncio.run(server.mcp.call_tool("send_message", {"to": ["a@b.c"], "subject": "s", "body": "b"}))


# -- remote-friendly tools: inline uploads, get_attachment, folders, SMTP check ----------
def test_uploads_round_trip_through_get_attachment(mailserver, svc):
    import base64

    pdf = b"%PDF-1.4 uploaded cv"
    out = svc.create_draft(
        to=["x@example.com"],
        subject="upload round trip",
        body="see attached",
        uploads=[
            {"filename": "cv.pdf", "content_base64": base64.b64encode(pdf).decode()},
            {"filename": "notes.txt", "content_base64": base64.b64encode("你好".encode()).decode()},
        ],
    )
    assert out["attachments"] == ["cv.pdf", "notes.txt"]
    draft = svc.search("drafts", subject="upload round trip")["messages"][0]
    parts = {a["filename"]: a["part"] for a in svc.get_message(draft["id"])["attachments"]}
    got = svc.get_attachment(draft["id"], parts["cv.pdf"])
    assert got["content_type"] == "application/pdf"
    assert base64.b64decode(got["content_base64"]) == pdf
    txt = svc.get_attachment(draft["id"], parts["notes.txt"])
    assert txt["text"] == "你好"
    small = svc.get_attachment(draft["id"], parts["cv.pdf"], max_bytes=5)
    assert "error" in small and "content_base64" not in small


def test_bad_upload_is_refused(svc):
    with pytest.raises(ValueError, match="base64"):
        svc.create_draft(
            to=["x@example.com"], subject="s", body="b", uploads=[{"filename": "a", "content_base64": "!!"}]
        )


def test_create_folder_then_move_into_it(mailserver, svc):
    raw, _ = incoming("file me", sender="a@example.com", body="x")
    mailserver.deliver(raw)
    assert svc.create_folder("Applications 2027")["created"] is True
    assert svc.create_folder("Applications 2027")["created"] is False
    msg = svc.search("INBOX", subject="file me")["messages"][0]
    svc.move(msg["id"], "Applications 2027")
    assert svc.search("Applications 2027", subject="file me")["total_matches"] == 1


def test_send_with_upload_and_smtp_check(mailserver):
    import base64

    from icloud_domain_mail import secrets
    from icloud_domain_mail.smtp import check_login

    settings = mailserver.settings(
        send=SendPolicy(enabled=True, max_per_day=5), state_dir=mailserver.root / "state-upload"
    )
    before = len(mailserver.received)
    check_login(settings, secrets.get_password(settings))
    assert len(mailserver.received) == before  # the check sends nothing
    svc = MailService(settings)
    svc.send_message(
        to=["friend@example.com"],
        subject="with upload",
        body="hi",
        uploads=[{"filename": "a.txt", "content_base64": base64.b64encode(b"data").decode()}],
    )
    sent = parse(mailserver.received[-1][2])
    names = [p.get_filename() for p in sent.iter_attachments()]
    assert names == ["a.txt"]


def test_staged_upload_ids_attach_to_draft_and_send(mailserver, svc):
    import base64
    import hashlib

    pdf = b"%PDF-1.7 staged " + bytes(range(256)) * 4000  # ~1 MB, too big to type inline
    item, token = svc.reserve_upload("Li_2026_Yb.pdf")
    svc.staging.accept(token, [pdf[:400_000], pdf[400_000:]])
    out = svc.create_draft(
        to=["x@example.com"], subject="staged draft", body="see attached", upload_ids=[item.upload_id]
    )
    assert out["attachments"] == ["Li_2026_Yb.pdf"]
    draft = svc.search("drafts", subject="staged draft")["messages"][0]
    part = svc.get_message(draft["id"])["attachments"][0]["part"]
    got = base64.b64decode(svc.get_attachment(draft["id"], part)["content_base64"])
    assert hashlib.sha256(got).hexdigest() == hashlib.sha256(pdf).hexdigest()
