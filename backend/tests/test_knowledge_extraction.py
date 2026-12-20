import json
import logging
from pathlib import Path

import httpx
import pytest

from app.adapters.extraction.knowledge_extractor import ExtractionError, KnowledgeExtractor
from app.adapters.extraction.openai_compatible import OpenAIExtractionModel
from app.db import Database
from app.models.knowledge import ExtractionResponse, FactType
from app.repositories.knowledge_item_repository import KnowledgeItemRepository
from app.repositories.knowledge_repository import KnowledgeRepository
from app.services.publication_policy import PublicationInput, decide_publication
from app.storage.knowledge_storage import KnowledgeStorage


class FakeModel:
    provider = "fake"
    model_id = "fixture-v1"

    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.calls = 0

    async def complete(self, _prompt: str) -> str:
        self.calls += 1
        return self.outputs.pop(0)


@pytest.mark.asyncio
async def test_openai_adapter_disables_thinking_bounds_output_and_logs_usage(caplog) -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"entities":[]}'}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                    "completion_tokens_details": {"reasoning_tokens": 0},
                },
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    model = OpenAIExtractionModel(
        base_url="https://model.invalid/v1",
        api_key="secret",
        model_id="structured-model",
        timeout=10,
        max_output_tokens=4096,
        thinking_mode="disabled",
        client=client,
    )
    with caplog.at_level(logging.INFO):
        result = await model.complete("extract")
    await client.aclose()

    assert result == '{"entities":[]}'
    assert seen["thinking"] == {"type": "disabled"}
    assert seen["max_tokens"] == 4096
    assert "total_tokens=120" in caplog.text
    assert "secret" not in caplog.text


def payload(
    text: str, *, predicate: str = "recommendation_reason", fact_type: str = "soft",
    confidence: float = 0.99, evidence: str = "很适合傍晚散步", city: str | None = "杭州",
) -> dict:
    start = text.find(evidence)
    return {
        "entities": [{
            "entity_type": "attraction", "name": "西湖", "city": city,
            "claims": [{
                "predicate": predicate, "value": evidence, "evidence_text": evidence,
                "evidence_start": start, "evidence_end": start + len(evidence),
                "fact_type": fact_type, "model_confidence": confidence,
            }],
        }]
    }


def setup_item(tmp_path: Path, text: str) -> tuple[Database, str, KnowledgeRepository]:
    database = Database(tmp_path)
    database.initialize()
    storage = KnowledgeStorage(
        tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000
    )
    item_id = KnowledgeItemRepository(database, storage).create_text(text).item_id
    return database, item_id, KnowledgeRepository(database)


@pytest.mark.asyncio
async def test_extractor_repairs_once_and_never_loops() -> None:
    text = "西湖很适合傍晚散步"
    model = FakeModel(["not-json", json.dumps(payload(text), ensure_ascii=False)])
    result, _ = await KnowledgeExtractor(model).extract(text)
    assert result.entities[0].name == "西湖"
    assert model.calls == 2
    broken = FakeModel(["bad", "still-bad", json.dumps(payload(text), ensure_ascii=False)])
    with pytest.raises(ExtractionError, match="数据契约"):
        await KnowledgeExtractor(broken).extract(text)
    assert broken.calls == 2


@pytest.mark.asyncio
async def test_repair_prompt_repeats_schema_and_predicate_whitelist() -> None:
    text = "西湖很适合傍晚散步"

    class InspectingModel(FakeModel):
        prompts: list[str]

        def __init__(self) -> None:
            super().__init__(["not-json", json.dumps(payload(text), ensure_ascii=False)])
            self.prompts = []

        async def complete(self, prompt: str) -> str:
            self.prompts.append(prompt)
            return await super().complete(prompt)

    model = InspectingModel()
    await KnowledgeExtractor(model).extract(text)
    assert "ENTITY_PREDICATES" in model.prompts[0]
    assert '"restaurant":' in model.prompts[0]
    assert "transport_suggestion" in model.prompts[0]
    assert "餐厅定位" in model.prompts[0]
    assert "路线参照" in model.prompts[0]
    assert "如果去X" in model.prompts[0]
    assert "先逛X再去饭店" in model.prompts[0]
    assert "明确推荐游览、打卡或体验" in model.prompts[0]
    assert "JSON_SCHEMA" in model.prompts[1]
    assert "ENTITY_PREDICATES" in model.prompts[1]
    assert "recommendation_reason" in model.prompts[1]
    assert "description 不是合法谓词" in model.prompts[1]
    assert "餐厅定位" in model.prompts[1]
    assert "明确推荐游览、打卡或体验" in model.prompts[1]


