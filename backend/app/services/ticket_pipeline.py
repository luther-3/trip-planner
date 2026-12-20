"""Bounded ticket research pipeline; no booking or payment side effects."""
from datetime import date, datetime, timezone
import hashlib
import json
from zoneinfo import ZoneInfo

from ..adapters.extraction.ticket_rule_extractor import TicketExtractionError, TicketRuleExtractor
from ..models.ticket import RealNameStatus, ReleaseRuleKind, TicketRequirement
from ..repositories.ticket_evidence_repository import TicketEvidenceRepository
from ..repositories.ticket_repository import TicketRepository, TicketRepositoryError
from .ticket_policy import TicketReleaseRule, calculate_ticket_window


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _pointer_get(value, pointer: str):
    current = value
    for token in pointer[1:].split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        current = current[int(token)] if isinstance(current, list) else current[token]
    return current


class TicketResearchPipeline:
    RULES_VERSION = "ticket-rules-v1"

    def __init__(self, repository: TicketRepository, *, evidence_repository: TicketEvidenceRepository | None = None,
                 extractor: TicketRuleExtractor | None = None, lead_days: int = 7, max_external_calls: int = 60, dynamic_ttl_days: int = 7) -> None:
        self.repository = repository
        self.dynamic_ttl_days = dynamic_ttl_days
        self.evidence_repository = evidence_repository or TicketEvidenceRepository(repository.database, dynamic_ttl_days=dynamic_ttl_days)
        self.extractor = extractor or TicketRuleExtractor()
        self.lead_days = lead_days
        self.max_external_calls = max_external_calls

    def run(self, run_id: str) -> dict:
        run = self.repository.get_run(run_id)
        if run is None:
            raise TicketRepositoryError("ticket_run_not_found")
        if run["status"] == "cancelled":
            return run
        if run["status"] in {"ready", "partial", "review_required", "failed", "stale"}:
            return run
        configured_budget = run.get("provider_budget", {}).get("max_external_calls")
        if isinstance(configured_budget, int) and configured_budget >= 1:
            self.max_external_calls = min(self.max_external_calls, configured_budget)
        with self.repository.database.connect() as connection:
            current = connection.execute("SELECT current_version_id FROM trips WHERE id=?", (run["trip_id"],)).fetchone()
            if current is None or current["current_version_id"] != run["trip_version_id"]:
                self.repository.save_summary(run_id, status="stale", summary={"items": 0}, error_code="trip_version_changed")
                return self.repository.get_run(run_id) or run
        self.repository.mark_running(run_id)
        loaded = self.evidence_repository.get_plan_and_run(run_id)
        if loaded is None:
            self.repository.save_summary(run_id, status="failed", summary={}, error_code="trip_snapshot_missing")
            return self.repository.get_run(run_id)
        plan, _ = loaded
        items = 0; conflicts = 0; unknown = 0; failures = 0; external_calls = 0
        for day_index, day in enumerate(plan.get("days", [])):
            visit_date = day.get("date")
            if not visit_date:
                continue
            for attraction_index, attraction in enumerate(day.get("attractions", [])):
                current_run = self.repository.get_run(run_id)
                if current_run and current_run.get("cancel_requested"):
                    self.repository.save_summary(run_id, status="cancelled", summary={"items": items})
                    return self.repository.get_run(run_id) or run
                if items >= self.repository.max_items:
                    failures += 1
                    continue
                pointer = f"/days/{day_index}/attractions/{attraction_index}"
                try:
                    item_status, used_calls = self._research_item(run_id, plan, pointer, attraction, visit_date, external_calls)
                    external_calls += used_calls
                except Exception:
                    failures += 1
                    continue
                items += 1
                conflicts += item_status == "conflict"
                unknown += item_status in {"unknown", "unavailable"}
        status = "failed" if failures and not items else "partial" if failures or conflicts or unknown else "ready"
        self.repository.save_summary(run_id, status=status, summary={"items": items, "conflicts": conflicts, "unknown": unknown, "failures": failures})
        return self.repository.get_run(run_id) or run

    def _research_item(self, run_id: str, plan: dict, pointer: str, attraction: dict, visit_date: str, external_calls: int) -> tuple[str, int]:
        label = str(attraction.get("name", "")).strip()
        bundle = self.evidence_repository.collect(run_id=run_id, target_pointer=pointer, target_label=label)
        evidence = list(bundle.evidence)
        checked_at = datetime.now(timezone.utc)
        active_evidence = []
        for source in evidence:
            valid_until = source.get("valid_until")
            expired = False
            if valid_until:
                try:
                    parsed_until = datetime.fromisoformat(valid_until.replace("Z", "+00:00"))
                    expired = parsed_until.tzinfo is None or parsed_until <= checked_at
                except (TypeError, ValueError, OverflowError):
                    expired = True
            if source.get("is_stale") or expired:
                continue
            else:
                active_evidence.append(source)
        issues = list(bundle.issues)
        candidate = None; candidate_source = None
        used_calls = 0
        not_configured_attempt_recorded = False
        for source in active_evidence:
            if source.get("is_stale"):
                continue
            text = source.get("excerpt") or ""
            if label.casefold() not in text.casefold():
                continue
            if self.extractor.model is None:
                if not_configured_attempt_recorded:
                    continue
                not_configured_attempt_recorded = True
                not_configured_at = datetime.now(timezone.utc).isoformat()
                self.repository.save_source_attempt(run_id, {"provider": "ticket_extractor", "purpose": "rule_extract", "target_pointer": pointer, "status": "not_configured", "attempt_no": 1, "error_code": "model_not_configured", "started_at": not_configured_at, "finished_at": not_configured_at})
                continue
            if external_calls + used_calls >= self.max_external_calls:
                self.repository.save_source_attempt(run_id, {"provider": "ticket_extractor", "purpose": "rule_extract", "target_pointer": pointer, "status": "rejected", "attempt_no": 1, "error_code": "budget_exhausted", "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": datetime.now(timezone.utc).isoformat()})
                break
            started = datetime.now(timezone.utc).isoformat()
            try:
                remaining = self.max_external_calls - external_calls - used_calls
                self.extractor._max_calls = remaining
                candidate = self.extractor.extract(text, target_pointer=pointer, target_label=label)
                used = self.extractor.last_call_count
                used_calls += used
                self.repository.save_source_attempt(run_id, {"provider": "ticket_extractor", "purpose": "rule_extract", "target_pointer": pointer, "status": "succeeded" if candidate else "failed", "attempt_no": 1, "error_code": None if candidate else "model_unavailable", "started_at": started, "finished_at": datetime.now(timezone.utc).isoformat()})
                if candidate:
                    candidate_source = source
                    break
            except Exception:
                used_calls += self.extractor.last_call_count
                self.repository.save_source_attempt(run_id, {"provider": "ticket_extractor", "purpose": "rule_extract", "target_pointer": pointer, "status": "failed", "attempt_no": 1, "error_code": "extraction_failed", "started_at": started, "finished_at": datetime.now(timezone.utc).isoformat()})
        requirement = TicketRequirement.UNKNOWN
        real_name = RealNameStatus.UNKNOWN
        release_rule = TicketReleaseRule(kind=ReleaseRuleKind.UNKNOWN)
        official_deadline = None
        official_url = None
        materials: list[str] = []
        rule_text = None
        candidate_payload = None
        for source in active_evidence:
            fact = source.get("fact", {})
            if requirement is TicketRequirement.UNKNOWN:
                req = fact.get("requirement")
                reservation = fact.get("reservation_type")
                requirement = {"required": TicketRequirement.TIMED_RESERVATION if reservation == "timed_entry" else TicketRequirement.PAID_TICKET if reservation == "ticket_purchase" else TicketRequirement.FREE_RESERVATION, "not_required": TicketRequirement.NOT_REQUIRED}.get(req, requirement)
            if real_name is RealNameStatus.UNKNOWN and fact.get("real_name_required") is not None:
                real_name = RealNameStatus.REQUIRED if fact["real_name_required"] else RealNameStatus.NOT_REQUIRED
            if source.get("authority") in {"official", "user_confirmed"} and source.get("source_url"):
                official_url = source["source_url"]
        if candidate:
            requirement = candidate.requirement
            real_name = candidate.real_name_status
            release_rule = candidate.release_rule
            official_deadline = candidate.official_deadline
            official_url = candidate.official_url or official_url
            materials = candidate.materials
            rule_text = candidate.rule_text
            candidate_payload = {"candidate": candidate.model_dump(mode="json"), "evidence_spans": candidate.evidence_spans, "source_kind": candidate_source.get("source_kind", "knowledge") if candidate_source else "knowledge"}
        visit = date.fromisoformat(visit_date)
        window = calculate_ticket_window(visit_date=visit, release_rule=release_rule, official_deadline=official_deadline, suggested_lead_days=self.lead_days)
        if bundle.identity_status == "conflict" or issues:
            status = "conflict"
        elif not active_evidence or requirement is TicketRequirement.UNKNOWN or release_rule.kind in {ReleaseRuleKind.UNKNOWN, ReleaseRuleKind.DAILY_TIME_UNKNOWN_DATE} or not (candidate_source and candidate_source.get("authority") in {"official", "user_confirmed"}):
            status = "unknown"
        else:
            status = "confirmed"
        if status == "conflict":
            issues.extend({"kind": "identity", "code": issue.get("code", "identity_conflict"), "target_pointer": pointer} for issue in bundle.issues if issue.get("kind") == "identity")
        valid_untils = []
        for source in active_evidence:
            if source.get("valid_until"):
                valid_untils.append(source["valid_until"])
        item = {"target_pointer": pointer, "target_label": label, "target_hash": _hash(attraction), "visit_date": visit_date, "requirement": requirement.value, "real_name_status": real_name.value, "release_rule": release_rule.model_dump(mode="json"), "official_open_at": window.official_open_at.isoformat() if status == "confirmed" and window.official_open_at else None, "official_deadline": window.official_deadline.isoformat() if status == "confirmed" and window.official_deadline else None, "suggested_check_at": window.suggested_check_at.isoformat(), "official_url": official_url if status == "confirmed" else None, "materials": materials, "rule_text": rule_text, "status": status, "checked_at": checked_at.isoformat(), "valid_until": min(valid_untils) if status == "confirmed" and valid_untils else None}
        self.repository.save_item(run_id, item, evidence=evidence, candidate=candidate_payload, issues=issues)
        return status, used_calls
