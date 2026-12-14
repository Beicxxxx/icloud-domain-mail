"""Push a short notice to the owner's phone when new mail arrives.

A watcher keeps one IMAP connection on the inbox and waits with IDLE (Python 3.14+; iCloud
offers IDLE) or, on older Pythons, polls with NOOP. When the folder changes it asks the mail
service for new messages under its own cursor (consumer ``push``) and sends one notice per
batch to ntfy and/or Telegram. Nothing is marked as read, and nothing about the mail is kept.

Config (``[notify]`` table)::

    [notify]
    enabled = true
    folders = ["INBOX"]
    ntfy_url = "https://ntfy.sh/<long-random-topic>"   # or a self-hosted ntfy server
    # ntfy_token_env = "NTFY_TOKEN"                    # access token, if the topic needs one
    telegram_token_env = "TELEGRAM_BOT_TOKEN"          # bot token, read from this variable
    telegram_chat_id = "123456789"
    include_subject = true      # false: only the sender's name is sent to the push service
    poll_seconds = 60           # without IDLE: how often to ask the server
    idle_seconds = 1500         # IDLE is renewed this often (servers drop it after ~30 min)

Environment overrides: ICLOUD_NOTIFY_ENABLED, ICLOUD_NOTIFY_NTFY_URL, ICLOUD_NOTIFY_TELEGRAM_CHAT_ID.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path
from typing import Any

from .config import ConfigError, Settings, default_config_path

log = logging.getLogger("icloud-domain-mail.notify")

CONSUMER = "push"
MAX_LINES = 5
_CTRL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class NotifySettings:
    enabled: bool = False
    folders: tuple[str, ...] = ("INBOX",)
    ntfy_url: str | None = None
    ntfy_token_env: str | None = None
    telegram_token_env: str | None = None
    telegram_chat_id: str | None = None
    include_subject: bool = True
    poll_seconds: int = 60
    idle_seconds: int = 1500

    @property
    def channels(self) -> list[str]:
        out = []
        if self.ntfy_url:
            out.append("ntfy")
        if self.telegram_token_env and self.telegram_chat_id:
            out.append("telegram")
        return out


def _flag(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes"}


def load_notify_settings(path: Path | None = None) -> NotifySettings:
    cfg_path = path or default_config_path()
    data: dict = {}
    if cfg_path.exists():
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8")).get("notify", {})
    if not isinstance(data, dict):
        raise ConfigError("[notify] must be a table")
    enabled = data.get("enabled", False)
    if os.environ.get("ICLOUD_NOTIFY_ENABLED") is not None:
        enabled = _flag(os.environ["ICLOUD_NOTIFY_ENABLED"])
    ntfy_url = os.environ.get("ICLOUD_NOTIFY_NTFY_URL") or data.get("ntfy_url")
    chat_id = os.environ.get("ICLOUD_NOTIFY_TELEGRAM_CHAT_ID") or data.get("telegram_chat_id")
    folders = data.get("folders", ["INBOX"])
    if isinstance(folders, str):
        folders = [folders]
    if not isinstance(folders, list) or not all(isinstance(f, str) and f for f in folders):
        raise ConfigError("notify.folders must be a list of folder names")
    for key in ("poll_seconds", "idle_seconds"):
        v = data.get(key)
        if v is not None and (not isinstance(v, int) or v < 10):
            raise ConfigError(f"notify.{key} must be a whole number of seconds, at least 10")
    if ntfy_url:
        u = urllib.parse.urlparse(ntfy_url)
        if u.scheme != "https" or not u.netloc or len(u.path.strip("/")) < 1:
            raise ConfigError("notify.ntfy_url must be an https URL ending in a topic name")
    ns = NotifySettings(
        enabled=bool(enabled),
        folders=tuple(folders),
        ntfy_url=ntfy_url or None,
        ntfy_token_env=data.get("ntfy_token_env"),
        telegram_token_env=data.get("telegram_token_env", "TELEGRAM_BOT_TOKEN" if chat_id else None),
        telegram_chat_id=str(chat_id) if chat_id else None,
        include_subject=bool(data.get("include_subject", True)),
        poll_seconds=int(data.get("poll_seconds", 60)),
        idle_seconds=int(data.get("idle_seconds", 1500)),
    )
    if ns.enabled and not ns.channels:
        raise ConfigError("[notify] is enabled but has no channel: set ntfy_url, or telegram_chat_id and a bot token")
    return ns


# -- formatting ---------------------------------------------------------------
def _clean(text: str | None, limit: int) -> str:
    text = _CTRL.sub(" ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _sender(from_header: str | None) -> str:
    name, addr = parseaddr(from_header or "")
    return _clean(name or addr or "unknown sender", 60)


def format_notice(messages: list[dict[str, Any]], include_subject: bool) -> tuple[str, str]:
    """Return (title, body) for a batch of message summaries."""
    n = len(messages)
    title = "1 new email" if n == 1 else f"{n} new emails"
    lines = []
    for m in messages[:MAX_LINES]:
        who = _sender(m.get("from"))
        subject = _clean(m.get("subject"), 120) if include_subject else ""
        lines.append(f"{who}: {subject}" if subject else who)
    if n > MAX_LINES:
        lines.append(f"+{n - MAX_LINES} more")
    return title, "\n".join(lines)


# -- channels -----------------------------------------------------------------
def _post(url: str, data: bytes, headers: dict[str, str], timeout: float = 15) -> None:
    if not url.startswith("https://"):
        raise ValueError("notices are only sent over https")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310 - https only
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        resp.read(1024)


def send_notice(ns: NotifySettings, title: str, body: str, post: Callable[..., None] = _post) -> list[str]:
    """Send to every configured channel. Returns the channels that failed (never raises)."""
    failed: list[str] = []
    if ns.ntfy_url:
        headers = {"Title": title, "Tags": "email"}  # titles are ASCII; the body carries names and subjects
        token = os.environ.get(ns.ntfy_token_env) if ns.ntfy_token_env else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            post(ns.ntfy_url, body.encode("utf-8"), headers)
        except (urllib.error.URLError, OSError, ValueError) as e:
            log.warning("ntfy notice failed: %s", type(e).__name__)
            failed.append("ntfy")
    if ns.telegram_token_env and ns.telegram_chat_id:
        token = os.environ.get(ns.telegram_token_env, "")
        if not token:
            log.warning("telegram notice skipped: %s is not set", ns.telegram_token_env)
            failed.append("telegram")
        else:
            payload = json.dumps(
                {"chat_id": ns.telegram_chat_id, "text": f"{title}\n{body}", "disable_web_page_preview": True}
            ).encode()
            try:
                post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    payload,
                    {"Content-Type": "application/json"},
                )
            except (urllib.error.URLError, OSError, ValueError) as e:
                log.warning("telegram notice failed: %s", type(e).__name__)  # never log the URL: it holds the token
                failed.append("telegram")
    return failed


# -- the watcher --------------------------------------------------------------
class Watcher:
    """Wait for new mail and push notices. ``run`` blocks until ``stop`` is set."""

    def __init__(self, settings: Settings, ns: NotifySettings, service=None, post: Callable[..., None] = _post):
        from .service import MailService

        self.settings = settings
        self.ns = ns
        self.service = service or MailService(settings)
        self.post = post
        self.stop = threading.Event()
        self.own = settings.own_addresses()

    def check_once(self) -> int:
        """Look for new mail now and notify. Returns how many messages were announced."""
        result = self.service.check_new_mail(list(self.ns.folders), consumer=CONSUMER, advance=True)
        fresh = [m for m in result["messages"] if parseaddr(m.get("from") or "")[1].lower() not in self.own]
        if fresh:
            title, body = format_notice(fresh, self.ns.include_subject)
            send_notice(self.ns, title, body, self.post)
            log.info("announced %d new message(s)", len(fresh))
        return len(fresh)

    def run(self) -> None:
        backoff = 30.0
        while not self.stop.is_set():
            try:
                self.check_once()  # also sets the starting point on the first run
                with self.service.session() as imap:
                    folder = self.service._resolve_folder(imap, self.ns.folders[0])
                    imap.select(folder)
                    idle = hasattr(imap.conn, "idle") and "IDLE" in imap.capabilities
                    wait = self.ns.idle_seconds if idle else self.ns.poll_seconds
                    log.info("watching %s with %s", folder, "IDLE" if idle else f"polling every {wait}s")
                    backoff = 30.0
                    quiet = 0.0
                    while not self.stop.is_set():
                        changed = imap.wait_for_change(wait)
                        quiet += wait
                        # Other watched folders have no IDLE of their own: check them now and then too.
                        if changed or quiet >= self.ns.idle_seconds:
                            self.check_once()
                            quiet = 0.0
            except Exception as e:  # noqa: BLE001 - keep watching; iCloud drops idle connections
                log.warning("watcher: %s; retrying in %ds", type(e).__name__, int(backoff))
                if self.stop.wait(backoff):
                    return
                backoff = min(backoff * 2, 900.0)


def start_in_background(settings: Settings, ns: NotifySettings) -> Watcher:
    w = Watcher(settings, ns)
    threading.Thread(target=w.run, name="new-mail-watcher", daemon=True).start()
    return w
