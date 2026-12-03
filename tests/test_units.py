"""Unit tests that run on every OS (no mail server needed)."""

from __future__ import annotations

import os
import sys
from email.message import EmailMessage
from pathlib import Path

import pytest

from icloud_domain_mail import compose, guard, mime, sandbox, secrets, utf7
from icloud_domain_mail.config import ConfigError, Sender, SendPolicy, Settings, load_settings
from icloud_domain_mail.imap import parse_fetch, parse_list, quote_folder
from icloud_domain_mail.service import build_criteria, split_id


# -- config -------------------------------------------------------------------
def write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in (
        "ICLOUD_LOGIN",
        "ICLOUD_FROM",
        "ICLOUD_ATTACHMENT_ROOTS",
        "ICLOUD_DOWNLOAD_DIR",
        "ICLOUD_ENABLE_SEND",
        "ICLOUD_APP_PASSWORD",
        "ICLOUD_DOMAIN_MAIL_CONFIG",
    ):
        monkeypatch.delenv(k, raising=False)


def test_config_full(tmp_path):
    cfg = load_settings(
        write(
            tmp_path,
            """
login = "beichen@icloud.com"
senders = ["Beichen Li <me@beichen.li>", "李北辰 <cn@beichen.li>"]
[attachments]
roots = ["~/cv", "{}"]
download_dir = "{}"
[send]
enabled = true
allow_recipients = ["@Uni.edu", " prof@x.org "]
max_per_day = 5
""".format(str(tmp_path).replace("\\", "/"), str(tmp_path / "dl").replace("\\", "/")),
        )
    )
    assert cfg.login == "beichen@icloud.com"
    assert cfg.default_sender == Sender("Beichen Li", "me@beichen.li")
    assert cfg.sender_for("CN@beichen.li").name == "李北辰"
    assert cfg.send == SendPolicy(True, ("@uni.edu", "prof@x.org"), 5)
    assert cfg.attachment_roots[0] == Path("~/cv").expanduser()
    assert cfg.own_addresses() == {"beichen@icloud.com", "me@beichen.li", "cn@beichen.li"}


def test_config_rejects_inline_password(tmp_path):
    with pytest.raises(ConfigError, match="do not put the password"):
        load_settings(write(tmp_path, 'login = "a@icloud.com"\npassword = "x"\n'))


def test_config_requires_login(tmp_path):
    with pytest.raises(ConfigError, match="login"):
        load_settings(write(tmp_path, 'senders = ["me@beichen.li"]\n'))