def test_publication_policy_does_not_trust_confidence_alone() -> None:
    base = dict(entity_deterministic=True, has_conflict=False, model_confidence=0.99)
    assert decide_publication(PublicationInput(evidence_valid=False, fact_type=FactType.SOFT, **base)).reason == "evidence_invalid"
    assert decide_publication(PublicationInput(evidence_valid=True, fact_type=FactType.HARD, **base)).reason == "hard_fact_requires_review"
    assert decide_publication(PublicationInput(evidence_valid=True, fact_type=FactType.SOFT, **base)).status.value == "published"


def test_persisted_claim_is_traceable_to_exact_source_slice(tmp_path: Path) -> None:
    text = "西湖很适合傍晚散步"
    database, item_id, repository = setup_item(tmp_path, text)
    model = FakeModel([])
    claim_ids = repository.persist_extraction(
        item_id, text, ExtractionResponse.model_validate(payload(text)),
        json.dumps(payload(text), ensure_ascii=False), model, "v1",
    )
    with database.connect() as connection:
        row = connection.execute(
            """SELECT c.*, a.content_text FROM knowledge_claims c
               JOIN knowledge_artifacts a ON a.id = c.artifact_id WHERE c.id = ?""",
            (claim_ids[0],),
        ).fetchone()
    assert row["policy_status"] == "published"
    assert row["content_text"][row["evidence_start"]:row["evidence_end"]] == row["evidence_text"]


def test_forced_ocr_fallback_review_overrides_publishable_soft_claim(tmp_path: Path) -> None:
    text = "西湖很适合傍晚散步"
    database, item_id, repository = setup_item(tmp_path, text)
    claim_id = repository.persist_extraction(
        item_id,
        text,
        ExtractionResponse.model_validate(payload(text)),
        json.dumps(payload(text), ensure_ascii=False),
        FakeModel([]),
        "v1",
        forced_review_reason="ocr_fallback",
    )[0]
    with database.connect() as connection:
        claim = connection.execute(
            "SELECT policy_status,review_reason,model_confidence FROM knowledge_claims WHERE id=?",
            (claim_id,),
        ).fetchone()
    assert claim["model_confidence"] == 0.99
    assert (claim["policy_status"], claim["review_reason"]) == (
        "review_required",
        "ocr_fallback",
    )


def test_unique_evidence_is_relocated_before_persistence(tmp_path: Path) -> None:
    text = "prefix unique evidence suffix"
    database, item_id, repository = setup_item(tmp_path, text)
    value = payload(text, evidence="unique evidence", city="Hangzhou")
    value["entities"][0]["claims"][0].update(evidence_start=0, evidence_end=1)
    claim_id = repository.persist_extraction(
        item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), FakeModel([]), "v1"
    )[0]
    with database.connect() as connection:
        row = connection.execute(
            "SELECT evidence_start,evidence_end,policy_status FROM knowledge_claims WHERE id=?",
            (claim_id,),
        ).fetchone()
    assert text[row["evidence_start"]:row["evidence_end"]] == "unique evidence"
    assert row["policy_status"] == "published"


def test_ambiguous_evidence_is_not_guessed_or_exposed(tmp_path: Path) -> None:
    text = "repeat then repeat"
    database, item_id, repository = setup_item(tmp_path, text)
    value = payload(text, evidence="repeat", city="Hangzhou")
    value["entities"][0]["claims"][0].update(evidence_start=6, evidence_end=7)
    repository.persist_extraction(
        item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), FakeModel([]), "v1"
    )
    with database.connect() as connection:
        row = connection.execute("SELECT policy_status,review_reason FROM knowledge_claims").fetchone()
    assert (row["policy_status"], row["review_reason"]) == ("review_required", "evidence_invalid")


def test_repeated_evidence_uses_unique_nearby_proposed_position(tmp_path: Path) -> None:
    text = "repeat then repeat"
    database, item_id, repository = setup_item(tmp_path, text)
    value = payload(text, evidence="repeat", city="Hangzhou")
    value["entities"][0]["claims"][0].update(evidence_start=11, evidence_end=12)
    claim_id = repository.persist_extraction(
        item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), FakeModel([]), "v1"
    )[0]
    with database.connect() as connection:
        row = connection.execute(
            "SELECT evidence_start,evidence_end,policy_status FROM knowledge_claims WHERE id=?",
            (claim_id,),
        ).fetchone()
    assert (row["evidence_start"], row["evidence_end"]) == (12, 18)
    assert row["policy_status"] == "published"


