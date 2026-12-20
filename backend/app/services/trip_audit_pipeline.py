"""Recoverable evidence-first itinerary audit pipeline."""

from datetime import datetime, timezone
import hashlib
import json

from ..adapters.audit.amap import AmapAuditProvider, RouteFact
from ..adapters.audit.base import FactCandidate, SourceFailure
from ..adapters.audit.official_fact_extract import extract_official_facts
from ..adapters.audit.official_page import SafeOfficialPageProvider
from ..adapters.audit.public_search import CallBudget, PublicSearchProvider, SearchQuery
from ..models.audit import AuthorityLevel, EvidenceSourceKind, SourceAttemptStatus
from ..repositories.audit_repository import AuditRepository
from ..repositories.effective_knowledge_repository import (
    EffectiveKnowledgeClaim,
    EffectiveKnowledgeRepository,
)
from ..repositories.job_repository import Job
from ..repositories.trip_repository import TripRepository
from .audit_rules.core import evaluate_load, evaluate_walk_threshold, normalize_transport


def _stable_id(*parts: str) -> str:
    return hashlib.sha256(":".join(parts).encode()).hexdigest()[:32]


def _content_hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


class TripAuditPipeline:
    def __init__(
        self,
        audit_repository: AuditRepository,
        trip_repository: TripRepository,
        *,
        knowledge_repository: EffectiveKnowledgeRepository | None = None,
        amap: AmapAuditProvider | None = None,
        public_search: PublicSearchProvider | None = None,
        official_pages: SafeOfficialPageProvider | None = None,
        walk_max_meters: int = 2000,
        normal_load_minutes: int = 480,
        blocking_load_minutes: int = 660,
        day_window_minutes: int = 600,
        max_external_calls: int = 100,
    ) -> None:
        self.audit_repository = audit_repository
        self.trip_repository = trip_repository
        self.knowledge_repository = knowledge_repository
        self.amap = amap
        self.public_search = public_search
        self.official_pages = official_pages
        self.walk_max_meters = walk_max_meters
        self.normal_load_minutes = normal_load_minutes
        self.blocking_load_minutes = blocking_load_minutes
        self.day_window_minutes = day_window_minutes
        self.max_external_calls = max_external_calls

    async def process(self, job: Job) -> None:
        run = self.audit_repository.get_run(job.target_id)
        if run is None:
            raise RuntimeError("audit run not found")
        if not self.audit_repository.mark_running(job.target_id):
            run = self.audit_repository.get_run(job.target_id) or run
            if run["status"] in {"completed", "partial", "failed", "cancelled"}:
                return
        snapshot = self.trip_repository.get_version(run["trip_id"], run["trip_version_id"])
        if snapshot is None or snapshot.plan_hash != run["plan_hash"]:
            self.audit_repository.save_summary(
                job.target_id, status="failed", summary={}, error_code="invalid_plan"
            )
            return

        counts = {"blocking": 0, "warning": 0, "unknown": 0, "unavailable": 0}
        external_calls = 0
        plan = snapshot.plan
        for day_position, day in enumerate(plan.days):
            route_minutes = 0
            routes_complete = True
            for attraction_position, attraction in enumerate(day.attractions):
                pointer = f"/days/{day_position}/attractions/{attraction_position}"
                knowledge = self._knowledge(attraction.name, plan.city)
                self._save_knowledge_context(
                    job.target_id, pointer, attraction.name, knowledge, counts
                )
                official: list[FactCandidate] = []

                if self.amap is None or external_calls >= self.max_external_calls:
                    amap_result: list[FactCandidate] | SourceFailure = SourceFailure(
                        SourceAttemptStatus.NOT_CONFIGURED,
                        "amap_not_configured",
                        "高德审计数据源未配置",
                        False,
                    )
                else:
                    external_calls += 1
                    amap_result = await self.amap.lookup_poi(attraction, plan.city)
                self._save_poi_finding(job.target_id, pointer, attraction, amap_result, counts)

                if (
                    self.public_search is not None
                    and self.official_pages is not None
                    and external_calls < self.max_external_calls
                ):
                    external_calls += 1
                    official, fetch_calls = await self._official_facts(
                        job.target_id,
                        pointer,
                        attraction.name,
                        plan.city,
                        self.max_external_calls - external_calls,
                    )
                    external_calls += fetch_calls
                self._save_booking_finding(
                    job.target_id, pointer, attraction.name, knowledge, official, counts
                )

                if attraction_position == 0:
                    continue
                previous = day.attractions[attraction_position - 1]
                leg_pointer = (
                    f"/days/{day_position}/attractions/"
                    f"{attraction_position - 1}/to/{attraction_position}"
                )
                minutes, complete, used = await self._audit_leg(
                    job.target_id,
                    leg_pointer,
                    previous,
                    attraction,
                    normalize_transport(day.transportation),
                    plan.city,
                    max(0, self.max_external_calls - external_calls),
                    counts,
                )
                external_calls += used
                route_minutes += minutes
                routes_complete = routes_complete and complete

            visit_minutes = sum(max(0, item.visit_duration) for item in day.attractions)
            day_pointer = f"/days/{day_position}"
            if routes_complete:
                result = evaluate_load(
                    visit_minutes,
                    route_minutes,
                    normal=self.normal_load_minutes,
                    blocking=self.blocking_load_minutes,
                    day_window=self.day_window_minutes,
                )
                self._save_rule_finding(
                    job.target_id, day_pointer, day.date, day, result, counts
                )
            else:
                self._save_unknown_load(
                    job.target_id,
                    day_pointer,
                    day.date,
                    day,
                    visit_minutes,
                    counts,
                )

        status = "partial" if counts["unknown"] or counts["unavailable"] else "completed"
        self.audit_repository.save_summary(
            job.target_id,
            status=status,
            summary={**counts, "external_calls": external_calls},
        )

    def _knowledge(self, name: str, city: str) -> list[EffectiveKnowledgeClaim]:
        if self.knowledge_repository is None:
            return []
        return self.knowledge_repository.find(name=name, city=city)

    def _save_knowledge_context(
        self, run_id, pointer, label, knowledge, counts
    ) -> None:
        if not knowledge:
            return
        now = datetime.now(timezone.utc).isoformat()
        predicates = sorted({item.predicate for item in knowledge})
        finding = self._finding(
            run_id,
            "poi.knowledge_context",
            pointer,
            label,
            {"name": label},
            "confirmed",
            "info",
            "已关联人工确认或确定性发布的离线知识",
            {"claim_count": len(knowledge), "predicates": predicates},
            now,
        )
        evidence = [self._knowledge_evidence(run_id, item) for item in knowledge]
        for item in evidence:
            item["finding_id"] = finding["id"]
            item["id"] = _stable_id(run_id, finding["id"], item["source_ref"])
        self._count(counts, finding)
        self.audit_repository.save_finding(
            run_id=run_id, finding=finding, evidence=evidence
        )

    async def _official_facts(
        self, run_id: str, pointer: str, name: str, city: str, remaining: int
    ) -> tuple[list[FactCandidate], int]:
        result = await self.public_search.search_official_sources(
            SearchQuery(f"{city} {name} 官方"), CallBudget(max(0, min(1, remaining)))
        )
        if isinstance(result, SourceFailure):
            self._record_failure(run_id, "public_search", "official_source", pointer, result)
            return [], 0
        self.audit_repository.record_source_attempt(
            run_id,
            provider="public_search",
            purpose="official_source",
            target_pointer=pointer,
            status="succeeded",
        )
        if not result or remaining <= 0:
            return [], 0
        page = await self.official_pages.fetch(result[0].url)
        if isinstance(page, SourceFailure):
            self._record_failure(run_id, "official_page", "official_fact", pointer, page)
            return [], 1
        self.audit_repository.record_source_attempt(
            run_id,
            provider="official_page",
            purpose="official_fact",
            target_pointer=pointer,
            status="succeeded",
        )
        facts = extract_official_facts(page)
        target = "".join(name.split()).casefold()
        identities = [
            item
            for item in facts
            if item.fact.get("type") == "poi_identity"
            and target
            in "".join(str(item.fact.get("name", "")).split()).casefold()
        ]
        return (facts if identities else []), 1

    def _save_poi_finding(self, run_id, pointer, attraction, result, counts) -> None:
        now = datetime.now(timezone.utc).isoformat()
        if isinstance(result, SourceFailure):
            self._record_failure(run_id, "amap", "poi_identity", pointer, result)
            status = "unavailable" if result.retryable else "unknown"
            finding = self._finding(
                run_id,
                "poi.city_identity",
                pointer,
                attraction.name,
                attraction,
                status,
                "warning",
                result.message,
                {},
                now,
                result.error_code,
            )
            self._count(counts, finding)
            self.audit_repository.save_finding(run_id=run_id, finding=finding)
            return
        self.audit_repository.record_source_attempt(
            run_id,
            provider="amap",
            purpose="poi_identity",
            target_pointer=pointer,
            status="succeeded",
        )
        finding = self._finding(
            run_id,
            "poi.city_identity",
            pointer,
            attraction.name,
            attraction,
            "confirmed",
            "info",
            "高德地点与行程景点匹配",
            result[0].fact,
            now,
        )
        self._count(counts, finding)
        self.audit_repository.save_finding(
            run_id=run_id,
            finding=finding,
            evidence=[
                self._candidate_evidence(run_id, finding["id"], item) for item in result
            ],
        )

    def _save_booking_finding(
        self, run_id, pointer, label, knowledge, official, counts
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        official_reservation = [
            item
            for item in official
            if item.fact.get("type") == "reservation_requirement"
        ]
        knowledge_reservation = [
            item for item in knowledge if item.predicate == "reservation_rule"
        ]
        evidence = [
            self._knowledge_evidence(run_id, item) for item in knowledge_reservation
        ]
        if official_reservation:
            required = any(bool(item.fact.get("required")) for item in official_reservation)
            status, severity = "confirmed", "warning" if required else "info"
            message = (
                "官方页面显示该景点需要预约"
                if required
                else "官方页面显示该景点无需预约"
            )
            requirement = "required" if required else "not_required"
            evidence.extend(
                self._candidate_evidence(run_id, "", item)
                for item in official_reservation
            )
        elif knowledge_reservation:
            status, severity = "unknown", "warning"
            message = "离线知识包含预约提示，但缺少当前官方证据"
            requirement = "unknown"
        else:
            status, severity = "unknown", "warning"
            message = "尚无可确认的预约要求"
            requirement = "unknown"
        finding = self._finding(
            run_id,
            "poi.reservation_requirement",
            pointer,
            label,
            {"name": label},
            status,
            severity,
            message,
            {
                "knowledge_claim_count": len(knowledge_reservation),
                "official_fact_count": len(official_reservation),
            },
            now,
            None if status == "confirmed" else "reservation_evidence_unavailable",
        )
        for item in evidence:
            item["finding_id"] = finding["id"]
            item["id"] = _stable_id(run_id, finding["id"], item["source_ref"])
        self._count(counts, finding)
        self.audit_repository.save_finding(
            run_id=run_id, finding=finding, evidence=evidence
        )
        self.audit_repository.save_booking_readiness(
            run_id,
            {
                "id": _stable_id(run_id, "booking", pointer),
                "finding_id": finding["id"],
                "target_pointer": pointer,
                "requirement_status": requirement,
                "reservation_type": "unknown",
                "official_url": (
                    official_reservation[0].source_url
                    if official_reservation
                    else None
                ),
                "checked_at": now,
            },
        )

    async def _audit_leg(
        self, run_id, pointer, origin, destination, mode, city, budget, counts
    ):
        if self.amap is None or budget <= 0:
            self._save_leg_failure(
                run_id, pointer, origin, destination, "amap_not_configured", counts
            )
            return 0, False, 0
        used = 1
        walking = await self.amap.route(origin, destination, mode="walking", city=city)
        if isinstance(walking, SourceFailure):
            self._record_failure(run_id, "amap", "walking_route", pointer, walking)
            self._save_leg_failure(
                run_id, pointer, origin, destination, walking.error_code, counts
            )
            return 0, False, used
        selected: RouteFact | SourceFailure = walking
        rule = evaluate_walk_threshold(
            walking.distance_meters, max_meters=self.walk_max_meters
        )
        if rule.status != "confirmed":
            if mode not in {"transit", "driving"} or budget - used <= 0:
                self._save_leg_failure(
                    run_id, pointer, origin, destination, "transport_unknown", counts
                )
                return 0, False, used
            used += 1
            selected = await self.amap.route(
                origin, destination, mode=mode, city=city
            )
        if isinstance(selected, SourceFailure):
            self._record_failure(run_id, "amap", "route", pointer, selected)
            self._save_leg_failure(
                run_id, pointer, origin, destination, selected.error_code, counts
            )
            return 0, False, used
        self.audit_repository.record_source_attempt(
            run_id,
            provider="amap",
            purpose="route",
            target_pointer=pointer,
            status="succeeded",
        )
        fact = {
            "distance_meters": selected.distance_meters,
            "duration_seconds": selected.duration_seconds,
            "route_type": selected.route_type,
        }
        now = datetime.now(timezone.utc).isoformat()
        finding = self._finding(
            run_id,
            "leg.reachability",
            pointer,
            f"{origin.name} → {destination.name}",
            fact,
            "confirmed",
            "info",
            "相邻地点存在可用路线",
            fact,
            now,
        )
        self._count(counts, finding)
        candidate = FactCandidate(
            EvidenceSourceKind.AMAP_ROUTE,
            AuthorityLevel.PROFESSIONAL,
            f"amap:route:{_content_hash(fact)}",
            fact,
            datetime.now(timezone.utc),
        )
        self.audit_repository.save_finding(
            run_id=run_id,
            finding=finding,
            evidence=[self._candidate_evidence(run_id, finding["id"], candidate)],
        )
        return (selected.duration_seconds + 59) // 60, True, used

    def _save_leg_failure(
        self, run_id, pointer, origin, destination, code, counts
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        finding = self._finding(
            run_id,
            "leg.reachability",
            pointer,
            f"{origin.name} → {destination.name}",
            {"origin": origin.name, "destination": destination.name},
            "unavailable",
            "warning",
            "相邻地点路线暂时无法确认",
            {},
            now,
            code,
        )
        self._count(counts, finding)
        self.audit_repository.save_finding(run_id=run_id, finding=finding)

    def _save_rule_finding(
        self, run_id, pointer, label, target, result, counts
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        finding = self._finding(
            run_id,
            result.rule_code,
            pointer,
            label,
            target,
            result.status,
            result.severity,
            result.message,
            result.details,
            now,
        )
        self._count(counts, finding)
        self.audit_repository.save_finding(run_id=run_id, finding=finding)

    def _save_unknown_load(
        self, run_id, pointer, label, target, visit_minutes, counts
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        finding = self._finding(
            run_id,
            "day.estimated_load",
            pointer,
            label,
            target,
            "unknown",
            "warning",
            "路线数据不完整，无法估算全天负荷",
            {
                "visit_minutes": visit_minutes,
                "route_minutes": None,
                "estimated_minutes": None,
            },
            now,
            "route_unavailable",
        )
        self._count(counts, finding)
        self.audit_repository.save_finding(run_id=run_id, finding=finding)

    def _record_failure(self, run_id, provider, purpose, pointer, failure) -> None:
        status = getattr(failure.status, "value", failure.status)
        self.audit_repository.record_source_attempt(
            run_id,
            provider=provider,
            purpose=purpose,
            target_pointer=pointer,
            status=status,
            error_code=failure.error_code,
            error_message=failure.message,
        )

    @staticmethod
    def _finding(
        run_id,
        rule,
        pointer,
        label,
        target,
        status,
        severity,
        message,
        details,
        now,
        error=None,
    ):
        raw = target.model_dump(mode="json") if hasattr(target, "model_dump") else target
        if rule.startswith("leg."):
            target_kind = "leg"
        elif rule.startswith("day."):
            target_kind = "day"
        elif "reservation" in rule:
            target_kind = "booking"
        else:
            target_kind = "attraction"
        return {
            "id": _stable_id(run_id, rule, pointer),
            "rule_code": rule,
            "target_kind": target_kind,
            "target_pointer": pointer,
            "target_label": label,
            "target_hash": _content_hash(raw),
            "status": status,
            "severity": severity,
            "message": message,
            "details": details,
            "checked_at": now,
            "error_code": error,
        }

    @staticmethod
    def _count(counts, finding) -> None:
        if finding["severity"] == "blocking":
            counts["blocking"] += 1
        elif finding["severity"] == "warning":
            counts["warning"] += 1
        if finding["status"] in {"unknown", "unavailable"}:
            counts[finding["status"]] += 1

    @staticmethod
    def _candidate_evidence(run_id, finding_id, candidate):
        fact = candidate.fact
        return {
            "id": _stable_id(run_id, finding_id, candidate.source_ref),
            "finding_id": finding_id,
            "source_kind": candidate.source_kind.value,
            "authority_level": candidate.authority_level.value,
            "source_ref": candidate.source_ref,
            "source_url": candidate.source_url,
            "title": candidate.title,
            "excerpt": candidate.excerpt,
            "fact": fact,
            "captured_at": candidate.captured_at.isoformat(),
            "valid_until": (
                candidate.valid_until.isoformat() if candidate.valid_until else None
            ),
            "content_hash": _content_hash(fact),
            "is_stale": False,
        }

    @staticmethod
    def _knowledge_evidence(run_id, claim):
        fact = {"predicate": claim.predicate, "value": claim.value}
        authority = (
            "user_confirmed"
            if claim.decision in {"accept", "edit"}
            else "knowledge"
        )
        return {
            "id": _stable_id(run_id, claim.claim_id),
            "finding_id": "",
            "source_kind": "knowledge_claim",
            "authority_level": authority,
            "source_ref": claim.claim_id,
            "source_url": claim.source_url,
            "title": claim.entity_name,
            "excerpt": claim.evidence_text,
            "fact": fact,
            "captured_at": claim.confirmed_at,
            "valid_until": claim.valid_until,
            "content_hash": _content_hash(fact),
            "is_stale": False,
        }