def test_env_only_config(tmp_path, monkeypatch):
    monkeypatch.setenv("ICLOUD_DOMAIN_MAIL_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("ICLOUD_LOGIN", "a@icloud.com")
    monkeypatch.setenv("ICLOUD_FROM", "Beichen Li <me@beichen.li>")
    monkeypatch.setenv("ICLOUD_ENABLE_SEND", "true")
    cfg = load_settings()
    assert str(cfg.default_sender) == "Beichen Li <me@beichen.li>"
    assert cfg.send.enabled is True


def test_sender_defaults_to_login_and_refuses_unknown(tmp_path):
    cfg = load_settings(write(tmp_path, 'login = "a@icloud.com"\n'))
    assert cfg.default_sender.address == "a@icloud.com"
    with pytest.raises(ValueError, match="not a configured sender"):
        cfg.sender_for("evil@example.com")


@pytest.mark.parametrize("bad", ["no-at-sign", "Name <a@b.c>\r\nBcc: x@y.z", "ü@beichen.li"])
def test_sender_validation(bad):
    with pytest.raises(ConfigError):
        Sender.parse(bad)


def test_non_ascii_display_name_is_encoded():
    msg = mime.build_message(sender=Sender("李北辰", "me@beichen.li"), to=["a@b.c"], subject="s", body="b")
    raw = mime.to_bytes(msg)
    assert b"=?utf-8?" in raw.lower()
    assert b"<me@beichen.li>" in raw
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")


def test_header_injection_blocked():
    with pytest.raises(ValueError, match="line breaks"):
        mime.build_message(sender=Sender("", "me@beichen.li"), to=["a@b.c"], subject="hi\r\nBcc: x@y.z", body="b")


# -- secrets ------------------------------------------------------------------
def settings(**kw) -> Settings:
    base = dict(login="a@icloud.com", senders=(Sender("", "a@icloud.com"),))
    base.update(kw)
    return Settings(**base)


def test_password_from_env(monkeypatch):
    secrets.forget_cached()
    monkeypatch.setenv("MY_PW", " abcd-efgh ")
    assert secrets.get_password(settings(password_env="MY_PW")) == "abcd-efgh"


def test_password_from_command(tmp_path):
    secrets.forget_cached()
    script = tmp_path / "pw.py"
    script.write_text("print('from-command')")
    cmd = f'"{sys.executable}" "{script}"'
    assert secrets.get_password(settings(password_command=cmd)) == "from-command"


def test_password_from_keyring(monkeypatch):
    secrets.forget_cached()

    class FakeKeyring:
        store: dict = {}

        def get_password(self, service, user):
            return self.store.get((service, user))

        def set_password(self, service, user, pw):
            self.store[(service, user)] = pw

    fake = FakeKeyring()
    monkeypatch.setattr(secrets, "_keyring", lambda: fake)
    with pytest.raises(ConfigError, match="set-password"):
        secrets.get_password(settings())
    secrets.store_password("a@icloud.com", "kr-pass\n")
    secrets.forget_cached()
    assert secrets.get_password(settings()) == "kr-pass"


# -- sandbox ------------------------------------------------------------------
def test_sandbox_allows_inside_and_relative(tmp_path):
    root = tmp_path / "申博"
    root.mkdir()
    f = root / "CV.pdf"
    f.write_bytes(b"x")
    assert sandbox.resolve_attachment(str(f), (root,)) == f.resolve()
    assert sandbox.resolve_attachment("CV.pdf", (root,)) == f.resolve()


def test_sandbox_blocks_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("s")
    with pytest.raises(sandbox.SandboxError):
        sandbox.resolve_attachment(str(tmp_path / "secret.txt"), (root,))
    with pytest.raises(sandbox.SandboxError):
        sandbox.resolve_attachment("../secret.txt", (root,))
    with pytest.raises(sandbox.SandboxError, match="disabled"):
        sandbox.resolve_attachment(str(tmp_path / "secret.txt"), ())


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_sandbox_blocks_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("s")
    os.symlink(tmp_path / "secret.txt", root / "link.txt")
    with pytest.raises(sandbox.SandboxError):
        sandbox.resolve_attachment(str(root / "link.txt"), (root,))


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../../.bashrc", "bashrc"),
        ("C:\\Windows\\evil.exe", "evil.exe"),
        ("CON.txt", "attachment_CON.txt"),
        ("a<b>c?.pdf", "a_b_c_.pdf"),
        (None, "attachment"),
        ("论文.pdf", "论文.pdf"),
    ],
)
def test_safe_filename(name, expected):
    assert sandbox.safe_filename(name) == expected


def test_download_target_never_overwrites(tmp_path):
    first = sandbox.download_target(tmp_path, "a.pdf")
    first.write_text("1")
    assert sandbox.download_target(tmp_path, "a.pdf").name == "a (1).pdf"


# -- IMAP parsing -------------------------------------------------------------
def test_utf7_roundtrip():
    for name in ["INBOX", "申博", "Sent Messages", "a&b", "Ünïcødé/子文件夹", "日本語&English"]:
        assert utf7.decode(utf7.encode(name)) == name
    assert utf7.encode("a&b") == "a&-b"
    assert utf7.encode("台北") == "&U,BTFw-"


def test_quote_folder():
    assert quote_folder('Sent "Messages"') == '"Sent \\"Messages\\""'
    assert quote_folder("申博") == '"&dTNTWg-"'


def test_parse_list_icloud_style():
    lines = [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Sent) "/" "Sent Messages"',
        b'(\\HasNoChildren \\Trash) "/" "Deleted Messages"',
        b'(\\HasNoChildren \\Drafts) "/" Drafts',
        b'(\\HasNoChildren) "/" "&dTNTWg-"',
        (b'(\\HasNoChildren) "/" {11}', b'Odd "name"'),
    ]
    folders = {f.name: f.role for f in parse_list(lines)}
    assert folders["INBOX"] == "inbox"
    assert folders["Sent Messages"] == "sent"
    assert folders["Deleted Messages"] == "trash"
    assert folders["Drafts"] == "drafts"
    assert "申博" in folders
    assert 'Odd "name"' in folders


def test_parse_fetch_flags_after_literal():
    data = [
        (b"1 (UID 7 RFC822.SIZE 120 BODY[HEADER.FIELDS (SUBJECT)] {15}", b"Subject: one\r\n\r\n"),
        b" FLAGS (\\Seen \\Flagged))",
        (b"2 (UID 9 FLAGS () BODY[HEADER.FIELDS (SUBJECT)] {15}", b"Subject: two\r\n\r\n"),
        b")",
        b"3 (UID 9 FLAGS (\\Answered))",  # unsolicited flag update
    ]
    recs = parse_fetch(data)
    assert recs[7].flags == ("\\Seen", "\\Flagged") and recs[7].size == 120
    assert recs[7].data.startswith(b"Subject: one")
    assert recs[9].data.startswith(b"Subject: two")
    assert recs[9].flags == ("\\Answered",)


