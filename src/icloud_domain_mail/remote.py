"""Remote mode: serve the MCP tools over streamable HTTP behind a single-owner OAuth login.

Meant for a small always-on server behind a TLS reverse proxy (e.g. Caddy), so that
Claude on the web, mobile or in cloud sessions can use the mailbox as a custom connector.

Security model
* One owner. The login page asks for an owner passphrase, read from ``passphrase_command``
  (e.g. a cloud secret store); it is never stored by this program.
* Every tool except ``save_attachment`` is listed. Organising (move, flags, new folders) and sending
  are refused at call time unless ``allow_organize`` / ``allow_send`` are set; sending also needs
  ``[send] enabled``. They stay listed when off, because a client keeps the tool list it first saw.
  Saving attachments to the server's disk is never offered (``get_attachment`` returns the bytes).
* Large attachments arrive through a one-time ``/upload/<token>`` link (``create_upload_url``) or
  a server-side download (``attach_from_url``); see ``staging.py``.
* OAuth 2.1 with dynamic client registration, PKCE (enforced by the SDK), redirect URIs limited
  to ``allowed_redirect_hosts``. Tokens are random; only their SHA-256 is kept on disk.
* Changing the passphrase invalidates every token issued before.
* Failed logins are limited per client address and globally.

Config (``[remote]`` table in the same config.toml)::

    [remote]
    public_url = "https://mail-mcp.example.com"         # where the proxy serves this server
    passphrase_command = "python3 /path/get_secret.py login-passphrase"   # or:
    # passphrase_env = "ICLOUD_REMOTE_PASSPHRASE"     # read from an environment variable (cloud secret)
    allowed_redirect_hosts = ["claude.ai", "claude.com", "localhost", "127.0.0.1"]
    access_token_minutes = 60
    refresh_token_days = 30
    allow_organize = false      # move_message, set_flags, create_folder
    allow_send = false          # send_message, send_reply, send_draft (also needs [send] enabled = true)
    # client_ip_header = "Fly-Client-IP"   # header the hosting platform's proxy sets to the caller's IP

Environment overrides (for containers): ICLOUD_REMOTE_PUBLIC_URL, ICLOUD_REMOTE_PASSPHRASE_ENV,
ICLOUD_REMOTE_ALLOW_ORGANIZE, ICLOUD_REMOTE_ALLOW_SEND, ICLOUD_REMOTE_CLIENT_IP_HEADER.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import shlex
import subprocess
import threading
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .config import ConfigError, default_config_path

log = logging.getLogger("icloud-domain-mail.remote")
audit = logging.getLogger("icloud-domain-mail.audit")

SCOPE = "mail"
REMOTE_TOOLS = frozenset(
    {
        "get_capabilities",
        "list_folders",
        "search_messages",
        "get_message",
        "get_thread",
        "get_attachment",
        "check_new_mail",
        "create_draft",
        "draft_reply",
        "update_draft",
        "create_upload_url",
        "attach_from_url",
        "list_uploads",
        "list_scheduled",
        "cancel_scheduled",
    }
)
ORGANIZE_TOOLS = frozenset({"move_message", "set_flags", "create_folder"})
SEND_TOOLS = frozenset({"send_message", "send_reply", "send_draft"})
MAX_CLIENTS = 50
CODE_TTL = 300
PENDING_TTL = 600
IP_FAILS_PER_HOUR = 5
GLOBAL_FAILS_PER_DAY = 20


@dataclass
class RemoteSettings:
    public_url: str
    passphrase_command: str | None
    state_dir: Path
    allowed_redirect_hosts: tuple[str, ...] = ("claude.ai", "claude.com", "localhost", "127.0.0.1")
    access_ttl: int = 3600
    refresh_ttl: int = 30 * 86400
    trusted_proxies: tuple[str, ...] = ("127.0.0.1", "::1")
    passphrase_env: str | None = None
    allow_organize: bool = False
    allow_send: bool = False
    client_ip_header: str | None = None

    @property
    def host(self) -> str:
        return urlparse(self.public_url).netloc

    def tool_names(self) -> frozenset[str]:
        """Every tool listed remotely (switched-off ones are refused at call time)."""
        return REMOTE_TOOLS | ORGANIZE_TOOLS | SEND_TOOLS

    def enabled_tool_names(self) -> frozenset[str]:
        names = set(REMOTE_TOOLS)
        if self.allow_organize:
            names |= ORGANIZE_TOOLS
        if self.allow_send:
            names |= SEND_TOOLS
        return frozenset(names)


def _flag(value: object, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "0", "false", "no", ""}:
        return value.strip().lower() in {"1", "true", "yes"}
    raise ConfigError(f"[remote] {name} must be true or false")


def load_remote_settings(path: Path | None, state_dir: Path) -> RemoteSettings:
    cfg_path = path or default_config_path()
    data: dict[str, Any] = {}
    if cfg_path.exists() or path is not None:
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8")).get("remote", {})
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise ConfigError(f"{cfg_path}: {e}") from e
    env = os.environ
    url = str(env.get("ICLOUD_REMOTE_PUBLIC_URL") or data.get("public_url", "")).rstrip("/")
    if not url.startswith("https://"):
        raise ConfigError("[remote] public_url must be an https:// URL")
    cmd = data.get("passphrase_command")
    pass_env = env.get("ICLOUD_REMOTE_PASSPHRASE_ENV") or data.get("passphrase_env")
    if not cmd and not pass_env:
        raise ConfigError("[remote] set passphrase_command or passphrase_env")
    hosts = tuple(data.get("allowed_redirect_hosts") or RemoteSettings.allowed_redirect_hosts)
    organize = env.get("ICLOUD_REMOTE_ALLOW_ORGANIZE", data.get("allow_organize", False))
    send = env.get("ICLOUD_REMOTE_ALLOW_SEND", data.get("allow_send", False))
    ip_header = env.get("ICLOUD_REMOTE_CLIENT_IP_HEADER") or data.get("client_ip_header")
    return RemoteSettings(
        public_url=url,
        passphrase_command=None if pass_env else cmd,
        passphrase_env=pass_env or None,
        state_dir=state_dir,
        allowed_redirect_hosts=hosts,
        access_ttl=int(data.get("access_token_minutes", 60)) * 60,
        refresh_ttl=int(data.get("refresh_token_days", 30)) * 86400,
        allow_organize=_flag(organize, "allow_organize"),
        allow_send=_flag(send, "allow_send"),
        client_ip_header=str(ip_header).strip() or None if ip_header else None,
    )


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class _Pending:
    client_id: str
    params: AuthorizationParams
    expires: float


@dataclass
class _Limiter:
    per_ip: dict[str, list[float]] = field(default_factory=dict)
    global_fails: list[float] = field(default_factory=list)

    def blocked(self, ip: str, now: float) -> bool:
        self.global_fails = [t for t in self.global_fails if now - t < 86400]
        recent = [t for t in self.per_ip.get(ip, []) if now - t < 3600]
        self.per_ip[ip] = recent
        return len(recent) >= IP_FAILS_PER_HOUR or len(self.global_fails) >= GLOBAL_FAILS_PER_DAY

    def fail(self, ip: str, now: float) -> None:
        self.per_ip.setdefault(ip, []).append(now)
        self.global_fails.append(now)


class OwnerOAuthProvider:
    """OAuth authorization server for exactly one person (the mailbox owner)."""

    def __init__(self, settings: RemoteSettings, passphrase: Any = None) -> None:
        self.s = settings
        self._passphrase_fn = passphrase or self._run_passphrase_command
        self._pass_cache: tuple[float, str] | None = None
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._limiter = _Limiter()
        self._file = settings.state_dir / "remote_auth.json"
        self._state = self._load()

    # -- state --------------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {
            "clients": data.get("clients", {}),
            "access": data.get("access", {}),
            "refresh": data.get("refresh", {}),
        }

    def _save(self) -> None:
        self.s.state_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for kind in ("access", "refresh"):
            self._state[kind] = {k: v for k, v in self._state[kind].items() if v["expires_at"] > now}
        tmp = self._file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._state, f)
        os.replace(tmp, self._file)

    def revoke_all(self) -> None:
        with self._lock:
            self._state["access"], self._state["refresh"] = {}, {}
            self._save()

    # -- passphrase -----------------------------------------------------------
    def _run_passphrase_command(self) -> str:
        if self.s.passphrase_env:
            value = os.environ.get(self.s.passphrase_env, "")
            if not value:
                raise ConfigError(f"environment variable {self.s.passphrase_env} is empty")
            return value.strip()
        if not self.s.passphrase_command:
            raise ConfigError("[remote] set passphrase_command or passphrase_env")
        out = subprocess.run(  # noqa: S603 - command comes from the owner's config file
            shlex.split(self.s.passphrase_command), capture_output=True, text=True, timeout=20, check=True
        )
        return out.stdout.strip()

    def _passphrase(self) -> str:
        now = time.time()
        if self._pass_cache and now - self._pass_cache[0] < 300:
            return self._pass_cache[1]
        value = self._passphrase_fn()
        if len(value) < 20:
            raise ConfigError("the owner passphrase must be at least 20 characters")
        self._pass_cache = (now, value)
        return value

    def _pass_fingerprint(self) -> str:
        return _h("fingerprint:" + self._passphrase())[:16]

    def check_passphrase(self, attempt: str) -> bool:
        return hmac.compare_digest(_h(attempt), _h(self._passphrase()))

    # -- clients ---------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self._state["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            host = urlparse(str(uri)).hostname or ""
            if host not in self.s.allowed_redirect_hosts:
                raise RegistrationError(
                    error="invalid_redirect_uri", error_description=f"redirect host {host} not allowed"
                )
        with self._lock:
            clients = self._state["clients"]
            if len(clients) >= MAX_CLIENTS:
                oldest = min(clients, key=lambda k: clients[k].get("client_id_issued_at") or 0)
                clients.pop(oldest)
            clients[client_info.client_id] = client_info.model_dump(mode="json")
            self._save()
        audit.info("client registered %s %s", client_info.client_id, client_info.client_name)

    # -- authorization -----------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        host = urlparse(str(params.redirect_uri)).hostname or ""
        if host not in self.s.allowed_redirect_hosts:
            raise AuthorizeError(error="invalid_request", error_description="redirect host not allowed")
        req = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._pending = {k: v for k, v in self._pending.items() if v.expires > now}
            self._pending[req] = _Pending(client.client_id, params, now + PENDING_TTL)
        return f"{self.s.public_url}/login?req={req}"

    def _client_ip(self, request: Request) -> str:
        peer = request.client.host if request.client else "?"
        if self.s.client_ip_header:
            # Set by the hosting platform's edge proxy (e.g. Fly-Client-IP), which overwrites
            # any value the caller sends; only enable it when the app is reachable only through it.
            value = request.headers.get(self.s.client_ip_header, "").strip()
            if value:
                return value
        fwd = request.headers.get("x-forwarded-for")
        if fwd and peer in self.s.trusted_proxies:
            return fwd.split(",")[-1].strip()
        return peer

    async def login_page(self, request: Request) -> Response:
        req = request.query_params.get("req", "") if request.method == "GET" else ""
        if request.method == "GET":
            return _login_html(req, "", self._what())
        form = await request.form()
        req = str(form.get("req", ""))
        attempt = str(form.get("passphrase", ""))
        ip = self._client_ip(request)
        now = time.time()
        with self._lock:
            pending = self._pending.get(req)
            if pending is None or pending.expires < now:
                return _login_html("", "This sign-in request expired. Start again from Claude.", status=400)
            if self._limiter.blocked(ip, now):
                audit.warning("login blocked (rate limit) ip=%s", ip)
                return _login_html(req, "Too many failed attempts. Try again later.", self._what(), status=429)
            ok = self.check_passphrase(attempt)
            if not ok:
                self._limiter.fail(ip, now)
                audit.warning("login failed ip=%s", ip)
                return _login_html(req, "Wrong passphrase.", self._what(), status=401)
            self._pending.pop(req, None)
            code = secrets.token_urlsafe(32)
            p = pending.params
            self._codes[code] = AuthorizationCode(
                code=code,
                scopes=p.scopes or [SCOPE],
                expires_at=now + CODE_TTL,
                client_id=pending.client_id,
                code_challenge=p.code_challenge,
                redirect_uri=p.redirect_uri,
                redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,
                resource=p.resource,
                subject="owner",
            )
        audit.info("login ok ip=%s client=%s", ip, pending.client_id)
        return RedirectResponse(construct_redirect_uri(str(p.redirect_uri), code=code, state=p.state), status_code=302)

    def _what(self) -> str:
        parts = ["read mail", "save drafts"]
        if self.s.allow_organize:
            parts.append("move, flag and file messages")
        if self.s.allow_send:
            parts.append("send mail as you")
        return ", ".join(parts[:-1]) + " and " + parts[-1]

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    # -- tokens -------------------------------------------------------------------
    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        now = int(time.time())
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        fp = self._pass_fingerprint()
        base = {"client_id": client_id, "scopes": scopes, "resource": resource, "fp": fp}
        self._state["access"][_h(access)] = {**base, "expires_at": now + self.s.access_ttl}
        self._state["refresh"][_h(refresh)] = {**base, "expires_at": now + self.s.refresh_ttl}
        self._save()
        return OAuthToken(
            access_token=access, expires_in=self.s.access_ttl, scope=" ".join(scopes), refresh_token=refresh
        )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code) -> OAuthToken:
        with self._lock:
            if self._codes.pop(authorization_code.code, None) is None:
                raise TokenError(error="invalid_grant", error_description="authorization code already used")
            token = self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)
        audit.info("token issued client=%s", client.client_id)
        return token

    def _valid(self, rec: dict[str, Any] | None, client_id: str | None = None) -> bool:
        if not rec or rec["expires_at"] < time.time():
            return False
        if client_id is not None and rec["client_id"] != client_id:
            return False
        return hmac.compare_digest(rec.get("fp", ""), self._pass_fingerprint())

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        rec = self._state["refresh"].get(_h(refresh_token))
        if not self._valid(rec, client.client_id):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=rec["client_id"],
            scopes=rec["scopes"],
            expires_at=rec["expires_at"],
            resource=rec.get("resource"),
            subject="owner",
        )

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token, scopes: list[str]):
        with self._lock:
            if self._state["refresh"].pop(_h(refresh_token.token), None) is None:
                raise TokenError(error="invalid_grant", error_description="refresh token already used")
            use = [s for s in scopes if s in refresh_token.scopes] if scopes else refresh_token.scopes
            return self._issue(client.client_id, use, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        rec = self._state["access"].get(_h(token))
        if not self._valid(rec):
            return None
        return AccessToken(
            token=token,
            client_id=rec["client_id"],
            scopes=rec["scopes"],
            expires_at=rec["expires_at"],
            resource=rec.get("resource"),
            subject="owner",
        )

    async def revoke_token(self, token) -> None:
        with self._lock:
            self._state["access"].pop(_h(token.token), None)
            self._state["refresh"].pop(_h(token.token), None)
            self._save()

    async def exchange_identity_assertion(self, client, params):  # pragma: no cover - not offered
        raise TokenError(error="unsupported_grant_type", error_description="not supported")


def _login_html(req: str, error: str, what: str = "read mail and save drafts", status: int = 200) -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>Mail connector sign-in</title>
<style>body{{font-family:system-ui,sans-serif;max-width:26rem;margin:4rem auto;padding:0 1rem;color:#111}}
input{{width:100%;padding:.6rem;font-size:1rem;box-sizing:border-box;margin:.5rem 0}}
button{{padding:.6rem 1.2rem;font-size:1rem}}.err{{color:#b00020}}</style></head><body>
<h1>Mail connector</h1><p>Enter the owner passphrase to let Claude {html.escape(what)}.</p>{err}
<form method="post" action="/login"><input type="hidden" name="req" value="{html.escape(req)}">
<input type="password" name="passphrase" autocomplete="current-password" autofocus required>
<button type="submit">Allow</button></form></body></html>"""
    return HTMLResponse(
        body,
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"},
    )
