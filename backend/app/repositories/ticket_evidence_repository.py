"""Read-only ticket evidence gathering and deterministic identity gates."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import re
from urllib.parse import urlsplit, urlunsplit
import uuid

from ..db import Database
from .effective_knowledge_repository import EffectiveKnowledgeRepository
from ..services.readiness_policy import sanitize_url


_IDENTIFIER_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_PASSPORT_RE = re.compile(r"(?<![A-Za-z])[A-Z][0-9]{7,8}(?![A-Za-z0-9])")


class TicketEvidenceError(ValueError):
    def __init__(self, code: str, message: str = "ticket evidence rejected") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class TicketEvidenceBundle:
    evidence: tuple[dict, ...]
    issues: tuple[dict, ...]
    identity_status: str


def contains_sensitive_identifier(text: str) -> bool:
    return bool(_IDENTIFIER_RE.search(text) or _PASSPORT_RE.search(text))


def sanitize_ticket_url(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = sanitize_url(value)
    parts = urlsplit(cleaned)
    try:
        host = ipaddress.ip_address(parts.hostname or "")
        if not host.is_global:
            raise TicketEvidenceError("unsafe_url")
    except TicketEvidenceError:
        raise
    except ValueError:
        # Host names are allowed here; SafeOfficialPageProvider performs DNS
        # validation before any network read.
        if parts.hostname in {"localhost", "localhost.localdomain"} or (parts.hostname or "").endswith(".local"):
            raise TicketEvidenceError("unsafe_url")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query, ""))


def _pointer_get(value, pointer: str):
    if pointer == "":
        return value
    if not pointer.startswith("/"):
        raise KeyError(pointer)
    current = value
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, list):
            current = current[int(token)]
        else:
            current = current[token]
    return current


class TicketIdentityGate:
    @staticmethod
    def check(plan: dict, *, target_pointer: str, target_label: str,
              source_text: str | None = None, explicit_target: bool = False) -> tuple[bool, str | None]:
        try:
            target = _pointer_get(plan, target_pointer)
        except (KeyError, IndexError, TypeError, ValueError):
            return False, "target_not_found"
        if not isinstance(target, dict):
            return False, "target_not_object"
        canonical = str(target.get("name", "")).strip()
        label = target_label.strip()
        if not canonical or not label or canonical.casefold() != label.casefold():
            return False, "target_label_mismatch"
        if source_text and label.casefold() not in source_text.casefold() and not explicit_target:
            return False, "source_identity_missing"
        return True, None


class TicketEvidenceRepository:
    """Aggregate saved Audit, knowledge and user evidence without network IO."""
    SOURCE_PRIORITY = {"official": 4, "user_confirmed": 3, "professional": 2, "knowledge": 1, "audit": 3}
    AUTHORITY_PRIORITY = {"official": 4, "user_confirmed": 3, "professional": 2, "knowledge": 1}

    def __init__(self, database: Database, *, dynamic_ttl_days: int = 7) -> None:
        self.database = database
        self.knowledge = EffectiveKnowledgeRepository(database)
        self.dynamic_ttl_days = dynamic_ttl_days

    @staticmethod
    def _parse_time(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                return None
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None

    def get_plan_and_run(self, run_id: str) -> tuple[dict, dict] | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT r.*,v.plan_json FROM ticket_runs r JOIN trip_versions v ON v.id=r.trip_version_id WHERE r.id=?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["plan_json"]), dict(row)
        except (TypeError, json.JSONDecodeError):
            raise TicketEvidenceError("invalid_trip_snapshot")

    def collect(self, *, run_id: str, target_pointer: str, target_label: str,
                user_evidence: list[dict] | None = None) -> TicketEvidenceBundle:
        loaded = self.get_plan_and_run(run_id)
        if loaded is None:
            raise TicketEvidenceError("ticket_run_not_found")
        plan, run = loaded
        try:
            config = json.loads(run.get("config_snapshot") or "{}")
            ttl_days = int(config.get("dynamic_ttl_days", self.dynamic_ttl_days))
        except (TypeError, ValueError, json.JSONDecodeError):
            ttl_days = self.dynamic_ttl_days
        if not 1 <= ttl_days <= 30:
            ttl_days = self.dynamic_ttl_days
        now = datetime.now(timezone.utc)
        target_ok, target_reason = TicketIdentityGate.check(plan, target_pointer=target_pointer, target_label=target_label)
        if not target_ok:
            return TicketEvidenceBundle((), ({"kind": "identity", "code": target_reason, "target_pointer": target_pointer},), "conflict")
        evidence: list[dict] = []
        issues: list[dict] = []
        with self.database.connect() as connection:
            user_rows = connection.execute("SELECT u.* FROM ticket_user_evidence u JOIN ticket_items i ON i.id=u.item_id JOIN ticket_runs old_run ON old_run.id=i.run_id JOIN ticket_runs current_run ON current_run.trip_id=old_run.trip_id AND current_run.trip_version_id=old_run.trip_version_id WHERE current_run.id=? AND i.target_pointer=? ORDER BY u.created_at", (run_id, target_pointer)).fetchall()
            for row in user_rows:
                text = row["user_text"]
                ok, reason = TicketIdentityGate.check(plan, target_pointer=target_pointer, target_label=target_label, source_text=text, explicit_target=row["selected_target"].casefold() == target_label.casefold())
                if not ok:
                    issues.append({"kind": "identity", "code": reason or "identity_invalid", "target_pointer": target_pointer})
                    continue
                evidence.append(self._evidence("user_confirmed", "user_confirmed", f"ticket_user_evidence:{row['id']}", sanitize_ticket_url(row["source_url"]) if row["source_url"] else None, target_label, {"text": text[:2000]}, row["created_at"], text[:2000], valid_until=self._dynamic_valid_until(row["created_at"], ttl_days), now=now))
            if run.get("audit_run_id"):
                rows = connection.execute(
                    "SELECT b.*,f.target_label FROM audit_booking_readiness b LEFT JOIN audit_findings f ON f.id=b.finding_id WHERE b.audit_run_id=? AND b.target_pointer=?",
                    (run["audit_run_id"], target_pointer),
                ).fetchall()
                for row in rows:
                    source_url = sanitize_ticket_url(row["official_url"])
                    fact = {"requirement": row["requirement_status"], "reservation_type": row["reservation_type"], "release_time_text": row["release_time_text"], "deadline_text": row["deadline_text"], "real_name_required": row["real_name_required"]}
                    evidence.append(self._evidence("audit", "professional", f"audit_booking:{row['id']}", source_url, target_label, fact, row["checked_at"], valid_until=self._dynamic_valid_until(row["checked_at"], ttl_days), now=now))
                finding_rows = connection.execute(
                    "SELECT e.* FROM audit_evidence e JOIN audit_findings f ON f.id=e.finding_id WHERE f.audit_run_id=? AND f.target_pointer=?",
                    (run["audit_run_id"], target_pointer),
                ).fetchall()
                for row in finding_rows:
                    normalized_kind = "official" if row["source_kind"] == "official_page" else "professional" if row["source_kind"] in {"amap_poi", "amap_route"} else "knowledge" if row["source_kind"] == "knowledge_claim" else "audit"
                    normalized_authority = row["authority_level"] if row["authority_level"] in self.AUTHORITY_PRIORITY else "professional"
                    fact = json.loads(row["fact_json"] or "{}")
                    valid_until = row["valid_until"] or self._dynamic_valid_until(row["captured_at"], ttl_days)
                    evidence.append(self._evidence(normalized_kind, normalized_authority, row["source_ref"], sanitize_ticket_url(row["source_url"]), row["title"], fact, row["captured_at"], row["excerpt"], bool(row["is_stale"]), valid_until=valid_until, now=now))
        target = _pointer_get(plan, target_pointer)
        city = plan.get("city")
        for claim in self.knowledge.find(name=target_label, city=city):
            valid_until = claim.valid_until
            parsed_until = self._parse_time(valid_until)
            evidence.append(self._evidence("knowledge", "knowledge", f"knowledge_claim:{claim.claim_id}", claim.source_url, claim.entity_name, {claim.predicate: claim.value}, claim.confirmed_at, claim.evidence_text, parsed_until is None or parsed_until <= now, valid_until=valid_until, now=now))
        for supplied in user_evidence or []:
            text = str(supplied.get("text", ""))
            if contains_sensitive_identifier(text):
                raise TicketEvidenceError("sensitive_identifier")
            explicit = str(supplied.get("selected_target", "")).strip()
            ok, reason = TicketIdentityGate.check(plan, target_pointer=target_pointer, target_label=target_label, source_text=text, explicit_target=explicit.casefold() == target_label.casefold())
            if not ok:
                issues.append({"kind": "identity", "code": reason, "target_pointer": target_pointer})
                continue
            captured = supplied.get("captured_at") or now.isoformat()
            evidence.append(self._evidence("user_confirmed", "user_confirmed", f"user:{supplied.get('id', uuid.uuid4())}", sanitize_ticket_url(supplied.get("url")), target_label, {"text": text[:2000]}, captured, text[:2000], valid_until=self._dynamic_valid_until(captured, ttl_days), now=now))
        evidence.sort(key=lambda item: (-self.SOURCE_PRIORITY.get(item["source_kind"], 0), item["source_ref"]))
        # Same-authority contradictory structured facts require review; lower
        # priority knowledge never overrides an official/user-confirmed value.
        by_field: dict[str, dict[str, set[str]]] = {}
        for item in evidence:
            for key, value in item["fact"].items():
                by_field.setdefault(key, {}).setdefault(json.dumps(value, ensure_ascii=False, sort_keys=True), set()).add(item["authority"])
        for field, values in by_field.items():
            if len(values) > 1:
                top = max(self.AUTHORITY_PRIORITY.get(a, 0) for value_auth in values.values() for a in value_auth)
                if sum(1 for value_auth in values.values() if any(self.AUTHORITY_PRIORITY.get(a, 0) == top for a in value_auth)) > 1:
                    issues.append({"kind": "requirement_conflict", "code": "same_authority_conflict", "field": field, "target_pointer": target_pointer})
        return TicketEvidenceBundle(tuple(evidence), tuple(issues), "confirmed" if evidence and not issues else ("conflict" if issues else "unknown"))

    @staticmethod
    def _dynamic_valid_until(captured_at: str | None, ttl_days: int) -> str | None:
        parsed = TicketEvidenceRepository._parse_time(captured_at)
        return (parsed + timedelta(days=ttl_days)).isoformat() if parsed else None

    @staticmethod
    def _evidence(source_kind, authority, source_ref, source_url, title, fact, captured_at, excerpt=None, stale=False, valid_until=None, now=None):
        payload = json.dumps({"fact": fact, "excerpt": excerpt or ""}, ensure_ascii=False, sort_keys=True)
        parsed_until = TicketEvidenceRepository._parse_time(valid_until)
        parsed_captured = TicketEvidenceRepository._parse_time(captured_at)
        expired = parsed_until is None or parsed_until <= (now or datetime.now(timezone.utc))
        invalid_time = parsed_captured is None
        return {"id": str(uuid.uuid4()), "source_kind": source_kind, "authority": authority, "source_ref": source_ref, "source_url": source_url, "title": title, "excerpt": (excerpt or "")[:2000], "fact": fact, "captured_at": captured_at, "valid_until": valid_until, "content_hash": hashlib.sha256(payload.encode()).hexdigest(), "is_stale": bool(stale or expired or invalid_time)}
