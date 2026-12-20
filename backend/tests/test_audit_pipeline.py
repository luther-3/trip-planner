from datetime import datetime, timezone

import pytest

from app.adapters.audit.amap import RouteFact
from app.adapters.audit.base import FactCandidate
from app.adapters.audit.official_page import OfficialPageResult
from app.adapters.audit.public_search import FakePublicSearchProvider, SearchHit
from app.db import Database
from app.models.audit import AuthorityLevel, EvidenceSourceKind
from app.models.schemas import TripPlan
from app.repositories.audit_repository import AuditRepository
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeClaim
from app.repositories.trip_repository import TripRepository
from app.services.trip_audit_pipeline import TripAuditPipeline


def plan() -> TripPlan:
    return TripPlan.model_validate(
        {
            "city": "重庆",
            "start_date": "2026-09-01",
            "end_date": "2026-09-01",
            "days": [
                {
                    "date": "2026-09-01",
                    "day_index": 0,
                    "description": "test",
                    "transportation": "公共交通",
                    "accommodation": "",
                    "attractions": [
                        {
                            "name": "景点甲",
                            "address": "重庆",
                            "location": {"longitude": 106.55, "latitude": 29.56},
                            "visit_duration": 120,
                            "description": "test",
                        },
                        {
                            "name": "景点乙",
                            "address": "重庆",
                            "location": {"longitude": 106.56, "latitude": 29.57},
                            "visit_duration": 120,
                            "description": "test",
                        },
                    ],
                    "meals": [],
                }
            ],
            "overall_suggestions": "test",
        }
    )


class Knowledge:
    def find(self, *, name, city):
        return [
            EffectiveKnowledgeClaim(
                claim_id=f"claim-{name}",
                item_id="item",
                entity_id="entity",
                entity_type="attraction",
                entity_name=name,
                city=city,
                predicate="reservation_rule",
                value="需要预约",
                evidence_text="需要预约",
                source_url=None,
                confirmed_at="2026-08-01T00:00:00+00:00",
                valid_until="2027-01-01T00:00:00+00:00",
                decision="accept",
                decision_id="decision",
            )
        ]


class Amap:
    async def lookup_poi(self, attraction, city):
        now = datetime.now(timezone.utc)
        return [
            FactCandidate(
                EvidenceSourceKind.AMAP_POI,
                AuthorityLevel.PROFESSIONAL,
                f"amap:poi:{attraction.name}",
                {"id": attraction.name, "name": attraction.name, "city": city},
                now,
            )
        ]

    async def route(self, origin, destination, *, mode, city):
        return RouteFact(1500, 900, mode)


class OfficialPages:
    async def fetch(self, url):
        text = (
            '<script type="application/ld+json">'
            '{"@type":"TouristAttraction","name":"景点甲景点乙"}'
            "</script><p>景点甲和景点乙需要预约</p>"
        )
        return OfficialPageResult(url, "text/html", text, "hash")


@pytest.mark.asyncio
async def test_pipeline_consumes_knowledge_amap_routes_and_official_evidence(tmp_path) -> None:
    database = Database(tmp_path)
    database.initialize()
    trips = TripRepository(database)
    trip_id = trips.save(plan())
    audits = AuditRepository(database)
    run, _ = audits.create_run(
        trip_id, idempotency_key="audit", request={}, config={}
    )
    job = audits.jobs.lease_next("worker", lease_seconds=60)
    assert job is not None
    pipeline = TripAuditPipeline(
        audits,
        trips,
        knowledge_repository=Knowledge(),
        amap=Amap(),
        public_search=FakePublicSearchProvider(
            [SearchHit("official", "https://official.example/poi")]
        ),
        official_pages=OfficialPages(),
    )
    await pipeline.process(job)

    detail = audits.get_detail(run["id"])
    assert detail["status"] == "completed"
    assert {item["rule_code"] for item in detail["findings"]} >= {
        "poi.city_identity",
        "poi.knowledge_context",
        "poi.reservation_requirement",
        "leg.reachability",
        "day.estimated_load",
    }
    assert {item["source_kind"] for item in detail["evidence"]} >= {
        "knowledge_claim",
        "amap_poi",
        "amap_route",
        "official_page",
    }
    load = next(
        item for item in detail["findings"] if item["rule_code"] == "day.estimated_load"
    )
    assert '"route_minutes": 15' in load["details_json"]
    assert all(
        item["requirement_status"] == "required"
        for item in detail["booking_readiness"]
    )
