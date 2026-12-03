"""Shared fixtures. The ``mailserver`` fixture runs a real Dovecot IMAP server
(configured with iCloud's folder names) and an aiosmtpd SMTP server with
STARTTLS, so end-to-end tests exercise the real protocol code.

It needs the ``dovecot`` binary and root (Dovecot drops privileges); otherwise
those tests are skipped.
"""

from __future__ import annotations

import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
from dataclasses import dataclass
from email import message_from_bytes, policy
from pathlib import Path

import pytest

from icloud_domain_mail import secrets
from icloud_domain_mail.config import Sender, SendPolicy, Settings

LOGIN = "me@icloud.com"
PASSWORD = "abcd-efgh-ijkl-mnop"

DOVECOT_CONF = """\
base_dir = {run}
log_path = {root}/dovecot.log
protocols = imap
listen = 127.0.0.1
ssl = required
ssl_cert = <{root}/cert.pem
ssl_key = <{root}/key.pem
auth_mechanisms = plain login
disable_plaintext_auth = no
first_valid_uid = 1
service imap-login {{
  inet_listener imap {{
    port = 0
  }}
  inet_listener imaps {{
    port = {port}
    ssl = yes
  }}
}}
passdb {{
  driver = passwd-file
  args = scheme=PLAIN username_format=%u {root}/users
}}
userdb {{
  driver = static
  args = uid={uid} gid={gid} home={root}/home/%u
}}
mail_location = maildir:~/Maildir
namespace inbox {{
  inbox = yes
  separator = /
  mailbox Drafts {{
    special_use = \\Drafts
    auto = subscribe
  }}
  mailbox "Sent Messages" {{
    special_use = \\Sent
    auto = subscribe
  }}
  mailbox "Deleted Messages" {{
    special_use = \\Trash
    auto = subscribe
  }}
  mailbox Junk {{
    special_use = \\Junk
    auto = subscribe
  }}
  mailbox Archive {{
    special_use = \\Archive
    auto = subscribe
  }}
}}
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_port(port: int, timeout: float = 10) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"port {port} did not open")


@dataclass
class MailServer:
    root: Path
    imap_port: int
    smtp_port: int
    cafile: Path
    received: list  # (envelope_from, recipients, raw bytes)

    def settings(self, **overrides) -> Settings:
        base = dict(
            login=LOGIN,
            senders=(Sender("Beichen Li", "me@beichen.li"), Sender("", "alt@beichen.li")),
            password_env="TEST_ICLOUD_PASSWORD",
            attachment_roots=(self.root / "files",),
            download_dir=self.root / "downloads",
            send=SendPolicy(enabled=False),
            imap_host="localhost",
            imap_port=self.imap_port,
            smtp_host="localhost",
            smtp_port=self.smtp_port,
            state_dir=self.root / "state",
            timeout=10,
            ca_file=self.cafile,
        )
        base.update(overrides)
        return Settings(**base)

    def deliver(self, raw: bytes, folder: str = "INBOX", flags: str = "") -> None:
        """Put a message straight into a folder, as if it had arrived."""
        import imaplib

        ctx = ssl.create_default_context(cafile=str(self.cafile))
        c = imaplib.IMAP4_SSL("localhost", self.imap_port, ssl_context=ctx)
        c.login(LOGIN, PASSWORD)
        typ, data = c.append(f'"{folder}"', flags or None, None, raw)
        assert typ == "OK", data
        c.logout()


@pytest.fixture(scope="session")
def mailserver():
    if not shutil.which("dovecot"):
        pytest.skip("dovecot is not installed")
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        pytest.skip("the Dovecot fixture needs root")
    version = subprocess.run(["dovecot", "--version"], capture_output=True, text=True).stdout.strip()
    if not version.startswith("2.3"):
        pytest.skip(f"the test server config needs Dovecot 2.3 (found {version or 'unknown'})")
    pytest.importorskip("aiosmtpd")
    from aiosmtpd.controller import Controller

    root = Path(tempfile.mkdtemp(prefix="idm-"))
    os.chmod(root, 0o755)
    run = Path(tempfile.mkdtemp(prefix="dv"))  # short path: unix sockets live here
    os.chmod(run, 0o755)
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(root / "key.pem"),
            "-out",
            str(root / "cert.pem"),
            "-days",
            "2",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    (root / "users").write_text(f"{LOGIN}:{{PLAIN}}{PASSWORD}\n")
    os.chmod(root / "users", 0o644)
    home = root / "home"
    home.mkdir()
    import pwd

    nobody = pwd.getpwnam("nobody")
    os.chown(home, nobody.pw_uid, nobody.pw_gid)
    (root / "files").mkdir()
    imap_port = _free_port()
    conf = root / "dovecot.conf"
    conf.write_text(DOVECOT_CONF.format(root=root, run=run, port=imap_port, uid=nobody.pw_uid, gid=nobody.pw_gid))
    subprocess.run(["dovecot", "-c", str(conf)], check=True)
    _wait_port(imap_port)

    received: list = []

    class Handler:
        async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
            if address.endswith("@refused.example"):
                return "550 no such user"
            envelope.rcpt_tos.append(address)
            return "250 OK"

        async def handle_DATA(self, server, session, envelope):
            received.append(
                (envelope.mail_from, list(envelope.rcpt_tos), envelope.original_content or envelope.content)
            )
            return "250 Message accepted"

    from aiosmtpd.smtp import AuthResult, LoginPassword

    def authenticator(server, session, envelope, mechanism, auth_data):
        ok = (
            isinstance(auth_data, LoginPassword)
            and auth_data.login.decode() == LOGIN
            and auth_data.password.decode() == PASSWORD
        )
        return AuthResult(success=ok)

    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(root / "cert.pem", root / "key.pem")
    smtp_port = _free_port()
    controller = Controller(
        Handler(),
        hostname="127.0.0.1",
        port=smtp_port,
        server_hostname="localhost",
        tls_context=tls,
        require_starttls=True,
        authenticator=authenticator,
        auth_require_tls=True,
    )
    controller.start()
    os.environ["TEST_ICLOUD_PASSWORD"] = PASSWORD
    try:
        yield MailServer(root, imap_port, smtp_port, root / "cert.pem", received)
    finally:
        controller.stop()
        subprocess.run(["doveadm", "-c", str(conf), "stop"], check=False, capture_output=True)
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(run, ignore_errors=True)


@pytest.fixture(autouse=True)
def _clear_password_cache():
    secrets.forget_cached()
    yield
    secrets.forget_cached()


def parse(raw: bytes):
    return message_from_bytes(raw, policy=policy.default)
