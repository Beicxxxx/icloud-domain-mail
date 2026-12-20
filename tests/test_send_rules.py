"""Send rules: unit checks of the rule logic, then enforcement in the send and schedule paths."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from icloud_domain_mail import send_rules
from icloud_domain_mail.config import SendPolicy
from icloud_domain_mail.send_rules import RuleViolation, check_attachments, check_time
from icloud_domain_mail.service import MailService

SH = ZoneInfo("Asia/Shanghai")
LDN = ZoneInfo("Europe/London")


def at(tz: ZoneInfo, text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=tz).astimezone(UTC)


# -- unit ------------------------------------------------------------------------
def test_country_and_region_from_timezone():
    assert send_rules.country_for_timezone("Asia/Shanghai") == "CN"
    assert send_rules.region_for("Australia/Melbourne") == "AU-VIC"
    assert send_rules.region_for("America/Toronto") == "CA-ON"
    assert send_rules.region_for("Etc/UTC", "ca-qc") == "CA-QC"
    with pytest.raises(RuleViolation, match="cannot tell the recipient's country"):
        send_rules.region_for("Etc/UTC")


def test_scheduled_time_inside_window_passes():
    note = check_time(at(SH, "2026-12-22T10:07"), "Asia/Shanghai")
    assert note == "passed: Tue 2026-12-22 10:07 Asia/Shanghai (CN)"
    assert check_time(at(LDN, "2026-12-21T14:59"), "Europe/London").startswith("passed: Mon")
    assert check_time(at(LDN, "2026-12-18T11:41"), "Europe/London").startswith("passed: Fri")


@pytest.mark.parametrize(
    ("tz", "local", "match"),
    [
        (SH, "2026-12-21T10:00", "minute :00"),
        (SH, "2026-12-22T09:30", "minute :30"),
        (SH, "2026-12-21T09:41", "outside the Mon window 10:00-15:00"),
        (SH, "2026-12-22T15:00", "outside the Tue window"),
        (SH, "2026-12-22T07:59", "outside the Tue window"),
        (LDN, "2026-12-18T12:07", "outside the Fri window 08:00-12:00"),
        (LDN, "2026-12-19T10:07", "Sat is a weekend day"),
        (LDN, "2026-12-25T09:07", "public holiday in GB \\(Christmas Day\\)"),
        (SH, "2027-02-08T10:07", "public holiday in CN"),
    ],
)
def test_scheduled_time_refusals(tz, local, match):
    with pytest.raises(RuleViolation, match=match) as e:
        check_time(at(tz, local), str(tz.key))
    assert "Next allowed:" in str(e.value)


def test_regional_holiday_from_timezone():
    melb = ZoneInfo("Australia/Melbourne")
    with pytest.raises(RuleViolation, match="AU-VIC \\(Melbourne Cup Day\\)"):
        check_time(at(melb, "2026-11-03T10:07"), "Australia/Melbourne")
    # the same day is a working day in Sydney
    assert check_time(at(ZoneInfo("Australia/Sydney"), "2026-11-03T10:07"), "Australia/Sydney").startswith("passed")


def test_next_allowed_hint_is_itself_allowed():
    with pytest.raises(RuleViolation) as e:
        check_time(at(LDN, "2026-12-24T16:12"), "Europe/London")
    hint = str(e.value).split("send_at='")[1].split("'")[0]
    assert hint == "2026-12-29T08:07"  # 25 Fri holiday, weekend, 28 Mon Boxing Day substitute
    assert check_time(at(LDN, hint), "Europe/London").startswith("passed")


def test_immediate_send_uses_now_and_ignores_minute():
    now = at(SH, "2026-12-22T11:00")
    assert check_time(None, "Asia/Shanghai", now=now).startswith("passed")
    with pytest.raises(RuleViolation, match="To send later, pass send_at"):
        check_time(None, "Asia/Shanghai", now=at(SH, "2026-12-22T22:13"))


def test_timezone_required():
    with pytest.raises(RuleViolation, match="need the recipient's time zone"):
        check_time(None, None)
    with pytest.raises(RuleViolation, match="unknown timezone"):
        check_time(None, "Mars/Base")


def test_attachment_rules():
    check_attachments([("Beichen_Li_CV.pdf", 400_000)])
    with pytest.raises(RuleViolation, match="plain ASCII"):
        check_attachments([("李北辰-简历.pdf", 1000)])
    with pytest.raises(RuleViolation, match="over the 5 MB limit"):
        check_attachments([("big.pdf", 5 * 1024 * 1024 + 1)])


# -- end to end: rules in the send and schedule paths ------------------------------
def _svc(mailserver, name: str) -> MailService:
    return MailService(
        mailserver.settings(
            send=SendPolicy(enabled=True), send_rules=True, state_dir=mailserver.root / f"state-rules-{name}"
        )
    )


def _upload(name: str, size: int = 10) -> dict[str, str]:
    return {"filename": name, "content_base64": base64.b64encode(b"x" * size).decode(), "content_type": "text/plain"}


def _future_slot(tz: ZoneInfo) -> datetime:
    """An allowed local time at least two days ahead."""
    after = (datetime.now(UTC) + timedelta(days=2)).astimezone(tz)
    return send_rules.next_allowed(after, send_rules.region_for(str(tz.key)))


def test_capabilities_show_rules(mailserver):
    assert _svc(mailserver, "caps").capabilities()["send_rules"].startswith("on:")


def test_immediate_send_needs_timezone_and_window(mailserver, monkeypatch):
    svc = _svc(mailserver, "now")
    before = len(mailserver.received)
    with pytest.raises(RuleViolation, match="need the recipient's time zone"):
        svc.send_message(to=["prof@uni.edu"], subject="s", body="b")
    monkeypatch.setattr(send_rules, "_now", lambda: at(SH, "2026-12-22T23:10"))
    with pytest.raises(RuleViolation, match="outside the Tue window"):
        svc.send_message(to=["prof@uni.edu"], subject="s", body="b", timezone="Asia/Shanghai")
    assert len(mailserver.received) == before
    monkeypatch.setattr(send_rules, "_now", lambda: at(SH, "2026-12-22T10:00"))
    out = svc.send_message(to=["prof@uni.edu"], subject="in window", body="b", timezone="Asia/Shanghai")
    assert out["status"] == "sent" and out["send_rules"].startswith("passed: Tue 2026-12-22 10:00")


def test_own_addresses_are_exempt(mailserver):
    svc = _svc(mailserver, "own")
    out = svc.send_message(to=["me@beichen.li"], subject="note to self", body="b")
    assert out["status"] == "sent" and out["send_rules"].startswith("not applied")


def test_override_skips_time_rules_but_not_attachment_rules(mailserver, monkeypatch, caplog):
    svc = _svc(mailserver, "override")
    monkeypatch.setattr(send_rules, "_now", lambda: at(SH, "2026-12-26T03:00"))  # Saturday night
    with caplog.at_level("WARNING", logger="icloud-domain-mail.audit"):
        out = svc.send_message(
            to=["prof@uni.edu"], subject="urgent", body="b", rules_override="Beichen: send now, deadline tonight"
        )
    assert out["send_rules"] == "time rules overridden: Beichen: send now, deadline tonight"
    assert "send rules overridden" in caplog.text
    with pytest.raises(RuleViolation, match="plain ASCII"):
        svc.send_message(
            to=["prof@uni.edu"], subject="s", body="b", rules_override="anything", uploads=[_upload("简历.txt")]
        )


def test_scheduled_send_rules(mailserver):
    svc = _svc(mailserver, "sched")
    slot = _future_slot(LDN)
    on_hour = slot.replace(minute=0)  # window start, inside the window, but on the hour
    with pytest.raises(RuleViolation, match="on the hour"):
        svc.schedule_message(
            send_at=f"{on_hour:%Y-%m-%dT%H:%M}", timezone="Europe/London", to=["p@uni.edu"], subject="s", body="b"
        )
    with pytest.raises(RuleViolation, match="need the recipient's time zone"):
        svc.schedule_message(send_at=slot.isoformat(), to=["p@uni.edu"], subject="s", body="b")
    with pytest.raises(RuleViolation, match="over the 5 MB limit"):
        svc.schedule_message(
            send_at=f"{slot:%Y-%m-%dT%H:%M}",
            timezone="Europe/London",
            to=["p@uni.edu"],
            subject="s",
            body="b",
            uploads=[_upload("big.txt", 5 * 1024 * 1024 + 10)],
        )
    out = svc.schedule_message(
        send_at=f"{slot:%Y-%m-%dT%H:%M}", timezone="Europe/London", to=["p@uni.edu"], subject="ok", body="b"
    )
    assert out["schedule_status"] == "scheduled" and out["send_rules"].startswith("passed")
    assert svc.list_scheduled()["count"] == 1


def test_draft_paths_check_rules(mailserver, monkeypatch):
    svc = _svc(mailserver, "draft")
    d = svc.create_draft(to=["a@uni.edu"], subject="draft rules", body="b", uploads=[_upload("Lebenslauf_ä.txt")])
    with pytest.raises(RuleViolation, match="plain ASCII"):
        svc.send_draft(d["draft_id"], timezone="Europe/London", rules_override="x")
    d2 = svc.create_draft(to=["a@uni.edu"], subject="draft rules 2", body="b")
    with pytest.raises(RuleViolation, match="need the recipient's time zone"):
        svc.schedule_draft(d2["draft_id"], f"{_future_slot(LDN):%Y-%m-%dT%H:%M}+00:00")
    assert svc.search("drafts", subject="draft rules 2")["returned"] == 1  # refused: draft left in place


def test_rules_off_by_default(mailserver):
    svc = MailService(mailserver.settings(send=SendPolicy(enabled=True), state_dir=mailserver.root / "state-rules-off"))
    out = svc.send_message(to=["prof@uni.edu"], subject="no rules", body="b")
    assert out["status"] == "sent" and "send_rules" not in out
