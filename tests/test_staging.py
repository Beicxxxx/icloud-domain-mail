"""Staged attachments: upload links, server-side downloads, limits, owners and expiry."""

from __future__ import annotations

import base64
import hashlib
import socket

import pytest

from icloud_domain_mail import staging
from icloud_domain_mail.config import Sender, Settings
from icloud_domain_mail.service import MailService
from icloud_domain_mail.staging import StagingError, StagingStore


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return StagingStore(tmp_path, clock=clock, max_file_bytes=1000, max_total_bytes=2500)


def test_upload_link_single_use_and_owner(store):
    item, token = store.reserve("client:a", "../../etc/Beichen Li CV.pdf")
    assert item.filename == "Beichen Li CV.pdf" and item.content_type == "application/pdf"
    with pytest.raises(StagingError, match="no content yet"):
        store.get("client:a", item.upload_id)
    done = store.accept(token, [b"%PDF", b"-1.7"])
    assert done.size == 8 and done.sha256 == hashlib.sha256(b"%PDF-1.7").hexdigest()
    assert store.get("client:a", item.upload_id) == (b"%PDF-1.7", "application/pdf", "Beichen Li CV.pdf")
    with pytest.raises(StagingError):
        store.accept(token, [b"again"])
    with pytest.raises(StagingError, match="not found"):
        store.get("client:b", item.upload_id)
    with pytest.raises(StagingError, match="not an upload_id"):
        store.get("client:a", "../x")


def test_link_and_file_expiry(store, clock):
    item, token = store.reserve("o", "a.txt")
    clock.now += staging.TOKEN_TTL + 1
    with pytest.raises(StagingError, match="expired"):
        store.accept(token, [b"late"])
    item, token = store.reserve("o", "b.txt")
    store.accept(token, [b"ok"])
    clock.now += staging.UPLOAD_TTL + 1
    with pytest.raises(StagingError, match="expired"):
        store.get("o", item.upload_id)
    assert not list(store.dir.glob("*.bin"))


def test_size_limits_and_cleanup(store):
    _, token = store.reserve("o", "big.bin")
    with pytest.raises(StagingError, match="larger than"):
        store.accept(token, [b"x" * 600, b"x" * 600])
    assert store._items == {} and not list(store.dir.iterdir())
    for _ in range(2):
        _, t = store.reserve("o", "f.bin")
        store.accept(t, [b"x" * 1000])
    _, t = store.reserve("o", "f.bin")
    with pytest.raises(StagingError, match="space is full"):
        store.accept(t, [b"x" * 1000])
    _, t = store.reserve("o", "empty.bin")
    with pytest.raises(StagingError, match="empty"):
        store.accept(t, [])


def test_restart_empties_staging(tmp_path):
    s1 = StagingStore(tmp_path)
    _, t = s1.reserve("o", "a.txt")
    s1.accept(t, [b"x"])
    s2 = StagingStore(tmp_path)
    assert not list(s2.dir.iterdir())


def test_bad_content_type(store):
    with pytest.raises(StagingError):
        store.reserve("o", "a.pdf", "text/html\r\nX-Evil: 1")


# -- downloads ------------------------------------------------------------------------
def test_github_links_use_token_only_for_api():
    url, headers = staging.github_request("https://github.com/Beicxxxx/mail-outbox/blob/main/files/cv%20v2.pdf", "tok")
    assert url == "https://api.github.com/repos/Beicxxxx/mail-outbox/contents/files/cv%20v2.pdf?ref=main"
    assert headers["Authorization"] == "Bearer tok"
    url, headers = staging.github_request("https://raw.githubusercontent.com/o/r/abc123/a/b.pdf", "tok")
    assert url == "https://api.github.com/repos/o/r/contents/a/b.pdf?ref=abc123"
    url, headers = staging.github_request("https://example.org/github.com/o/r/blob/main/x.pdf", "tok")
    assert url.startswith("https://example.org/") and "Authorization" not in headers
    url, headers = staging.github_request("https://github.com/o/r/blob/main/x.pdf", None)
    assert "Authorization" not in headers


