from pathlib import Path
import json

from app.db import Database
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeRepository


def seed_claim(database: Database, *, policy: str = "published", decision: str | None = None, value: object = "安静"):
    with database.transaction() as connection:
        connection.execute("INSERT INTO knowledge_items(id,input_type,content_hash,status,created_at,updated_at) VALUES('item','text','hash','published','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')")
        connection.execute("INSERT INTO knowledge_entities(id,entity_type,canonical_name,normalized_name,city,status,created_at,updated_at) VALUES('entity','restaurant','测试店','测试店','杭州','active','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')")
        connection.execute("INSERT INTO knowledge_artifacts(id,item_id,kind,content_text,provider,model_id,prompt_version,input_hash,version,created_at) VALUES('artifact','item','normalized_text','安静','local','none','v1','hash',1,'2026-01-01T00:00:00+00:00')")
        connection.execute("INSERT INTO knowledge_claims(id,entity_id,item_id,artifact_id,predicate,value_json,evidence_text,evidence_start,evidence_end,fact_type,policy_status,machine_version,created_at) VALUES('claim','entity','item','artifact','atmosphere',?,'安静',0,2,'soft',?,1,'2026-01-01T00:00:00+00:00')", (json.dumps(value, ensure_ascii=False), policy))
        if decision:
            connection.execute("INSERT INTO knowledge_decisions(id,claim_id,decision,decided_value_json,actor,created_at) VALUES('decision','claim',?,?,'local','2026-01-02T00:00:00+00:00')", (decision, json.dumps(value, ensure_ascii=False) if decision == "edit" else None))


def test_only_published_and_accepted_claims_are_projected(tmp_path: Path):
    db = Database(tmp_path); db.initialize(); seed_claim(db)
    result = EffectiveKnowledgeRepository(db).find(name="测试 店", city="杭州")
    assert len(result) == 1 and result[0].value == "安静"


def test_rejected_or_unresolved_claim_is_not_projected(tmp_path: Path):
    db = Database(tmp_path); db.initialize(); seed_claim(db, policy="review_required", decision="reject")
    assert EffectiveKnowledgeRepository(db).find(name="测试店", city="杭州") == []
