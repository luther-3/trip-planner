from contextlib import closing
from datetime import datetime, timedelta, timezone
import json

from app.adapters.readiness.ticket import TicketReadinessProducer
from app.db import Database
from app.models.ticket import (
    RealNameStatus,
    ReleaseRuleKind,
    TicketReleaseRule,
    TicketRequirement,
    TicketRuleCandidate,
)
from app.repositories.ticket_evidence_repository import TicketEvidenceBundle
from app.repositories.ticket_repository import TicketRepository
from app.services.readiness_policy import ReadinessPolicy
from app.services.ticket_pipeline import TicketResearchPipeline


def _future_ticket_database(tmp_path):
    database = Database(tmp_path)
    database.initialize()
    plan = {
        "city": "北京",
        "start_date": "2026-11-01",
        "end_date": "2026-11-01",
        "days": [{
            "date": "2026-11-01",
            "day_index": 0,
            "description": "测试行程",
            "transportation": "公共交通",
            "accommodation": "测试住宿",
            "attractions": [{"name": "故宫", "address": "北京"}],
        }],
    }
    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO trips(
                id,current_version_id,created_at,updated_at,schema_version,
                city,start_date,end_date,plan_json
            ) VALUES('trip','version','now','now',1,'北京','2026-11-01','2026-11-01',?)""",
            (json.dumps(plan, ensure_ascii=False),),
        )
        connection.execute(
            """INSERT INTO trip_versions(
                id,trip_id,version_no,plan_schema_version,plan_hash,city,
                start_date,end_date,plan_json,created_at
            ) VALUES('version','trip',1,1,'future-plan-hash','北京',
                     '2026-11-01','2026-11-01',?,'now')""",
            (json.dumps(plan, ensure_ascii=False),),
        )
    return database, plan


def test_ticket_evidence_query_survives_ticket_item_and_readiness_projection(tmp_path):
    database, plan = _future_ticket_database(tmp_path)
    repository = TicketRepository(database)
    run, _ = repository.create_run(
        "trip", idempotency_key="ticket-business-query", request={}
    )
    now = datetime.now(timezone.utc)
    valid_until = (now + timedelta(days=7)).isoformat()
    raw_url = (
        "https://museum.example/reserve?scenicId=42&date=2026-11-01"
        "&slot=10%3A00&slot=11%3A00&token=private&%74oken=encoded-private"
        "&utm_source=campaign#booking"
    )
    expected_url = (
        "https://museum.example/reserve?scenicId=42&date=2026-11-01"
        "&slot=10%3A00&slot=11%3A00"
    )

    class Evidence:
        def get_plan_and_run(self, run_id):
            return plan, {"id": run_id, "audit_run_id": None}

        def collect(self, **_kwargs):
            return TicketEvidenceBundle(({
                "source_kind": "official",
                "authority": "official",
                "source_ref": "official-reservation-page",
                "source_url": raw_url,
                "title": "故宫预约",
                "excerpt": "故宫需提前预约购票",
                "fact": {"requirement": "required", "reservation_type": "ticket_purchase"},
                "captured_at": now.isoformat(),
                "valid_until": valid_until,
                "content_hash": "fresh-evidence",
                "is_stale": False,
            },), (), "confirmed")

    class Extractor:
        model = object()
        last_call_count = 0

        def extract(self, _source_text, *, target_pointer, target_label):
            self.last_call_count = 1
            return TicketRuleCandidate(
                target_pointer=target_pointer,
                target_label=target_label,
                requirement=TicketRequirement.PAID_TICKET,
                real_name_status=RealNameStatus.UNKNOWN,
                release_rule=TicketReleaseRule(kind=ReleaseRuleKind.NONE),
                rule_text="故宫需提前预约购票",
                evidence_spans={"target_label": "故宫"},
            )

    result = TicketResearchPipeline(
        repository, evidence_repository=Evidence(), extractor=Extractor()
    ).run(run["id"])
    detail = repository.get_detail(run["id"])
    item = detail["items"][0]
    assert result["status"] == "ready"
    assert item["status"] == "confirmed"
    assert item["official_url"] == expected_url
    assert item["evidence"][0]["source_url"] == expected_url

    with closing(database.connect()) as connection:
        proposals, issues = TicketReadinessProducer().produce(
            connection,
            {
                "trip_id": "trip",
                "trip_version_id": "version",
                "plan_hash": "future-plan-hash",
            },
        )
    assert not issues
    assert len(proposals) == 1
    assert proposals[0]["trusted_url"] == expected_url
    accepted, rejected = ReadinessPolicy.dedupe_sort(
        proposals, trip_version_id="version"
    )
    assert not rejected
    assert len(accepted) == 1
    assert accepted[0]["trusted_url"] == expected_url
