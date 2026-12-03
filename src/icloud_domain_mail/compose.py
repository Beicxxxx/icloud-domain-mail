"""Reply rules: subject, recipients, threading headers and quoting."""

from __future__ import annotations

import re
from email.message import Message
from email.utils import formataddr, getaddresses

from . import mime

MAX_REFERENCES = 20
_RE_PREFIX = re.compile(r"^\s*((re|aw|sv|antw|回复|答复|回覆)\s*[:：]\s*)+", re.IGNORECASE)


def reply_subject(subject: str) -> str:
    stripped = _RE_PREFIX.sub("", subject or "").strip()
    return f"Re: {stripped}" if stripped else "Re:"


def reply_references(original: Message) -> tuple[str | None, list[str]]:
    """Return (In-Reply-To, References) per RFC 5322 §3.6.4, bounded in length."""
    own_id = (mime.msgids(mime.header(original, "Message-ID")) or [None])[0]
    refs = mime.msgids(mime.header(original, "References"))
    if not refs:
        refs = mime.msgids(mime.header(original, "In-Reply-To"))[:1]
    if own_id:
        refs = [r for r in refs if r != own_id] + [own_id]
    if len(refs) > MAX_REFERENCES:
        refs = refs[:1] + refs[-(MAX_REFERENCES - 1) :]
    return own_id, refs


def _fmt(pairs: list[tuple[str, str]]) -> list[str]:
    return [formataddr((n, a)) if n else a for n, a in pairs]


def reply_recipients(original: Message, own: set[str], reply_all: bool) -> tuple[list[str], list[str]]:
    """Return (to, cc) for a reply, never including the user's own addresses."""

    def pairs(*names: str) -> list[tuple[str, str]]:
        values: list[str] = []
        for n in names:
            values.extend(str(v) for v in original.get_all(n, []))
        return [(n, a) for n, a in getaddresses(values) if a]

    from_pairs = pairs("Reply-To") or pairs("From")
    seen = {a.lower() for a in own}
    sent_by_me = any(a.lower() in seen for _, a in pairs("From"))

    to: list[tuple[str, str]] = []
    if sent_by_me:
        # Replying to my own message (e.g. a follow-up): keep the original recipients.
        to = pairs("To")
    else:
        to = from_pairs
    to = _dedupe(to, seen)
    cc: list[tuple[str, str]] = []
    if reply_all:
        extra = pairs("Cc") if sent_by_me else pairs("To", "Cc")
        cc = _dedupe(extra, seen)
    return _fmt(to), _fmt(cc)


def _dedupe(items: list[tuple[str, str]], seen: set[str]) -> list[tuple[str, str]]:
    out = []
    for name, addr in items:
        key = addr.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append((name, addr))
    return out


def quote_original(original: Message, body_text: str) -> str:
    who = mime.header(original, "From") or "someone"
    when = mime.header(original, "Date")
    intro = f"On {when}, {who} wrote:" if when else f"{who} wrote:"
    quoted = "\n".join(("> " + line) if line else ">" for line in body_text.strip().splitlines())
    return f"\n\n{intro}\n{quoted}\n"
