"""Scheduled sending: compose now, deliver later, exactly once.

A scheduled message is built completely when it is scheduled (recipients, threading headers, quoted
original, attachments), so nothing depends on what the mailbox or the staging area holds later. It is
kept in ``<state_dir>/scheduled/`` as ``<id>.eml`` (the raw message, Bcc already removed) plus
``<id>.json`` (status and envelope). A background thread in the running server delivers due messages.

Exactly once
* Before delivery the sender creates ``<id>.claim`` with O_CREAT|O_EXCL. Only one process or thread can
  create it, so two servers sharing a state directory never both send the same message.
* The status becomes ``sending`` before the SMTP submission. If the process dies during the submission,
  the item stays ``sending``; the next run marks it ``uncertain`` and never retries it: check *Sent Messages*.
* Errors that prove nothing was submitted (login refused, connection refused, DNS) are retried every
  ``RETRY_SECONDS`` while the message is not yet late. A refused send (sending off, allow-list, daily cap)
  becomes ``failed`` at once.
* A message whose time passed more than ``max_late`` ago (the server was down) is held as ``late`` and not
  sent. Schedule it again if it should still go.

Statuses: scheduled, sending, sent, failed, uncertain, late, cancelled.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import smtplib
import socket
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger("icloud-domain-mail.scheduler")

MAX_AHEAD = timedelta(days=60)
PAST_GRACE = timedelta(minutes=5)
RETRY_SECONDS = 300
STALE_SENDING = timedelta(minutes=10)
KEEP_FINISHED = timedelta(days=30)
CHECK_SECONDS = 30
OPEN = "scheduled"
FINISHED = frozenset({"sent", "failed", "uncertain", "late", "cancelled"})
# Errors that happen before any message data reaches the server: safe to try again.
NOT_SUBMITTED = (
    smtplib.SMTPAuthenticationError,
    smtplib.SMTPConnectError,
    smtplib.SMTPHeloError,
    smtplib.SMTPNotSupportedError,
    ConnectionRefusedError,
    socket.gaierror,
)


class ScheduleError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def parse_send_at(send_at: str, timezone: str | None, now: datetime | None = None) -> tuple[datetime, str]:
    """Return (UTC time, label of the zone the caller meant). Refuse times without a zone, in the past,
    or more than 60 days ahead."""
    now = now or _now()
    try:
        when = datetime.fromisoformat(send_at.strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise ScheduleError(f"send_at {send_at!r} is not an ISO 8601 date and time, e.g. 2026-12-22T09:00") from e
    zone_label = None
    if timezone:
        try:
            zone = ZoneInfo(timezone.strip())
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ScheduleError(f"unknown timezone {timezone!r}; use an IANA name such as Europe/London") from e
        zone_label = timezone.strip()
        if when.tzinfo is None:
            when = when.replace(tzinfo=zone)
    if when.tzinfo is None:
        raise ScheduleError(
            "send_at has no time zone: add timezone (e.g. 'Australia/Melbourne') or an offset (e.g. +11:00)"
        )
    utc = when.astimezone(UTC)
    if utc < now - PAST_GRACE:
        raise ScheduleError(f"send_at {utc.isoformat()} is in the past (now {now.isoformat(timespec='seconds')})")
    if utc > now + MAX_AHEAD:
        raise ScheduleError("send_at is more than 60 days ahead")
    return utc, zone_label or when.strftime("UTC%z")


def local_view(utc_iso: str, zone_label: str | None) -> str:
    """The send time as the caller sees it, e.g. 'Tue 2026-12-22 09:00 Europe/London'."""
    when = datetime.fromisoformat(utc_iso)
    zone = None
    if zone_label and not zone_label.startswith("UTC"):
        try:
            zone = ZoneInfo(zone_label)
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
    if zone is not None:
        return f"{when.astimezone(zone):%a %Y-%m-%d %H:%M} {zone_label}"
    if zone_label and zone_label.startswith("UTC") and len(zone_label) == 8:
        sign = 1 if zone_label[3] == "+" else -1
        offset = timedelta(hours=int(zone_label[4:6]), minutes=int(zone_label[6:8])) * sign
        return f"{when + offset:%a %Y-%m-%d %H:%M} {zone_label}"
    return f"{when:%a %Y-%m-%d %H:%M} UTC"


class ScheduleStore:
    """Files of scheduled messages. Safe across threads; claims are safe across processes."""

    def __init__(self, state_dir: Path):
        self.dir = state_dir / "scheduled"
        self._lock = threading.RLock()

    # -- files ----------------------------------------------------------------
    def _meta_path(self, sid: str) -> Path:
        if not sid.startswith("sch_") or any(c in sid for c in "/\\.:") or len(sid) > 64:
            raise ScheduleError(f"no scheduled message {sid!r}")
        return self.dir / f"{sid}.json"

    def _write_meta(self, meta: dict[str, Any]) -> None:
        meta["updated_at"] = _now().isoformat(timespec="seconds")
        path = self._meta_path(meta["id"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def get(self, sid: str) -> dict[str, Any]:
        try:
            return json.loads(self._meta_path(sid).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise ScheduleError(f"no scheduled message {sid!r}") from e

    def raw(self, sid: str) -> bytes:
        return (self.dir / f"{sid}.eml").read_bytes()

    def all(self) -> list[dict[str, Any]]:
        out = []
        if not self.dir.exists():
            return out
        for p in sorted(self.dir.glob("sch_*.json")):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                log.warning("unreadable schedule file %s", p.name)
        out.sort(key=lambda m: m.get("send_at", ""))
        return out

    def add(self, raw: bytes, meta: dict[str, Any]) -> dict[str, Any]:
        """Store a new item. ``meta`` needs send_at (UTC ISO); id and status are filled in."""
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            key = meta.get("idempotency_key")
            if key:
                for old in self.all():
                    if old.get("idempotency_key") == key and old.get("status") != "cancelled":
                        return {**old, "duplicate": True}
            stamp = datetime.fromisoformat(meta["send_at"]).strftime("%Y%m%dT%H%MZ")
            sid = f"sch_{stamp}_{secrets.token_hex(4)}"
            (self.dir / f"{sid}.eml").write_bytes(raw)
            meta = {
                **meta,
                "id": sid,
                "status": OPEN,
                "attempts": 0,
                "created_at": _now().isoformat(timespec="seconds"),
            }
            self._write_meta(meta)
            return meta

    def update(self, sid: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            meta = self.get(sid)
            meta.update(fields)
            self._write_meta(meta)
            return meta

    def claim(self, sid: str) -> bool:
        """Take the one-time right to finish this item (send or cancel). False if someone else has it."""
        try:
            fd = os.open(self.dir / f"{sid}.claim", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w") as f:
            f.write(f"{os.getpid()} {_now().isoformat(timespec='seconds')}\n")
        return True

    def release(self, sid: str) -> None:
        """Give a claim back (only for an item that goes back to 'scheduled' for a retry)."""
        try:
            (self.dir / f"{sid}.claim").unlink()
        except FileNotFoundError:
            pass

    def prune(self, now: datetime | None = None) -> None:
        cutoff = ((now or _now()) - KEEP_FINISHED).isoformat()
        for meta in self.all():
            if meta.get("status") in FINISHED and meta.get("updated_at", "") < cutoff:
                for ext in (".json", ".eml", ".claim"):
                    try:
                        (self.dir / f"{meta['id']}{ext}").unlink()
                    except FileNotFoundError:
                        pass


def public(meta: dict[str, Any]) -> dict[str, Any]:
    """What tools show about an item."""
    keys = (
        "id",
        "status",
        "send_at",
        "send_at_local",
        "from",
        "to",
        "cc",
        "bcc",
        "subject",
        "attachments",
        "in_reply_to",
        "message_id",
        "source",
        "send_rules",
        "attempts",
        "error",
        "sent_at",
        "refused_recipients",
        "warning",
        "created_at",
        "updated_at",
    )
    return {k: meta[k] for k in keys if meta.get(k) not in (None, [], "")}


class Scheduler:
    """Background loop that calls ``service.run_due_scheduled()`` every ``interval`` seconds."""

    def __init__(self, service, interval: float = CHECK_SECONDS, notify: Callable[[str, str], None] | None = None):
        self.service = service
        self.interval = interval
        self.notify = notify
        self.stop = threading.Event()

    def tick(self) -> list[dict[str, Any]]:
        done = self.service.run_due_scheduled()
        for item in done:
            self._tell(item)
        return done

    def _tell(self, item: dict[str, Any]) -> None:
        if not self.notify:
            return
        status = item.get("status")
        titles = {
            "sent": "Scheduled mail sent",
            "failed": "Scheduled mail NOT sent",
            "late": "Scheduled mail held (late)",
            "uncertain": "Scheduled mail: check Sent",
        }
        if status not in titles:
            return
        body = f"To: {item.get('to') or item.get('bcc') or '?'}\n{item.get('subject') or ''}"
        if item.get("error"):
            body += f"\n{item['error']}"
        try:
            self.notify(titles[status], body)
        except Exception as e:  # noqa: BLE001 - a notice must never stop the sender
            log.warning("scheduler notice failed: %s", type(e).__name__)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - keep the loop alive
                log.warning("scheduler: %s: %s", type(e).__name__, e)
            self.stop.wait(self.interval)


def start_in_background(service, notify: Callable[[str, str], None] | None = None) -> Scheduler:
    s = Scheduler(service, notify=notify)
    threading.Thread(target=s.run, name="scheduled-sender", daemon=True).start()
    return s
