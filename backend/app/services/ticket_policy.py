"""Pure ticket rule validation and Asia/Shanghai release-window calculation."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo

from ..models.ticket import ReleaseRuleKind, TicketReleaseRule, TicketRuleCandidate

SHANGHAI = ZoneInfo("Asia/Shanghai")
_DATE_TIME = re.compile(r"(?P<date>20\d{2}(?:[-/.]\d{1,2}[-/.]\d{1,2}|年\d{1,2}月\d{1,2}日))\s*(?P<time>(?:[01]?\d|2[0-3]):[0-5]\d)")
_ROLLING = re.compile(r"(?:提前|游览日前)\s*(?P<days>\d{1,3})\s*天(?:开放|放票|开售|可预约)?[^\n。；;]{0,30}?(?P<time>(?:[01]?\d|2[0-3]):[0-5]\d)")
_DAILY = re.compile(r"(?:每日|每天|每天固定)\s*(?P<time>(?:[01]?\d|2[0-3]):[0-5]\d)")


class TicketRulePolicyError(ValueError):
    pass


def ticket_expiry_state(valid_until, evidence=(), *, now: datetime | None = None) -> str:
    """Return explicit ticket validity without treating missing legacy TTLs as expired."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        return "unknown"
    current = current.astimezone(timezone.utc)

    state = _expiry_state(valid_until, current)
    if state == "expired":
        return state

    authoritative = [
        item for item in evidence
        if item.get("authority") in {"official", "user_confirmed"}
    ]
    if not authoritative:
        return state
    states = [
        "expired" if item.get("is_stale") else _expiry_state(item.get("valid_until"), current)
        for item in authoritative
    ]
    if states and all(item == "expired" for item in states):
        return "expired"
    if state == "valid" or any(item == "valid" for item in states):
        return "valid"
    return "unknown"


def _expiry_state(value, now: datetime) -> str:
    if value is None or value == "":
        return "unknown"
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return "unknown"
        return "expired" if parsed.astimezone(timezone.utc) <= now else "valid"
    except (TypeError, ValueError, OverflowError):
        return "unknown"


@dataclass(frozen=True)
class TicketWindow:
    official_open_at: datetime | None
    official_deadline: datetime | None
    suggested_check_at: datetime | None
    status: str
    reason: str | None = None


def _aware_shanghai(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise TicketRulePolicyError("naive_datetime")
    return value.astimezone(SHANGHAI)


def _parse_date(value: str) -> date:
    if "年" in value:
        return date.fromisoformat(value.replace("年", "-").replace("月", "-").replace("日", ""))
    return date.fromisoformat(value.replace("/", "-").replace(".", "-"))


def _at(day: date, hhmm: str) -> datetime:
    hour, minute = (int(x) for x in hhmm.split(":"))
    return datetime.combine(day, time(hour, minute), tzinfo=SHANGHAI)


def calculate_ticket_window(*, visit_date: date, release_rule: TicketReleaseRule,
                            official_deadline: datetime | None = None,
                            suggested_lead_days: int = 7) -> TicketWindow:
    if not 1 <= suggested_lead_days <= 30:
        raise TicketRulePolicyError("lead_days_out_of_range")
    deadline = _aware_shanghai(official_deadline) if official_deadline is not None else None
    suggested = _at(visit_date - timedelta(days=suggested_lead_days), "00:00")
    opening: datetime | None = None
    if release_rule.kind is ReleaseRuleKind.FIXED_DATETIME:
        opening = _aware_shanghai(release_rule.fixed_datetime) if release_rule.fixed_datetime else None
    elif release_rule.kind is ReleaseRuleKind.ROLLING_ADVANCE_DAYS:
        opening = _at(visit_date - timedelta(days=release_rule.advance_days or 0), release_rule.daily_time or "00:00")
    elif release_rule.kind in (ReleaseRuleKind.DAILY_TIME_UNKNOWN_DATE, ReleaseRuleKind.NONE, ReleaseRuleKind.UNKNOWN):
        opening = None
    if opening and deadline and opening > deadline:
        return TicketWindow(opening, deadline, suggested, "conflict", "official_open_after_deadline")
    return TicketWindow(opening, deadline, suggested, "confirmed" if opening or deadline else "unknown")


def validate_candidate_evidence(candidate: TicketRuleCandidate, source_text: str) -> tuple[bool, str | None]:
    if not source_text or candidate.target_label.casefold() not in source_text.casefold():
        return False, "identity_evidence_missing"
    fields = {"target_label": candidate.target_label,
              "requirement": candidate.requirement.value if candidate.requirement.value != "unknown" else "",
              "real_name_status": candidate.real_name_status.value if candidate.real_name_status.value != "unknown" else "",
              "release_rule": candidate.evidence_spans.get("release_rule", "") if candidate.release_rule.kind.value not in {"unknown", "none"} else ""}
    for field, value in fields.items():
        if value and field not in candidate.evidence_spans:
            return False, f"evidence_missing_{field}"
        span = candidate.evidence_spans.get(field, "").strip()
        if value and not span:
            return False, f"evidence_empty_{field}"
        if value and span.casefold() not in source_text.casefold():
            return False, f"evidence_not_found_{field}"
    for field, active in (("official_deadline", candidate.official_deadline is not None), ("official_url", bool(candidate.official_url)), ("materials", bool(candidate.materials))):
        if active:
            span = candidate.evidence_spans.get(field, "").strip()
            if not span:
                return False, f"evidence_empty_{field}"
            if span.casefold() not in source_text.casefold():
                return False, f"evidence_not_found_{field}"
    return True, None


def reject_fuzzy_rule(text: str) -> bool:
    return bool(re.search(r"通常|一般|大约|大概|建议早点|尽早|前几天|十点左右|不定期|视情况", text))
