"""SMTP submission to iCloud (STARTTLS on 587)."""

from __future__ import annotations

import smtplib
import ssl

from .config import Settings


def _connect(settings: Settings) -> smtplib.SMTP:
    ctx = ssl.create_default_context(cafile=str(settings.ca_file) if settings.ca_file else None)
    if settings.smtp_port == 465:
        return smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=ctx, timeout=60)
    server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=60)
    server.ehlo()
    server.starttls(context=ctx)
    server.ehlo()
    return server


def check_login(settings: Settings, password: str) -> None:
    """Connect and authenticate, then quit. Sends nothing."""
    with _connect(settings) as server:
        server.login(settings.login, password)


def send_raw(
    settings: Settings, password: str, envelope_from: str, recipients: list[str], raw: bytes
) -> dict[str, str]:
    """Submit ``raw`` and return the recipients the server refused (address → reason)."""
    with _connect(settings) as server:
        server.login(settings.login, password)
        refused = server.sendmail(envelope_from, recipients, raw)
    return {
        addr: f"{code} {msg.decode(errors='replace') if isinstance(msg, bytes) else msg}"
        for addr, (code, msg) in refused.items()
    }
