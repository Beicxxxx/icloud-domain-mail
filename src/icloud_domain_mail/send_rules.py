"""Owner's sending rules, enforced before any send or scheduled send.

When ``[send_rules] enabled = true``, a message to anyone but your own addresses is refused unless:

1. it goes out inside the recipient's local working window: Mon 10:00-15:00, Tue-Thu 08:00-15:00,
   Fri 08:00-12:00 (start included, end excluded);
2. a scheduled send time is not on the hour or half hour (minute :00 or :30), so mail does not land
   in a batch with everything else;
3. the day is not a weekend or a public holiday in the recipient's country (``holidays`` package;
   country from the time zone, or ``holiday_region`` such as "CA-QC");
4. every attachment has a plain ASCII file name and is at most 5 MB.

Rules 1-3 need the recipient's time zone. A caller may pass ``rules_override`` (a reason, e.g. the owner's
own words asking to break the rule for this one message): rules 1-3 are then skipped and the reason is
logged and stored. Rule 4 is never skipped: rename or shrink the file instead.

The same file is used by the mail-outbox queue tool (tools/send_rules.py there); keep the two in step.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WINDOWS: dict[int, tuple[time, time]] = {
    0: (time(10, 0), time(15, 0)),
    1: (time(8, 0), time(15, 0)),
    2: (time(8, 0), time(15, 0)),
    3: (time(8, 0), time(15, 0)),
    4: (time(8, 0), time(12, 0)),
}
AVOID_MINUTES = (0, 30)
SUGGEST_MINUTES_AFTER_START = 7
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WINDOW_TEXT = "Mon 10:00-15:00, Tue-Thu 08:00-15:00, Fri 08:00-12:00"

# Time zones that tell the state or province, where public holidays differ by region.
SUBDIVISIONS = {
    "Australia/Melbourne": "VIC",
    "Australia/Sydney": "NSW",
    "Australia/Brisbane": "QLD",
    "Australia/Adelaide": "SA",
    "Australia/Perth": "WA",
    "Australia/Hobart": "TAS",
    "Australia/Darwin": "NT",
    "America/Vancouver": "BC",
    "America/Edmonton": "AB",
    "America/Winnipeg": "MB",
    "America/Regina": "SK",
    "America/Toronto": "ON",
    "America/Halifax": "NS",
    "America/St_Johns": "NL",
}


class RuleViolation(ValueError):
    """The message breaks the owner's sending rules; nothing was sent or scheduled."""


_ZONE_COUNTRY: dict[str, str] | None = None


def _zone_tab() -> str | None:
    try:
        from importlib.resources import files

        return files("tzdata").joinpath("zoneinfo", "zone.tab").read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 - tzdata package missing; try the system copy
        pass
    system = Path("/usr/share/zoneinfo/zone.tab")
    return system.read_text(encoding="utf-8") if system.exists() else None


def country_for_timezone(tz: str) -> str | None:
    """ISO country code for an IANA zone name (from zone.tab), or None."""
    global _ZONE_COUNTRY
    if _ZONE_COUNTRY is None:
        table: dict[str, str] = {}
        for line in (_zone_tab() or "").splitlines():
            if line and not line.startswith("#"):
                parts = line.split("\t")
                if len(parts) >= 3:
                    table[parts[2]] = parts[0]
        _ZONE_COUNTRY = table
    return _ZONE_COUNTRY.get(tz)


def region_for(tz: str, holiday_region: str | None = None) -> str:
    """Holiday region "CC" or "CC-SUB": the explicit one, else derived from the time zone."""
    if holiday_region:
        region = holiday_region.strip().upper()
        if not region or not all(c.isalnum() or c == "-" for c in region):
            raise RuleViolation(f"bad holiday_region {holiday_region!r}; use e.g. 'CN', 'GB' or 'CA-QC'")
        return region
    country = country_for_timezone(tz)
    if not country:
        raise RuleViolation(
            f"cannot tell the recipient's country from time zone {tz!r}; pass holiday_region (e.g. 'CN')"
        )
    sub = SUBDIVISIONS.get(tz)
    return f"{country}-{sub}" if sub else country


def holiday_name(day: date, region: str) -> str | None:
    """Name of the public holiday on ``day`` in ``region``, or None."""
    try:
        import holidays
    except ImportError as e:  # pragma: no cover - dependency of the package
        raise RuleViolation("the holiday check needs the 'holidays' package: pip install holidays") from e
    country, _, sub = region.partition("-")
    try:
        cal = holidays.country_holidays(country, subdiv=sub or None, years=day.year)
    except (NotImplementedError, KeyError) as e:
        raise RuleViolation(f"no public-holiday calendar for {region!r}; pass a supported holiday_region") from e
    name = cal.get(day)
    return str(name) if name else None


