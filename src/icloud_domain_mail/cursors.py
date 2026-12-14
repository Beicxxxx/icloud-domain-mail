"""Where each reader of new mail got to: per consumer, per folder, a (UIDVALIDITY, last UID) mark.

Kept in ``state_dir/new_mail_cursors.json`` so that a check run every hour by an assistant,
and the push notifier, each see every new message once, across restarts.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

FILE_NAME = "new_mail_cursors.json"
_CONSUMER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
_lock = threading.Lock()


def check_consumer(name: str) -> str:
    if not _CONSUMER_RE.match(name or ""):
        raise ValueError("consumer must be 1-40 letters, digits, '.', '_' or '-'")
    return name


class CursorStore:
    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / FILE_NAME

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def get(self, consumer: str, folder: str) -> tuple[int, int] | None:
        with _lock:
            mark = self._read().get(consumer, {}).get(folder)
        if not isinstance(mark, list) or len(mark) != 2:
            return None
        try:
            return int(mark[0]), int(mark[1])
        except (TypeError, ValueError):
            return None

    def set(self, consumer: str, folder: str, uidvalidity: int, last_uid: int) -> None:
        with _lock:
            data = self._read()
            data.setdefault(consumer, {})[folder] = [uidvalidity, last_uid]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
