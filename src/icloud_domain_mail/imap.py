"""A small, careful wrapper around ``imaplib`` for iCloud.

* Reads use ``BODY.PEEK`` so nothing is marked as read by accident.
* Messages are identified by (folder, UIDVALIDITY, UID); a stale identity
  fails instead of silently pointing at a different message.
* Folder names are quoted and encoded as modified UTF-7.
"""

from __future__ import annotations

import encodings.idna  # noqa: F401  (imaplib needs it in frozen/minimal envs)
import imaplib
import re
import ssl
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from . import utf7

# iCloud's folder names when SPECIAL-USE flags are missing.
ROLE_FALLBACKS = {
    "sent": ("Sent Messages", "Sent"),
    "drafts": ("Drafts",),
    "trash": ("Deleted Messages", "Trash"),
    "junk": ("Junk", "Spam"),
    "archive": ("Archive",),
}
SPECIAL_USE = {
    "\\sent": "sent",
    "\\drafts": "drafts",
    "\\trash": "trash",
    "\\junk": "junk",
    "\\archive": "archive",
    "\\all": "all",
    "\\flagged": "flagged",
}

HEADER_FIELDS = "FROM TO CC REPLY-TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES"


class MailError(RuntimeError):
    """A mail-server operation failed in a way worth telling the model."""


@dataclass(frozen=True)
class Folder:
    name: str
    flags: tuple[str, ...]
    delimiter: str | None
    role: str | None


@dataclass
class Fetched:
    uid: int
    flags: tuple[str, ...]
    size: int | None
    data: bytes
    incomplete: bool = False


def looks_headers_only(rec: Fetched) -> bool:
    """True when a full-message fetch came back as little more than the header block."""
    if not rec.size or not rec.data:
        return False
    head, sep, body = rec.data.partition(b"\r\n\r\n")
    if not sep:
        head, sep, body = rec.data.partition(b"\n\n")
    return not body.strip() and rec.size > len(rec.data) + 64


def quote(text: str) -> str:
    if any(c in text for c in "\r\n\0"):
        raise MailError("line breaks are not allowed in IMAP arguments")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def quote_folder(name: str) -> str:
    return quote(utf7.encode(name))


_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')


