"""The send gate: off by default, recipient allow-list, daily cap, idempotency.

State lives in a small JSON file in the state directory so the daily cap and
idempotency keys survive a restart of the MCP host.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import date, datetime, timedelta
from email.utils import getaddresses
from pathlib import Path

from .config import SendPolicy

IDEMPOTENCY_TTL = timedelta(days=7)


class SendBlocked(PermissionError):
    pass


def bare(addresses: list[str]) -> list[str]:
    return [a.strip().lower() for _, a in getaddresses(addresses) if a.strip()]


def recipient_allowed(address: str, allow: tuple[str, ...]) -> bool:
    if not allow:
        return True
    address = address.lower()
    domain = address.rsplit("@", 1)[-1]
    for rule in allow:
        if rule.startswith("@"):
            if domain == rule[1:] or domain.endswith("." + rule[1:]):
                return True
        elif address == rule:
            return True
    return False


class SendLedger:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "send-ledger.json"
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def _prune(self, data: dict) -> dict:
        today = date.today().isoformat()
        counts = data.get("counts", {})
        data["counts"] = {today: counts.get(today, 0)}
        cutoff = (datetime.now() - IDEMPOTENCY_TTL).isoformat()
        data["keys"] = {k: v for k, v in data.get("keys", {}).items() if v.get("at", "") >= cutoff}
        return data

    @staticmethod
    def check_policy(policy: SendPolicy, recipients: list[str]) -> None:
        """Raise SendBlocked unless sending is on and every recipient is allowed (no cap, no key)."""
        if not policy.enabled:
            raise SendBlocked(
                "sending is disabled. A draft was not sent. Save a draft instead, or ask the user "
                "to set [send] enabled = true in the config."
            )
        if not recipients:
            raise SendBlocked("no recipients")
        blocked = [r for r in recipients if not recipient_allowed(r, policy.allow_recipients)]
        if blocked:
            raise SendBlocked(f"recipients not in the send allow-list: {', '.join(blocked)}")

    def check(self, policy: SendPolicy, recipients: list[str], idempotency_key: str | None) -> dict | None:
        """Raise SendBlocked if not allowed; return a previous result for a repeated key."""
        self.check_policy(policy, recipients)
        with self._lock:
            data = self._prune(self._load())
            if idempotency_key and idempotency_key in data["keys"]:
                return data["keys"][idempotency_key].get("result")
            sent_today = data["counts"].get(date.today().isoformat(), 0)
            if policy.max_per_day and sent_today >= policy.max_per_day:
                raise SendBlocked(f"daily send limit reached ({policy.max_per_day}); try tomorrow")
        return None

    def record(self, idempotency_key: str | None, result: dict) -> None:
        with self._lock:
            data = self._prune(self._load())
            today = date.today().isoformat()
            data["counts"][today] = data["counts"].get(today, 0) + 1
            if idempotency_key:
                data["keys"][idempotency_key] = {"at": datetime.now().isoformat(), "result": result}
            self._save(data)