def test_fetch_with_fake_opener(store):
    seen = {}

    def opener(url, headers, max_redirects):
        seen["url"], seen["headers"] = url, headers
        return (
            200,
            {"content-type": "application/pdf", "content-disposition": 'attachment; filename="paper.pdf"'},
            iter([b"%PDF", b"-data"]),
        )

    item = store.fetch("o", "https://chemrxiv.org/x/download", opener=opener)
    assert item.filename == "paper.pdf" and item.size == 9 and item.source == "url"
    item = store.fetch("o", "https://chemrxiv.org/x/download", "Li_2026.pdf", opener=opener)
    assert item.filename == "Li_2026.pdf"

    def not_found(url, headers, max_redirects):
        return 404, {}, iter([])

    with pytest.raises(StagingError, match="token"):
        store.fetch("o", "https://github.com/o/r/blob/main/x.pdf", opener=not_found)

    def huge(url, headers, max_redirects):
        return 200, {"content-length": "999999"}, iter([b"x"])

    with pytest.raises(StagingError, match="larger"):
        store.fetch("o", "https://example.org/big", opener=huge)
    assert all(i.ready for i in store._items.values())


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/a.pdf",
        "https://user:pw@example.org/a.pdf",
        "https://example.org:8443/a.pdf",
        "ftp://example.org/a.pdf",
    ],
)
def test_open_refuses_non_https_and_odd_urls(url):
    with pytest.raises(StagingError):
        staging.open_public_https(url, {})


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "192.168.0.5", "::1", "::ffff:10.0.0.1"])
def test_private_addresses_refused(monkeypatch, ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    monkeypatch.setattr(staging.socket, "getaddrinfo", lambda *a, **k: [(family, 1, 6, "", (ip, 443))])
    with pytest.raises(StagingError, match="non-public"):
        staging.open_public_https("https://looks-public.example/x", {})


def test_redirect_to_private_address_refused_and_auth_dropped(monkeypatch):
    calls = []

    def fake_ip(host, port):
        if host == "evil.example":
            raise StagingError("evil.example resolves to a non-public address; refused")
        return "93.184.216.34"

    class Resp:
        status = 302

        def getheader(self, name):
            return "https://evil.example/meta"

        def read(self, n=-1):
            return b""

    class Conn:
        def __init__(self, host, ip, port, timeout):
            self.host = host

        def request(self, method, path, headers):
            calls.append((self.host, dict(headers)))

        def getresponse(self):
            return Resp()

        def close(self):
            pass

    monkeypatch.setattr(staging, "_public_ip", fake_ip)
    monkeypatch.setattr(staging, "_PinnedHTTPS", Conn)
    with pytest.raises(StagingError, match="non-public"):
        staging.open_public_https("https://api.github.com/x", {"Authorization": "Bearer t"})
    assert calls[0][0] == "api.github.com" and calls[0][1]["Authorization"] == "Bearer t"


# -- composing with staged files ------------------------------------------------------
def test_compose_attaches_staged_files(tmp_path):
    settings = Settings(
        login="me@icloud.com", senders=(Sender.parse("Beichen Li <me@beichen.li>"),), state_dir=tmp_path
    )
    svc = MailService(settings, session_factory=lambda: None)
    svc.owner = lambda: "client:x"
    item, token = svc.reserve_upload("Li_2026_Yb.pdf")
    pdf = b"%PDF-1.7 " + b"\x00\xff" * 50_000
    svc.staging.accept(token, [pdf])
    small = base64.b64encode(b"hello").decode()
    _, msg, rcpts = svc._compose(
        None,
        to=["Prof <prof@uni.edu>"],
        cc=None,
        bcc=None,
        subject="s",
        body="b",
        attachments=None,
        sender=None,
        reply_to_id=None,
        reply_all=False,
        quote=False,
        for_draft=False,
        uploads=[{"filename": "note.txt", "content_base64": small}],
        upload_ids=[item.upload_id],
    )
    parts = {p.get_filename(): p for p in msg.iter_attachments()}
    assert set(parts) == {"note.txt", "Li_2026_Yb.pdf"}
    assert parts["Li_2026_Yb.pdf"].get_payload(decode=True) == pdf
    assert parts["Li_2026_Yb.pdf"].get_content_type() == "application/pdf"
    assert rcpts == ["prof@uni.edu"]
    svc.owner = lambda: "client:other"
    with pytest.raises(StagingError):
        svc._staged([item.upload_id])


def test_attach_from_url_can_be_switched_off(tmp_path):
    settings = Settings(
        login="me@icloud.com", senders=(Sender.parse("me@beichen.li"),), state_dir=tmp_path, fetch_urls=False
    )
    with pytest.raises(ValueError, match="turned off"):
        MailService(settings).attach_from_url("https://example.org/a.pdf")


def test_config_reads_attachment_fetch_settings(tmp_path, monkeypatch):
    from icloud_domain_mail import secrets as sec
    from icloud_domain_mail.config import load_settings

    cfg = tmp_path / "c.toml"
    cfg.write_text(
        'login = "a@icloud.com"\n[attachments]\nfetch_urls = false\ngithub_token_env = "GH_READ"\n', encoding="utf-8"
    )
    s = load_settings(cfg)
    assert s.fetch_urls is False and s.github_token_env == "GH_READ"
    monkeypatch.setenv("GH_READ", "github_pat_abc")
    sec.forget_cached()
    assert sec.get_github_token(s) == "github_pat_abc"
    monkeypatch.setenv("ICLOUD_FETCH_URLS", "true")
    assert load_settings(cfg).fetch_urls is True
