"""Staged attachments: files too large to pass inline in one tool call.

A model cannot type megabytes of base64 into a tool call, so large files reach the server
another way and are then referenced by ``upload_id`` in send/draft calls:

* ``create_upload_url`` (remote mode): a one-time HTTPS URL. Any program that can reach the
  server (curl on the user's PC, Claude Code, a cloud agent's shell) PUTs or POSTs the raw bytes.
* ``attach_from_url``: the server downloads an https:// URL itself. Only public addresses are
  fetched (no private, loopback or link-local IPs, checked on every redirect and pinned for the
  connection). GitHub file URLs use a read token when one is configured, so private repositories work.

Every staged file belongs to the client that created it, expires after ``ttl`` seconds, is capped
in size, and lives in ``<state_dir>/uploads`` (mode 0700, emptied when the server starts).
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import mimetypes
import os
import re
import secrets
import shutil
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

from . import sandbox

TOKEN_TTL = 15 * 60  # an upload URL must be used within 15 minutes
UPLOAD_TTL = 2 * 3600  # a staged file can be referenced for 2 hours
MAX_TOTAL_BYTES = 100 * 1024 * 1024  # all staged files together
MAX_STAGED = 50
FETCH_TIMEOUT = 30.0
MAX_REDIRECTS = 5
GITHUB_HOSTS = frozenset({"github.com", "raw.githubusercontent.com", "api.github.com"})
_ID = re.compile(r"^up_[A-Za-z0-9_-]{16,64}$")


class StagingError(ValueError):
    pass


@dataclass
class Staged:
    upload_id: str
    owner: str
    filename: str
    content_type: str
    created: float
    expires: float
    token_hash: str | None = None  # set while the upload URL is still unused
    token_expires: float = 0.0
    size: int = 0
    sha256: str | None = None
    source: str = "upload"

    @property
    def ready(self) -> bool:
        return self.sha256 is not None

    def info(self) -> dict[str, Any]:
        return {
            "upload_id": self.upload_id,
            "filename": self.filename,
            "content_type": self.content_type,
            "size": self.size,
            "sha256": self.sha256,
            "ready": self.ready,
            "source": self.source,
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.expires)),
        }


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def clean_content_type(ctype: str | None, filename: str) -> str:
    value = (ctype or "").split(";", 1)[0].strip().lower()
    if not value:
        value = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    if "/" not in value or not re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", value):
        raise StagingError(f"bad content_type {ctype!r}")
    return value


class StagingStore:
    def __init__(
        self,
        state_dir: Path,
        *,
        max_file_bytes: int = sandbox.MAX_ATTACHMENT_BYTES,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        ttl: float = UPLOAD_TTL,
        token_ttl: float = TOKEN_TTL,
        clock: Callable[[], float] = time.time,
    ):
        self.dir = state_dir / "uploads"
        self.max_file = max_file_bytes
        self.max_total = max_total_bytes
        self.ttl = ttl
        self.token_ttl = token_ttl
        self.clock = clock
        self._items: dict[str, Staged] = {}
        self._lock = threading.Lock()
        if self.dir.exists():
            shutil.rmtree(self.dir, ignore_errors=True)  # nothing survives a restart
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:  # pragma: no cover - Windows
            pass

    # -- bookkeeping -------------------------------------------------------
    def _path(self, upload_id: str) -> Path:
        return self.dir / f"{upload_id}.bin"

    def _prune(self) -> None:
        now = self.clock()
        for uid, item in list(self._items.items()):
            unused_url = not item.ready and item.token_hash is not None and item.token_expires < now
            if item.expires < now or unused_url:
                self._items.pop(uid, None)
                self._path(uid).unlink(missing_ok=True)

    def _used_bytes(self) -> int:
        return sum(i.size for i in self._items.values())

    def _new(self, owner: str, filename: str, content_type: str | None, source: str) -> Staged:
        name = sandbox.safe_filename(filename, "attachment")
        ctype = clean_content_type(content_type, name)
        with self._lock:
            self._prune()
            if len(self._items) >= MAX_STAGED:
                raise StagingError(f"too many staged files ({MAX_STAGED}); wait for old ones to expire")
            now = self.clock()
            item = Staged(
                upload_id="up_" + secrets.token_urlsafe(18),
                owner=owner,
                filename=name,
                content_type=ctype,
                created=now,
                expires=now + self.ttl,
                source=source,
            )
            self._items[item.upload_id] = item
            return item

    def _drop(self, upload_id: str) -> None:
        with self._lock:
            self._items.pop(upload_id, None)
            self._path(upload_id).unlink(missing_ok=True)

    def _write(self, item: Staged, chunks: Iterable[bytes]) -> Staged:
        """Stream ``chunks`` to disk, enforcing the per-file and total limits."""
        tmp = self.dir / f"{item.upload_id}.part"
        digest = hashlib.sha256()
        size = 0
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as f:
                for chunk in chunks:
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > self.max_file:
                        raise StagingError(f"file is larger than {self.max_file // (1024 * 1024)} MB")
                    digest.update(chunk)
                    f.write(chunk)
            if size == 0:
                raise StagingError("the file is empty")
            with self._lock:
                if self._used_bytes() + size > self.max_total:
                    raise StagingError("staging space is full; wait for older uploads to expire")
                os.replace(tmp, self._path(item.upload_id))
                item.size = size
                item.sha256 = digest.hexdigest()
                item.token_hash = None
            return item
        except BaseException:
            tmp.unlink(missing_ok=True)
            self._drop(item.upload_id)
            raise

    # -- upload URL --------------------------------------------------------
    def reserve(self, owner: str, filename: str, content_type: str | None = None) -> tuple[Staged, str]:
        """Create a staged slot and a one-time token for uploading its bytes."""
        item = self._new(owner, filename, content_type, "upload")
        token = secrets.token_urlsafe(32)
        with self._lock:
            item.token_hash = _hash(token)
            item.token_expires = self.clock() + self.token_ttl
        return item, token

    def claim_token(self, token: str) -> Staged:
        """Return the slot for an unused, unexpired token and burn the token (single use)."""
        if not token or len(token) > 100:
            raise StagingError("unknown or used upload link")
        h = _hash(token)
        with self._lock:
            self._prune()
            for item in self._items.values():
                if item.token_hash and secrets.compare_digest(item.token_hash, h):
                    if item.token_expires < self.clock():
                        break
                    item.token_hash = ""  # burnt: single use
                    return item
        raise StagingError("unknown, used or expired upload link")

    def accept(self, token: str, chunks: Iterable[bytes]) -> Staged:
        item = self.claim_token(token)
        return self._write(item, chunks)

    # -- fetching a URL ----------------------------------------------------
    def fetch(
        self,
        owner: str,
        url: str,
        filename: str | None = None,
        *,
        github_token: str | None = None,
        opener: Callable[..., tuple[int, dict[str, str], Iterable[bytes]]] | None = None,
    ) -> Staged:
        opener = opener or open_public_https
        target, headers = github_request(url, github_token)
        status, resp_headers, body = opener(target, headers, max_redirects=MAX_REDIRECTS)
        if status != 200:
            close = getattr(body, "close", None)
            if close:
                close()
            hint = ""
            if status == 404 and urlsplit(url).hostname in GITHUB_HOSTS and not github_token:
                hint = " (a private GitHub file needs [attachments] github_token_command)"
            raise StagingError(f"download failed: HTTP {status}{hint}")
        name = filename or _filename_from(resp_headers, url)
        item = self._new(owner, name, resp_headers.get("content-type"), "url")
        length = resp_headers.get("content-length")
        if length and length.isdigit() and int(length) > self.max_file:
            self._drop(item.upload_id)
            raise StagingError(f"file is larger than {self.max_file // (1024 * 1024)} MB")
        return self._write(item, body)

    # -- use ---------------------------------------------------------------
    def get(self, owner: str, upload_id: str) -> tuple[bytes, str, str]:
        if not isinstance(upload_id, str) or not _ID.match(upload_id):
            raise StagingError(f"{upload_id!r} is not an upload_id")
        with self._lock:
            self._prune()
            item = self._items.get(upload_id)
            if item is None or item.owner != owner:
                raise StagingError(f"upload {upload_id} not found or expired; stage the file again")
            if not item.ready:
                raise StagingError(f"upload {upload_id} has no content yet; send the file to its upload_url first")
            path = self._path(upload_id)
        return path.read_bytes(), item.content_type, item.filename

    def status(self, owner: str, upload_id: str) -> dict[str, Any]:
        with self._lock:
            self._prune()
            item = self._items.get(upload_id)
            if item is None or item.owner != owner:
                raise StagingError(f"upload {upload_id} not found or expired")
            return item.info()

    def list(self, owner: str) -> list[dict[str, Any]]:
        with self._lock:
            self._prune()
            return [i.info() for i in self._items.values() if i.owner == owner]

    def delete(self, owner: str, upload_id: str) -> None:
        with self._lock:
            item = self._items.get(upload_id)
            if item is None or item.owner != owner:
                raise StagingError(f"upload {upload_id} not found or expired")
        self._drop(upload_id)


# -- helpers ------------------------------------------------------------------
_GH_BLOB = re.compile(r"^/([^/]+)/([^/]+)/(?:blob|raw)/([^/]+)/(.+)$")
_GH_RAW = re.compile(r"^/([^/]+)/([^/]+)/([^/]+)/(.+)$")


def github_request(url: str, token: str | None) -> tuple[str, dict[str, str]]:
    """Map a GitHub file URL to the contents API when a token is configured.

    The token goes only to api.github.com; any other URL is fetched without credentials."""
    headers = {"User-Agent": "icloud-domain-mail", "Accept": "*/*"}
    parts = urlsplit(url)
    if not token or parts.scheme != "https":
        return url, headers
    host = (parts.hostname or "").lower()
    m = None
    if host == "github.com":
        m = _GH_BLOB.match(parts.path)
    elif host == "raw.githubusercontent.com":
        m = _GH_RAW.match(parts.path)
    if not m:
        return url, headers
    owner, repo, ref, path = (unquote(g) for g in m.groups())
    api = f"https://api.github.com/repos/{quote(owner)}/{quote(repo)}/contents/{quote(path)}?ref={quote(ref, safe='')}"
    return api, {
        **headers,
        "Accept": "application/vnd.github.raw",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _filename_from(headers: dict[str, str], url: str) -> str:
    cd = headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE) or re.search(r'filename="?([^";]+)"?', cd)
    if m:
        return unquote(m.group(1))
    tail = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    return tail or "download"


def _public_ip(host: str, port: int) -> str:
    """Resolve ``host`` and return an address that is public, or refuse."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise StagingError(f"cannot resolve {host}") from e
    for *_, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise StagingError(f"{host} resolves to a non-public address; refused")
    return infos[0][4][0]


