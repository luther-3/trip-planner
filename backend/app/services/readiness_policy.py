"""Pure validation and deterministic key rules for readiness proposals."""

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import uuid
from zoneinfo import ZoneInfo
from urllib.parse import unquote_plus, urlsplit, urlunsplit


ENUMS = {
    "domain": {"audit", "restaurant", "ticket", "manual"},
    "action_type": {"reservation", "ticket_purchase", "identity_prepare", "requirement_check", "document_prepare", "other"},
    "severity": {"blocking", "important", "info"},
}
AUTHORITY_VALUES = {"official", "professional", "user_confirmed", "knowledge", "user"}
_SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "accesstoken", "refresh_token", "refreshtoken",
    "id_token", "idtoken", "auth", "authorization", "client_secret",
    "clientsecret", "secret", "api_key", "apikey", "key", "signature",
    "sig", "password", "passwd", "session", "sessionid", "session_id",
    "x_amz_credential", "x_amz_signature", "x_amz_security_token",
}
_TRACKING_QUERY_KEYS = {
    "gclid", "dclid", "fbclid", "msclkid", "yclid", "mc_cid", "mc_eid",
    "igshid", "twclid", "gbraid", "wbraid", "_ga", "_gl", "spm",
}


def _safe_query(raw_query: str) -> str:
    """Keep opaque business pairs byte-for-byte; remove only explicit secrets/tracking."""
    if not raw_query:
        return ""
    retained: list[str] = []
    for pair in raw_query.split("&"):
        raw_key = pair.partition("=")[0]
        key = unquote_plus(raw_key).casefold().replace("-", "_")
        if key in _SENSITIVE_QUERY_KEYS or key in _TRACKING_QUERY_KEYS or key.startswith("utm_"):
            continue
        retained.append(pair)
    return "&".join(retained)


class ReadinessPolicy:
    RULE_VERSION = "audit-readiness-v1"

    @classmethod
    def validate(cls, proposal: dict) -> tuple[bool, str | None]:
        for field, values in ENUMS.items():
            if proposal.get(field) not in values:
                return False, f"invalid_{field}"
        if not proposal.get("target_pointer") or not proposal.get("target_hash"):
            return False, "invalid_target"
        evidence = proposal.get("evidence") or []
        if proposal.get("origin", "system") == "system" and not evidence:
            return False, "system_evidence_required"
        if proposal.get("official_deadline") and proposal.get("deadline_kind") not in (None, "official"):
            return False, "official_deadline_kind_mismatch"
        if proposal.get("suggested_check_at") and proposal.get("deadline_kind") == "official":
            return False, "suggested_is_not_official"
        if proposal.get("official_open_at") and proposal.get("official_deadline"):
            if _parse_time(proposal["official_open_at"]) > _parse_time(proposal["official_deadline"]):
                return False, "official_open_after_deadline"
        for item in evidence:
            if item.get("authority") not in AUTHORITY_VALUES:
                return False, "invalid_evidence_authority"
        url = proposal.get("trusted_url")
        if url:
            try: sanitize_url(url)
            except ValueError: return False, "unsafe_url"
        if proposal.get("official_deadline") and not any(item.get("authority") in {"official", "user_confirmed"} for item in evidence):
            return False, "official_deadline_evidence_required"
        if proposal.get("official_open_at") and not any(item.get("authority") in {"official", "user_confirmed"} for item in evidence):
            return False, "official_open_evidence_required"
        return True, None

    @classmethod
    def normalize(cls, proposal: dict, *, trip_version_id: str) -> dict:
        result = dict(proposal)
        result["origin"] = result.get("origin", "system")
        result["trusted_url"] = sanitize_url(result.get("trusted_url")) if result.get("trusted_url") else None
        result["deadline_kind"] = "official" if result.get("official_deadline") else ("suggested" if result.get("suggested_check_at") else "none")
        result["action_key"] = cls.action_key(trip_version_id, result)
        result["id"] = str(uuid.uuid4())
        result["evidence"] = [{**item, "id": item.get("id", str(uuid.uuid4()))} for item in result.get("evidence", [])]
        return result

    @staticmethod
    def action_key(trip_version_id: str, proposal: dict) -> str:
        parts = [trip_version_id, proposal.get("domain", ""), proposal.get("action_type", ""), proposal.get("target_pointer", ""), proposal.get("target_hash", ""), proposal.get("source_rule", ""), proposal.get("source_rule_version", "")]
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()

    @staticmethod
    def suggested_check_at(*, target_date: str | None, trip_start_date: str, lead_days: int = 7, timezone_name: str = "Asia/Shanghai") -> str:
        if not 1 <= lead_days <= 30: raise ValueError("lead_days_out_of_range")
        base = date.fromisoformat(target_date or trip_start_date)
        return datetime.combine(base - timedelta(days=lead_days), datetime.min.time(), tzinfo=ZoneInfo(timezone_name)).isoformat()

    @classmethod
    def dedupe_sort(cls, proposals: list[dict], *, trip_version_id: str, max_actions: int = 100) -> tuple[list[dict], list[dict]]:
        accepted: dict[str, dict] = {}; rejected = []
        for proposal in proposals:
            ok, reason = cls.validate(proposal)
            if not ok:
                rejected.append({"proposal": proposal.get("target_pointer"), "reason": reason})
                continue
            normalized = cls.normalize(proposal, trip_version_id=trip_version_id)
            accepted.setdefault(normalized["action_key"], normalized)
        if len(accepted) > max_actions:
            rejected.extend({"proposal": item.get("target_pointer"), "reason": "action_limit"} for item in list(accepted.values())[max_actions:])
            accepted = dict(list(sorted(accepted.items()))[:max_actions])
        return sorted(accepted.values(), key=lambda item: (item["severity"], item["target_pointer"], item["action_key"])), rejected


def sanitize_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("unsafe_url")
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", _safe_query(parts.query), ""))


def _parse_time(value: str | datetime) -> datetime:
    if isinstance(value, datetime): parsed = value
    else: parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
