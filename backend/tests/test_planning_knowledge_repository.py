"""Batch 2 input projection and schema 21 provenance contracts."""

from pathlib import Path
import json
import sqlite3
import uuid

import pytest

from app import db as db_module
from app.db import Database, LATEST_SCHEMA_VERSION
from app.models.planning import PlanningKnowledgeRef, PlanningKnowledgeSnapshot
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeRepository
from app.repositories.planning_repository import PlanningRunRepository
from app.repositories.trip_repository import TripRepository
from app.models.planning import PlanningRunStatus
from app.models.schemas import Attraction, DayPlan, Location, TripPlan, TripRequest


def _seed_claim(
    database: Database,
    *,
    item_id: str,
    entity_id: str,
    claim_id: str,
    entity_type: str = "attraction",
    name: str = "解放碑",
    city: str = "重庆",
    predicate: str = "recommendation_reason",
    value: object = "夜景值得看",
    evidence: str = "夜景值得看",
    policy: str = "published",
    item_status: str = "published",
    decision: str | None = None,
    decided_value: object | None = None,
    evidence_text: str | None = None,
) -> None:
    evidence_text = evidence if evidence_text is None else evidence_text
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO knowledge_items(id,input_type,content_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (item_id, "text", f"hash-{item_id}", item_status, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO knowledge_entities(id,entity_type,canonical_name,normalized_name,city,status,created_at,updated_at) VALUES(?,?,?,?,?,'active',?,?)",
            (entity_id, entity_type, name, name.casefold(), city, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO knowledge_artifacts(id,item_id,kind,content_text,provider,model_id,prompt_version,input_hash,version,created_at) VALUES(?,?, 'normalized_text', ?, 'local','none','v1',?,1,?)",
            (f"artifact-{item_id}", item_id, evidence, f"hash-{item_id}", "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            """INSERT INTO knowledge_claims(
                id,entity_id,item_id,artifact_id,predicate,value_json,evidence_text,
                evidence_start,evidence_end,fact_type,policy_status,machine_version,created_at
            ) VALUES(?,?,?,?,?,?,?,0,?,'soft',?,1,?)""",
            (
                claim_id, entity_id, item_id, f"artifact-{item_id}", predicate,
                json.dumps(value, ensure_ascii=False), evidence_text,
                len(evidence), policy, "2026-01-01T00:00:00+00:00",
            ),
        )
        if decision:
            connection.execute(
                "INSERT INTO knowledge_decisions(id,claim_id,decision,decided_value_json,actor,created_at) VALUES(?,?,?,?, 'local','2026-01-02T00:00:00+00:00')",
                (
                    f"decision-{claim_id}", claim_id, decision,
                    json.dumps(decided_value, ensure_ascii=False) if decision == "edit" else None,
                ),
            )


def test_effective_city_type_listing_honors_manual_decisions_and_evidence_gate(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    _seed_claim(database, item_id="published", entity_id="e-published", claim_id="c-published")
    _seed_claim(
        database, item_id="accepted", entity_id="e-accepted", claim_id="c-accepted",
        name="洪崖洞", decision="accept",
    )
    _seed_claim(
        database, item_id="edited", entity_id="e-edited", claim_id="c-edited",
        name="磁器口", decision="edit", value="旧值", decided_value="人工改值",
    )
    _seed_claim(
        database, item_id="rejected", entity_id="e-rejected", claim_id="c-rejected",
        name="拒绝景点", policy="review_required", decision="reject",
    )
    _seed_claim(
        database, item_id="recycled", entity_id="e-recycled", claim_id="c-recycled",
        name="回收景点", item_status="recycled",
    )
    _seed_claim(
        database, item_id="misaligned", entity_id="e-misaligned", claim_id="c-misaligned",
        name="错位景点", evidence="真实证据", evidence_text="错误证据",
    )
    _seed_claim(
        database, item_id="restaurant", entity_id="e-restaurant", claim_id="c-restaurant",
        entity_type="restaurant", name="火锅店", predicate="atmosphere", value="热闹",
        evidence="热闹",
    )

    repository = EffectiveKnowledgeRepository(database)
    claims = repository.list_effective_claims(city="重庆", entity_type="attraction", limit=20)
    assert {claim.claim_id for claim in claims} == {"c-published", "c-accepted", "c-edited"}
    assert next(claim for claim in claims if claim.claim_id == "c-edited").value == "人工改值"
    assert all(claim.entity_type == "attraction" for claim in claims)

    entities = repository.list_effective_entities(city="重庆", entity_type="attraction", limit=2)
    assert len(entities) == 2
    assert all(entity.claims for entity in entities)
    assert repository.list_effective_claims(city="上海", entity_type="attraction") == []


def test_effective_listing_is_bounded_and_restaurant_projection_stays_grouped(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    for index in range(8):
        _seed_claim(
            database,
            item_id=f"item-{index}", entity_id=f"entity-{index}", claim_id=f"claim-{index}",
            entity_type="restaurant", name=f"餐厅{index}", predicate="atmosphere", value="安静",
            evidence="安静",
        )
    repository = EffectiveKnowledgeRepository(database)
    assert len(repository.list_effective_claims(city="重庆", entity_type="restaurant", limit=3)) == 3
    assert len(repository.list_effective_entities(city="重庆", entity_type="restaurant", limit=4)) == 4
    assert len(repository.list_effective_restaurants(city="重庆", limit=4)) == 4
    with pytest.raises(ValueError):
        repository.list_effective_claims(city="重庆", entity_type="restaurant", limit=0)
    with pytest.raises(ValueError):
        repository.list_effective_claims(city="重庆", entity_type="hotel", limit=3)


def test_planning_knowledge_snapshot_and_refs_are_readable(tmp_path: Path) -> None:
    database = Database(tmp_path)
    database.initialize()
    runs = PlanningRunRepository(database)
    request = TripRequest(
        city="重庆", start_date="2026-09-01", end_date="2026-09-01", travel_days=1,
        transportation="公共交通", accommodation="经济型酒店",
    )
    run = runs.start(request, call_budget=2)
    snapshot = PlanningKnowledgeSnapshot(
        city="重庆", context={"attraction_recommendations": [{"name": "解放碑"}]},
        considered_claim_ids=("claim-1",),
    )
    runs.record_knowledge_snapshot(run.id, snapshot)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE planning_runs SET status='success' WHERE id=?", (run.id,)
        )
    ref = PlanningKnowledgeRef(
        claim_id="claim-1", entity_type="attraction", entity_id="entity-1",
        entity_name="解放碑", predicate="recommendation_reason", evidence_text="夜景",
        source_url="https://example.com", target_pointer="/days/0/attractions/0",
    )
    runs.record_used_refs(run.id, [ref])
    loaded = runs.get(run.id)
    assert loaded is not None
    assert loaded.knowledge is not None
    assert loaded.knowledge.considered_claim_ids == ("claim-1",)
    assert loaded.knowledge.used_refs[0].target_pointer == "/days/0/attractions/0"


def test_migration_20_to_21_preserves_legacy_trip_and_old_rows(tmp_path: Path) -> None:
    database = Database(tmp_path)
    original_migrations = db_module.MIGRATIONS
    original_latest = db_module.LATEST_SCHEMA_VERSION
    trip_id, version_id = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        db_module.MIGRATIONS = original_migrations[:20]
        db_module.LATEST_SCHEMA_VERSION = 20
        database.initialize()
        payload = json.dumps(
            TripPlan(
                city="重庆", start_date="2026-09-01", end_date="2026-09-01",
                days=[DayPlan(
                    date="2026-09-01", day_index=0, description="", transportation="公共交通",
                    accommodation="经济型酒店", attractions=[Attraction(
                        name="解放碑", address="", location=Location(longitude=106.5, latitude=29.5),
                        visit_duration=60, description="",
                    )], meals=[],
                )], overall_suggestions="",
            ).model_dump(mode="json"), ensure_ascii=False,
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES(?,?, 'now','now',1,'重庆','2026-09-01','2026-09-01',?)",
                (trip_id, version_id, payload),
            )
            connection.execute(
                "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at,generation_source,planning_run_id) VALUES(?,?,1,NULL,1,'hash','重庆','2026-09-01','2026-09-01',?,'now','legacy',NULL)",
                (version_id, trip_id, payload),
            )
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
        database.initialize()
        with database.connect() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == LATEST_SCHEMA_VERSION
            row = connection.execute(
                "SELECT generation_source,planning_run_id FROM trip_versions WHERE id=?", (version_id,)
            ).fetchone()
            assert tuple(row) == ("legacy", None)
            assert connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM planning_runs").fetchone()[0] == 0
    finally:
        db_module.MIGRATIONS = original_migrations
        db_module.LATEST_SCHEMA_VERSION = original_latest