class _PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to a pre-checked IP, with SNI and certificate checks for the real host name."""

    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def open_public_https(
    url: str, headers: dict[str, str], *, max_redirects: int = MAX_REDIRECTS, timeout: float = FETCH_TIMEOUT
) -> tuple[int, dict[str, str], Iterable[bytes]]:
    """GET an https URL on a public address, following redirects (re-checked each hop).

    Credentials are dropped as soon as a redirect leaves the original host."""
    first_host = urlsplit(url).hostname
    for _ in range(max_redirects + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise StagingError("only https:// URLs can be fetched")
        if parts.username or parts.password:
            raise StagingError("URLs with a user name or password are refused")
        host = parts.hostname.lower()
        port = parts.port or 443
        if port != 443:
            raise StagingError("only the standard https port (443) is allowed")
        ip = _public_ip(host, port)
        if host != first_host:
            headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
        conn = _PinnedHTTPS(host, ip, port, timeout)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn.request("GET", path, headers={**headers, "Host": host})
        resp = conn.getresponse()
        if resp.status in (301, 302, 303, 307, 308):
            loc = resp.getheader("location")
            resp.read(65536)
            conn.close()
            if not loc:
                raise StagingError("redirect without a location")
            url = urljoin(url, loc)
            continue
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}

        def body(resp=resp, conn=conn):
            try:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        return
                    yield chunk
            finally:
                conn.close()

        return resp.status, resp_headers, body()
    raise StagingError("too many redirects")