def test_legacy_evidence_repair_preserves_human_decisions(tmp_path: Path) -> None:
    text = "prefix unique evidence suffix"
    database, item_id, repository = setup_item(tmp_path, text)
    value = payload(text, evidence="unique evidence", city="Hangzhou")
    claim_id = repository.persist_extraction(
        item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), FakeModel([]), "v1"
    )[0]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE knowledge_claims SET evidence_start=0,evidence_end=1 WHERE id=?", (claim_id,)
        )
        connection.execute(
            "INSERT INTO knowledge_decisions(id,claim_id,decision,decided_value_json,reason,actor,created_at) VALUES('decision',?,'accept',NULL,NULL,'local','2026-01-01T00:00:00+00:00')",
            (claim_id,),
        )
    assert repository.repair_evidence_offsets() == {
        "exact": 0, "relocated": 1, "ambiguous": 0, "missing": 0
    }
    repository.repair_evidence_offsets(apply=True)
    with database.connect() as connection:
        claim = connection.execute("SELECT * FROM knowledge_claims WHERE id=?", (claim_id,)).fetchone()
        decisions = connection.execute("SELECT COUNT(*) FROM knowledge_decisions WHERE claim_id=?", (claim_id,)).fetchone()[0]
    assert text[claim["evidence_start"]:claim["evidence_end"]] == "unique evidence"
    assert decisions == 1


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"evidence_text": "不存在的证据", "evidence_start": 0, "evidence_end": 6}, "evidence_invalid"),
        ({"predicate": "opening_hours", "fact_type": "hard"}, "hard_fact_requires_review"),
    ],
)
def test_invalid_evidence_and_hard_fact_require_review(tmp_path: Path, change: dict, reason: str) -> None:
    text = "西湖很适合傍晚散步"
    database, item_id, repository = setup_item(tmp_path, text)
    value = payload(text)
    value["entities"][0]["claims"][0].update(change)
    if change.get("predicate") == "opening_hours":
        value["entities"][0]["claims"][0]["value"] = "8:00-18:00"
    repository.persist_extraction(
        item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), FakeModel([]), "v1"
    )
    with database.connect() as connection:
        row = connection.execute("SELECT policy_status, review_reason FROM knowledge_claims").fetchone()
    assert (row["policy_status"], row["review_reason"]) == ("review_required", reason)


def test_same_name_different_city_does_not_merge(tmp_path: Path) -> None:
    database, first_id, repository = setup_item(tmp_path, "西湖很适合傍晚散步")
    first = payload("西湖很适合傍晚散步", city="杭州")
    repository.persist_extraction(first_id, "西湖很适合傍晚散步", ExtractionResponse.model_validate(first), json.dumps(first), FakeModel([]), "v1")
    storage = KnowledgeStorage(tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000)
    second_id = KnowledgeItemRepository(database, storage).create_text("西湖很适合傍晚散步").item_id
    second = payload("西湖很适合傍晚散步", city="惠州")
    repository.persist_extraction(second_id, "西湖很适合傍晚散步", ExtractionResponse.model_validate(second), json.dumps(second), FakeModel([]), "v1")
    with database.connect() as connection:
        rows = connection.execute("SELECT city FROM knowledge_entities ORDER BY city").fetchall()
    assert [row["city"] for row in rows] == ["惠州", "杭州"]


def test_conflicting_soft_claim_and_ambiguous_entity_require_review(tmp_path: Path) -> None:
    text = "西湖很适合傍晚散步"
    database, first_id, repository = setup_item(tmp_path, text)
    first = payload(text)
    repository.persist_extraction(
        first_id, text, ExtractionResponse.model_validate(first), json.dumps(first), FakeModel([]), "v1"
    )
    storage = KnowledgeStorage(tmp_path, max_bytes=1000, max_count=4, max_pixels=1000, quota_bytes=10000)
    second_text = "西湖更适合清晨散步"
    second_id = KnowledgeItemRepository(database, storage).create_text(second_text).item_id
    second = payload(second_text, evidence="更适合清晨散步")
    repository.persist_extraction(
        second_id, second_text, ExtractionResponse.model_validate(second), json.dumps(second), FakeModel([]), "v1"
    )
    third_text = "某家餐厅很适合傍晚散步"
    third_id = KnowledgeItemRepository(database, storage).create_text(third_text).item_id
    ambiguous = payload(third_text, city=None)
    ambiguous["entities"][0]["name"] = "某家景点"
    repository.persist_extraction(
        third_id, third_text, ExtractionResponse.model_validate(ambiguous), json.dumps(ambiguous), FakeModel([]), "v1"
    )
    with database.connect() as connection:
        reasons = {
            row["review_reason"] for row in connection.execute(
                "SELECT review_reason FROM knowledge_claims WHERE review_reason IS NOT NULL"
            )
        }
    assert reasons == {"active_claim_conflict", "entity_ambiguous"}
