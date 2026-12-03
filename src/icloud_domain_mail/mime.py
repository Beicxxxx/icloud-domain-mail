"""Parse incoming messages and build outgoing ones."""

from __future__ import annotations

import html
import mimetypes
import re
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes, policy
from email.message import EmailMessage, Message
from email.utils import format_datetime, getaddresses, make_msgid, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from .config import Sender

MSGID_RE = re.compile(r"<[^<>\s]+>")


def parse(raw: bytes) -> EmailMessage:
    return message_from_bytes(raw, policy=policy.default)  # type: ignore[return-value]


def header(msg: Message, name: str) -> str:
    value = msg.get(name)
    if value is None:
        return ""
    try:
        return str(value).strip()
    except Exception:  # noqa: BLE001 - malformed headers must not break reads
        return str(msg.get_all(name, [""])[0]).strip()


def addresses(msg: Message, *names: str) -> list[dict[str, str]]:
    values: list[str] = []
    for n in names:
        values.extend(str(v) for v in msg.get_all(n, []))
    return [{"name": nm, "email": em} for nm, em in getaddresses(values) if em]


def msgids(text: str) -> list[str]:
    return MSGID_RE.findall(text or "")


def date_iso(msg: Message) -> str | None:
    raw = header(msg, "Date")
    if not raw:
        return None
    try:
        return parsedate_to_datetime(raw).isoformat()
    except (TypeError, ValueError):
        return raw


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in {"script", "style", "head"}:
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head"} and self._skip:
            self._skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(text: str) -> str:
    p = _TextExtractor()
    try:
        p.feed(text)
        p.close()
    except Exception:  # noqa: BLE001
        return html.unescape(re.sub(r"<[^>]+>", " ", text))
    out = "".join(p.parts)
    out = re.sub(r"[ \t\r\f\v]+", " ", out)
    return re.sub(r"\n\s*\n\s*\n+", "\n\n", out).strip()


@dataclass
class AttachmentInfo:
    part: str
    filename: str
    content_type: str
    size: int


@dataclass
class ParsedBody:
    text: str
    from_html: bool
    attachments: list[AttachmentInfo] = field(default_factory=list)


def _walk_numbered(msg: Message, prefix: str = "") -> list[tuple[str, Message]]:
    """Yield (IMAP-style part number, part) for every leaf part."""
    if not msg.is_multipart():
        return [(prefix or "1", msg)]
    out: list[tuple[str, Message]] = []
    for i, sub in enumerate(msg.get_payload(), start=1):  # type: ignore[union-attr]
        num = f"{prefix}.{i}" if prefix else str(i)
        if sub.get_content_maintype() == "message" and sub.get_content_subtype() == "rfc822":
            out.append((num, sub))
        elif sub.is_multipart():
            out.extend(_walk_numbered(sub, num))
        else:
            out.append((num, sub))
    return out


def _payload_text(part: Message) -> str:
    try:
        return part.get_content()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - unknown charsets, bad encodings
        raw = part.get_payload(decode=True) or b""
        return raw.decode("utf-8", "replace")


def extract_body(msg: Message) -> ParsedBody:
    plain: str | None = None
    html_text: str | None = None
    attachments: list[AttachmentInfo] = []
    for num, part in _walk_numbered(msg):
        disp = (part.get_content_disposition() or "").lower()
        ctype = part.get_content_type()
        filename = part.get_filename()
        if disp == "attachment" or (filename and disp != "inline") or ctype == "message/rfc822":
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                AttachmentInfo(part=num, filename=filename or f"part-{num}", content_type=ctype, size=len(payload))
            )
            continue
        if ctype == "text/plain" and plain is None:
            plain = _payload_text(part)
        elif ctype == "text/html" and html_text is None:
            html_text = _payload_text(part)
        elif part.get_content_maintype() not in {"text", "multipart"} and filename:
            payload = part.get_payload(decode=True) or b""
            attachments.append(AttachmentInfo(part=num, filename=filename, content_type=ctype, size=len(payload)))
    if plain is not None and plain.strip():
        return ParsedBody(text=plain.replace("\r\n", "\n"), from_html=False, attachments=attachments)
    if html_text is not None:
        return ParsedBody(text=html_to_text(html_text), from_html=True, attachments=attachments)
    return ParsedBody(text="", from_html=False, attachments=attachments)


def get_part(msg: Message, part_number: str) -> Message:
    for num, part in _walk_numbered(msg):
        if num == part_number:
            return part
    raise KeyError(f"no part {part_number!r} in this message")


def part_bytes(part: Message) -> bytes:
    if part.get_content_type() == "message/rfc822":
        inner = part.get_payload()
        if isinstance(inner, list) and inner:
            return inner[0].as_bytes(policy=policy.SMTP)
    return part.get_payload(decode=True) or b""


def _check_header(value: str, name: str) -> str:
    if any(c in value for c in "\r\n\0"):
        raise ValueError(f"{name} must not contain line breaks")
    return value


def build_message(
    *,
    sender: Sender,
    to: list[str],
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject: str,
    body: str,
    attachments: list[Path] | None = None,
    extra_parts: list[tuple[bytes, str, str]] | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
    include_bcc_header: bool = False,
) -> EmailMessage:
    """Build a message with CRLF line endings (required for IMAP APPEND)."""
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = sender.header_value()
    if to:
        msg["To"] = ", ".join(_check_header(a, "to") for a in to)
    if cc:
        msg["Cc"] = ", ".join(_check_header(a, "cc") for a in cc)
    if bcc and include_bcc_header:
        msg["Bcc"] = ", ".join(_check_header(a, "bcc") for a in bcc)
    msg["Subject"] = _check_header(subject, "subject")
    msg["Date"] = format_datetime(datetime.now().astimezone())
    msg["Message-ID"] = make_msgid(domain=sender.address.split("@", 1)[1])
    if in_reply_to:
        msg["In-Reply-To"] = _check_header(in_reply_to, "in_reply_to")
    if references:
        msg["References"] = " ".join(_check_header(r, "references") for r in references)
    msg.set_content(body.replace("\r\n", "\n"))
    for path in attachments or []:
        ctype, _ = mimetypes.guess_type(path.name)
        maintype, _, subtype = (ctype or "application/octet-stream").partition("/")
        msg.add_attachment(path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name)
    for data, ctype, filename in extra_parts or []:
        maintype, _, subtype = ctype.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=filename)
    return msg


def to_bytes(msg: EmailMessage) -> bytes:
    return msg.as_bytes(policy=policy.SMTP)