def _unquote(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace").strip()
    if text.startswith('"') and text.endswith('"'):
        text = re.sub(r"\\(.)", r"\1", text[1:-1])
    return text


def parse_list(lines: Iterable[bytes | tuple]) -> list[Folder]:
    folders: list[Folder] = []
    for item in lines:
        if item is None:
            continue
        if isinstance(item, tuple):  # name sent as a literal
            head, literal = item
            line = head.rsplit(b"{", 1)[0] + b'"' + literal.replace(b'"', b'\\"') + b'"'
        else:
            line = item
        m = _LIST_RE.match(line.strip())
        if not m:
            continue
        flags = tuple(f for f in m.group("flags").decode().split() if f)
        delim_raw = m.group("delim")
        delim = None if delim_raw == b"NIL" else _unquote(delim_raw)
        name = utf7.decode(_unquote(m.group("name")))
        role = next((SPECIAL_USE[f.lower()] for f in flags if f.lower() in SPECIAL_USE), None)
        if role is None and name.upper() == "INBOX":
            role = "inbox"
        folders.append(Folder(name=name, flags=flags, delimiter=delim, role=role))
    return folders


_UID_RE = re.compile(rb"\bUID (\d+)")
_FLAGS_RE = re.compile(rb"\bFLAGS \(([^)]*)\)")
_SIZE_RE = re.compile(rb"\bRFC822\.SIZE (\d+)")


def parse_fetch(data: Sequence[bytes | tuple | None]) -> dict[int, Fetched]:
    """Parse a UID FETCH response whose items may put FLAGS before or after the literal."""
    records: dict[int, Fetched] = {}
    current_meta = b""
    current_body: bytes | None = None

    def finish() -> None:
        if not current_meta:
            return
        uid_m = _UID_RE.search(current_meta)
        if not uid_m:
            return
        uid = int(uid_m.group(1))
        rec = records.get(uid) or Fetched(uid=uid, flags=(), size=None, data=b"")
        flags_m = _FLAGS_RE.search(current_meta)
        if flags_m:
            rec.flags = tuple(flags_m.group(1).decode().split())
        size_m = _SIZE_RE.search(current_meta)
        if size_m:
            rec.size = int(size_m.group(1))
        if current_body is not None:
            rec.data = current_body
        records[uid] = rec

    for item in data:
        if item is None:
            continue
        if isinstance(item, tuple):
            finish()
            current_meta, current_body = item[0], item[1]
        elif re.match(rb"^\d+ \(", item):
            finish()
            current_meta, current_body = item, None
        else:  # trailing part of the previous record, e.g. b' FLAGS (\\Seen))'
            current_meta += b" " + item
    finish()
    return records


class ImapSession:
    """One logged-in IMAP connection. Use as a context manager."""

    def __init__(
        self, host: str, port: int, login: str, password: str, timeout: float = 30.0, cafile: str | None = None
    ):
        self.cafile = cafile
        self.host, self.port, self.timeout = host, port, timeout
        self._login, self._password = login, password
        self.conn: imaplib.IMAP4_SSL | None = None
        self._folders: list[Folder] | None = None
        self._selected: tuple[str, bool] | None = None
        self.uidvalidity: int | None = None
        self.uidnext: int | None = None

    # -- connection -----------------------------------------------------
    def __enter__(self) -> ImapSession:
        ctx = ssl.create_default_context(cafile=self.cafile)
        try:
            self.conn = imaplib.IMAP4_SSL(self.host, self.port, ssl_context=ctx, timeout=self.timeout)
            self.conn.login(self._login, self._password)
        except imaplib.IMAP4.error as e:
            raise MailError(
                "iCloud rejected the login. Check that `login` is your @icloud.com address "
                "and that the app-specific password is current."
            ) from e
        return self

    def __exit__(self, *exc: object) -> None:
        if self.conn is not None:
            try:
                self.conn.logout()
            except Exception:  # noqa: BLE001
                pass
            self.conn = None

    def _ok(self, typ: str, data: object, what: str) -> None:
        if typ != "OK":
            raise MailError(f"{what} failed: {data!r}")

    @property
    def capabilities(self) -> set[str]:
        assert self.conn is not None
        return {c.upper() for c in self.conn.capabilities}

    # -- folders --------------------------------------------------------
    def list_folders(self) -> list[Folder]:
        assert self.conn is not None
        if self._folders is None:
            typ, data = self.conn.list()
            self._ok(typ, data, "LIST")
            self._folders = parse_list(data)
        return self._folders

    def folder_for_role(self, role: str) -> str:
        folders = self.list_folders()
        for f in folders:
            if f.role == role:
                return f.name
        names = {f.name.lower(): f.name for f in folders}
        for candidate in ROLE_FALLBACKS.get(role, ()):
            if candidate.lower() in names:
                return names[candidate.lower()]
        raise MailError(f"could not find the {role} folder")

    def select(self, folder: str, readonly: bool = True) -> int:
        assert self.conn is not None
        if self._selected == (folder, readonly) and self.uidvalidity is not None:
            return self.uidvalidity
        typ, data = self.conn.select(quote_folder(folder), readonly=readonly)  # readonly → EXAMINE
        self._ok(typ, data, f"SELECT {folder}")
        _, vals = self.conn.response("UIDVALIDITY")
        try:
            self.uidvalidity = int(vals[0]) if vals and vals[0] is not None else 0
        except (TypeError, ValueError):
            self.uidvalidity = 0
        _, vals = self.conn.response("UIDNEXT")
        try:
            self.uidnext = int(vals[0]) if vals and vals[0] is not None else None
        except (TypeError, ValueError):
            self.uidnext = None
        self._selected = (folder, readonly)
        return self.uidvalidity

    def check_identity(self, folder: str, uidvalidity: int, readonly: bool = True) -> None:
        current = self.select(folder, readonly=readonly)
        if uidvalidity and current and uidvalidity != current:
            raise MailError(f"folder {folder!r} changed since this message id was issued; search again")

    # -- search / fetch -------------------------------------------------
    def uid_search(self, criteria: Sequence[str], literal: str | None = None) -> list[int]:
        """Run UID SEARCH. ``literal`` (UTF-8) is appended as the final argument."""
        assert self.conn is not None
        args = list(criteria) or ["ALL"]
        if literal is not None:
            self.conn.literal = literal.encode("utf-8")
            typ, data = self.conn.uid("SEARCH", "CHARSET", "UTF-8", *args)
        else:
            typ, data = self.conn.uid("SEARCH", *args)
        self._ok(typ, data, "SEARCH")
        out: list[int] = []
        for chunk in data:
            if chunk:
                out.extend(int(x) for x in chunk.split())
        return sorted(set(out))

    def uids_after(self, last_uid: int) -> list[int]:
        """UIDs above ``last_uid`` in the selected folder.

        RFC 3501 says ``N:*`` always includes the highest UID, even below N; iCloud instead
        returns nothing. Filtering on ``> last_uid`` gives the same answer on both.
        """
        return [u for u in self.uid_search(["UID", f"{last_uid + 1}:*"]) if u > last_uid]

    def highest_uid(self) -> int:
        """The highest UID in the selected folder (0 when empty)."""
        if self.uidnext:
            return self.uidnext - 1
        uids = self.uid_search(["ALL"])
        return max(uids) if uids else 0

    def noop(self) -> None:
        assert self.conn is not None
        typ, data = self.conn.noop()
        self._ok(typ, data, "NOOP")

    def wait_for_change(self, seconds: float) -> bool:
        """Block up to ``seconds`` for the selected folder to change. Returns True on a change.

        Uses IMAP IDLE when this Python's imaplib supports it (3.14+) and the server offers it
        (iCloud does); otherwise sleeps and sends NOOP, which also reports new mail.
        """
        assert self.conn is not None
        if hasattr(self.conn, "idle") and "IDLE" in self.capabilities:
            with self.conn.idle(duration=seconds) as idler:
                for typ, _data in idler:
                    if typ in ("EXISTS", "RECENT", "EXPUNGE", "FETCH"):
                        return True
            return False
        time.sleep(seconds)
        self.conn.untagged_responses.pop("EXISTS", None)
        typ, data = self.conn.noop()
        self._ok(typ, data, "NOOP")
        return bool(self.conn.untagged_responses.pop("EXISTS", None))

    def fetch_headers(self, uids: Sequence[int]) -> dict[int, Fetched]:
        if not uids:
            return {}
        assert self.conn is not None
        spec = f"(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])"
        typ, data = self.conn.uid("FETCH", ",".join(str(u) for u in uids), spec)
        self._ok(typ, data, "FETCH")
        return parse_fetch(data)

    def fetch_message(self, uid: int) -> Fetched:
        assert self.conn is not None
        typ, data = self.conn.uid("FETCH", str(uid), "(UID FLAGS RFC822.SIZE BODY.PEEK[])")
        self._ok(typ, data, "FETCH")
        rec = parse_fetch(data).get(uid)
        if rec is None or not rec.data:
            raise MailError(f"message uid {uid} not found (it may have been moved or deleted)")
        if looks_headers_only(rec):
            # iCloud sometimes answers BODY[] for older messages with the header only.
            # Asking for the header and the text as two sections often still works.
            typ, data = self.conn.uid("FETCH", str(uid), "(UID BODY.PEEK[HEADER] BODY.PEEK[TEXT])")
            if typ == "OK":
                parts = [item[1] for item in data if isinstance(item, tuple) and len(item) > 1]
                if len(parts) == 2 and parts[1]:
                    rec.data = parts[0] + parts[1]
            rec.incomplete = looks_headers_only(rec)
        return rec

    # -- writes ---------------------------------------------------------
    def append(self, folder: str, flags: str, raw: bytes) -> int | None:
        """APPEND and return the new UID when the server reports it (UIDPLUS)."""
        assert self.conn is not None
        typ, data = self.conn.append(quote_folder(folder), flags, imaplib.Time2Internaldate(time.time()), raw)
        self._ok(typ, data, f"APPEND to {folder}")
        self._selected = None
        text = b" ".join(d for d in data if isinstance(d, bytes))
        m = re.search(rb"APPENDUID \d+ (\d+)", text)
        return int(m.group(1)) if m else None

    def store_flags(self, uid: int, flags: Sequence[str], add: bool) -> None:
        assert self.conn is not None
        typ, data = self.conn.uid(
            "STORE", str(uid), "+FLAGS.SILENT" if add else "-FLAGS.SILENT", "(" + " ".join(flags) + ")"
        )
        self._ok(typ, data, "STORE")

    def move(self, uid: int, dest: str) -> None:
        assert self.conn is not None
        if "MOVE" in self.capabilities:
            typ, data = self.conn.uid("MOVE", str(uid), quote_folder(dest))
            self._ok(typ, data, "MOVE")
            return
        typ, data = self.conn.uid("COPY", str(uid), quote_folder(dest))
        self._ok(typ, data, "COPY")
        self.store_flags(uid, ["\\Deleted"], add=True)
        if "UIDPLUS" in self.capabilities:
            self.conn.uid("EXPUNGE", str(uid))
        else:
            self.conn.expunge()

    def create_folder(self, name: str) -> None:
        assert self.conn is not None
        typ, data = self.conn.create(quote_folder(name))
        self._ok(typ, data, f"CREATE {name}")
        self._folders = None

    def delete_uid(self, uid: int) -> None:
        """Permanently remove one message from the selected folder (used for replaced drafts)."""
        assert self.conn is not None
        self.store_flags(uid, ["\\Deleted"], add=True)
        if "UIDPLUS" in self.capabilities:
            self.conn.uid("EXPUNGE", str(uid))
        else:
            self.conn.expunge()