def zone(tz: str | None) -> ZoneInfo:
    if not tz:
        raise RuleViolation(
            "the send rules need the recipient's time zone: pass timezone (e.g. 'Europe/London'), "
            f"so the send time can be checked against {WINDOW_TEXT} in their local time"
        )
    try:
        return ZoneInfo(tz.strip())
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise RuleViolation(f"unknown timezone {tz!r}; use an IANA name such as Asia/Shanghai") from e


def _now() -> datetime:
    return datetime.now(ZoneInfo("UTC"))


def _fmt(local: datetime) -> str:
    return f"{DAY_NAMES[local.weekday()]} {local:%Y-%m-%d %H:%M}"


def problems(local: datetime, region: str, scheduled: bool) -> list[str]:
    """Every rule a send at ``local`` (recipient's local time) would break."""
    out: list[str] = []
    window = WINDOWS.get(local.weekday())
    if window is None:
        out.append(f"{DAY_NAMES[local.weekday()]} is a weekend day")
    else:
        start, end = window
        if not (start <= local.time().replace(tzinfo=None) < end):
            out.append(f"{local:%H:%M} is outside the {DAY_NAMES[local.weekday()]} window {start:%H:%M}-{end:%H:%M}")
    holiday = holiday_name(local.date(), region)
    if holiday:
        out.append(f"{local:%Y-%m-%d} is a public holiday in {region} ({holiday})")
    if scheduled and local.minute in AVOID_MINUTES:
        out.append(f"minute :{local.minute:02d} is on the hour or half hour (pick e.g. :07 or :41)")
    return out


def next_allowed(after: datetime, region: str) -> datetime | None:
    """First allowed send time (window start + 7 minutes, or a few minutes from now) after ``after``."""
    probe = after
    for _ in range(40):
        window = WINDOWS.get(probe.weekday())
        if window and not holiday_name(probe.date(), region):
            start, end = window
            candidate = probe.replace(
                hour=start.hour, minute=start.minute + SUGGEST_MINUTES_AFTER_START, second=0, microsecond=0
            )
            if candidate <= after:
                candidate = (after + timedelta(minutes=10)).replace(second=0, microsecond=0)
                if candidate.minute in AVOID_MINUTES:
                    candidate += timedelta(minutes=3)
            if candidate.time() < end and candidate > after:
                return candidate
        probe = (probe + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return None


def check_time(
    when_utc: datetime | None,
    tz: str | None,
    holiday_region: str | None = None,
    *,
    now: datetime | None = None,
) -> str:
    """Raise RuleViolation unless the send time obeys rules 1-3; return a short 'passed' note.

    ``when_utc`` None means "now" (an immediate send): the minute rule does not apply."""
    z = zone(tz)
    region = region_for(str(z.key), holiday_region)
    scheduled = when_utc is not None
    moment = when_utc if scheduled else (now or _now())
    local = moment.astimezone(z)
    found = problems(local, region, scheduled)
    if found:
        hint = next_allowed(local, region)
        msg = (
            f"refused by the send rules: {_fmt(local)} {z.key} ({region}): " + "; ".join(found) + "."
            f" Allowed: {WINDOW_TEXT}, recipient local time, no weekends or public holidays"
            + (", not at :00 or :30" if scheduled else "")
            + "."
        )
        if hint:
            msg += f" Next allowed: {_fmt(hint)} {z.key} (send_at='{hint:%Y-%m-%dT%H:%M}', timezone='{z.key}')."
        if not scheduled:
            msg += " To send later, pass send_at."
        raise RuleViolation(msg)
    return f"passed: {_fmt(local)} {z.key} ({region})"


def check_attachments(items: list[tuple[str, int]]) -> None:
    """Rule 4: ASCII file names, at most 5 MB each. Never overridden."""
    bad: list[str] = []
    for name, size in items:
        if not name or not name.isascii() or not name.isprintable():
            bad.append(f"{name!r}: the file name must be plain ASCII (Apple Mail shows others as mime-attachment)")
        if size > MAX_ATTACHMENT_BYTES:
            bad.append(f"{name!r}: {size / 1024 / 1024:.1f} MB is over the 5 MB limit per file")
    if bad:
        raise RuleViolation("refused by the send rules: " + "; ".join(bad))