def test_build_criteria_ascii_and_unicode():
    crit, lit, local = build_criteria(
        from_="wu@nju.edu.cn", subject="博士", to="老师", since="2026-11-01", unread_only=True
    )
    assert crit[:2] == ["FROM", '"wu@nju.edu.cn"']
    assert "SINCE" in crit and "01-Nov-2026" in crit and "UNSEEN" in crit
    assert crit[-1] == "TO" and lit == "老师"  # literal key goes last
    assert local == [("SUBJECT", "博士")] or lit == "博士"


def test_split_id_with_colons_in_folder():
    assert split_id("Projects:PhD:12:34") == ("Projects:PhD", 12, 34)
    with pytest.raises(ValueError):
        split_id("garbage")


# -- replies ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Hello", "Re: Hello"),
        ("Re: Hello", "Re: Hello"),
        ("RE: re: Hello", "Re: Hello"),
        ("回复：博士申请", "Re: 博士申请"),
        ("AW: Termin", "Re: Termin"),
        ("", "Re:"),
    ],
)
def test_reply_subject(subject, expected):
    assert compose.reply_subject(subject) == expected


def original(**headers) -> EmailMessage:
    m = EmailMessage()
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content("body")
    return m


def test_reply_references_chain_and_cap():
    refs = " ".join(f"<r{i}@x>" for i in range(30))
    irt, chain = compose.reply_references(original(Message_ID="<me@x>", References=refs))
    assert irt == "<me@x>"
    assert len(chain) == compose.MAX_REFERENCES
    assert chain[0] == "<r0@x>" and chain[-1] == "<me@x>"
    irt, chain = compose.reply_references(original(Message_ID="<b@x>", In_Reply_To="<a@x>"))
    assert chain == ["<a@x>", "<b@x>"]


def test_reply_recipients():
    own = {"beichen@icloud.com", "me@beichen.li"}
    msg = original(From="Prof <p@u.edu>", To="Beichen <me@beichen.li>, Other <o@u.edu>", Cc="c@u.edu, ME@beichen.li")
    to, cc = compose.reply_recipients(msg, own, reply_all=False)
    assert to == ["Prof <p@u.edu>"] and cc == []
    to, cc = compose.reply_recipients(msg, own, reply_all=True)
    assert to == ["Prof <p@u.edu>"]
    assert cc == ["Other <o@u.edu>", "c@u.edu"]
    rt = original(From="Prof <p@u.edu>", Reply_To="sec@u.edu", To="me@beichen.li")
    assert compose.reply_recipients(rt, own, False)[0] == ["sec@u.edu"]
    mine = original(From="Beichen <me@beichen.li>", To="Prof <p@u.edu>")
    assert compose.reply_recipients(mine, own, False)[0] == ["Prof <p@u.edu>"]


# -- send gate ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("addr", "ok"),
    [("p@u.edu", True), ("p@cs.u.edu", True), ("p@evilu.edu", False), ("friend@x.org", True), ("other@x.org", False)],
)
def test_allowlist(addr, ok):
    assert guard.recipient_allowed(addr, ("@u.edu", "friend@x.org")) is ok


def test_ledger_persists(tmp_path):
    led = guard.SendLedger(tmp_path)
    pol = SendPolicy(enabled=True, max_per_day=1)
    assert led.check(pol, ["a@b.c"], "k") is None
    led.record("k", {"status": "sent"})
    assert guard.SendLedger(tmp_path).check(pol, ["a@b.c"], "k") == {"status": "sent"}
    with pytest.raises(guard.SendBlocked, match="daily"):
        guard.SendLedger(tmp_path).check(pol, ["a@b.c"], "other")


def test_extract_body_prefers_plain_and_lists_attachments():
    m = EmailMessage()
    m.set_content("plain text")
    m.add_alternative("<p>html</p>", subtype="html")
    m.add_attachment(b"pdf", maintype="application", subtype="pdf", filename="cv.pdf")
    body = mime.extract_body(mime.parse(m.as_bytes()))
    assert body.text.strip() == "plain text"
    assert [a.filename for a in body.attachments] == ["cv.pdf"]
    part = mime.get_part(mime.parse(m.as_bytes()), body.attachments[0].part)
    assert mime.part_bytes(part) == b"pdf"
