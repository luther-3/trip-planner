from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from app.api.main import create_app
from app.api.dependencies import COOKIE_NAME, hash_token
from app.config import Settings
from app.models.knowledge import ExtractionResponse
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeRepository
from app.repositories.knowledge_repository import KnowledgeRepository


ORIGIN = "http://testserver"


def png_bytes() -> bytes:
    stream = BytesIO()
    Image.new("RGB", (4, 4), "red").save(stream, format="PNG")
    return stream.getvalue()


def client_for(tmp_path: Path, *, images: bool = False) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_access_password="secret",
        app_data_dir=tmp_path,
        knowledge_enable_image_upload=images,
        knowledge_worker_enabled=False,
        amap_api_key="test",
        llm_api_key="test",
        ocr_base_url="https://ocr.test/v1" if images else "",
        ocr_api_key="test-ocr-key" if images else "",
        ocr_model_id="test-ocr-model" if images else "",
    )
    return TestClient(create_app(settings))


def authenticate(client: TestClient) -> None:
    response = client.post("/api/auth/login", json={"password": "secret"}, headers={"Origin": ORIGIN})
    assert response.status_code == 200


def test_text_submission_requires_auth_and_atomically_creates_extract_job(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        assert client.post("/api/knowledge/items/text", json={"text": "资料"}, headers={"Origin": ORIGIN}).status_code == 401
        authenticate(client)
        created = client.post(
            "/api/knowledge/items/text",
            json={"text": "西湖很适合傍晚散步", "city_hint": "杭州"},
            headers={"Origin": ORIGIN},
        )
        assert created.status_code == 202
        item_id = created.json()["item_id"]
        detail = client.get(f"/api/knowledge/items/{item_id}")
        assert detail.status_code == 200
        assert detail.json()["jobs"][0]["job_type"] == "extract"
        assert "content_hash" not in detail.text


def test_image_submission_is_gated_then_streamed_without_local_path(tmp_path: Path) -> None:
    with client_for(tmp_path, images=False) as client:
        authenticate(client)
        disabled = client.post(
            "/api/knowledge/items/images", files={"files": ("../../escape.png", png_bytes(), "image/png")},
            headers={"Origin": ORIGIN},
        )
        assert disabled.status_code == 503
    enabled_dir = tmp_path / "enabled"
    with client_for(enabled_dir, images=True) as client:
        authenticate(client)
        created = client.post(
            "/api/knowledge/items/images", files={"files": ("../../escape.png", png_bytes(), "image/png")},
            headers={"Origin": ORIGIN},
        )
        assert created.status_code == 202
        detail = client.get(f"/api/knowledge/items/{created.json()['item_id']}").json()
        assert "relative_path" not in json.dumps(detail)
        asset = client.get(detail["assets"][0]["url"])
        assert asset.status_code == 200 and asset.content == png_bytes()
        assert "private" in asset.headers["cache-control"]


def test_recycle_restore_and_expired_purge(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        authenticate(client)
        item_id = client.post(
            "/api/knowledge/items/text", json={"text": "资料"}, headers={"Origin": ORIGIN}
        ).json()["item_id"]
        recycled = client.delete(f"/api/knowledge/items/{item_id}", headers={"Origin": ORIGIN})
        assert recycled.json()["status"] == "recycled"
        assert client.post(
            f"/api/knowledge/items/{item_id}/restore", headers={"Origin": ORIGIN}
        ).status_code == 200
        client.delete(f"/api/knowledge/items/{item_id}", headers={"Origin": ORIGIN})
        purged = client.app.state.knowledge_item_repository.purge_expired(
            now=datetime.now(timezone.utc) + timedelta(days=31)
        )
        assert purged == [item_id]
        assert client.get(f"/api/knowledge/items/{item_id}").status_code == 404


def test_purge_removes_orphan_entity_after_claim_cascade(tmp_path: Path) -> None:
    text = "西湖开放时间是8点"
    with client_for(tmp_path) as client:
        authenticate(client)
        item_id = client.post(
            "/api/knowledge/items/text", json={"text": text}, headers={"Origin": ORIGIN}
        ).json()["item_id"]
        value = {"entities": [{"entity_type": "attraction", "name": "西湖", "city": "杭州", "claims": [{
            "predicate": "opening_hours", "value": "8点", "evidence_text": "开放时间是8点",
            "evidence_start": 2, "evidence_end": len(text), "fact_type": "hard", "model_confidence": .99
        }]}]}

        class Model:
            provider = "fake"
            model_id = "fake-v1"

        KnowledgeRepository(client.app.state.database).persist_extraction(
            item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), Model(), "v1"
        )
        client.delete(f"/api/knowledge/items/{item_id}", headers={"Origin": ORIGIN})
        client.app.state.knowledge_item_repository.purge_expired(
            now=datetime.now(timezone.utc) + timedelta(days=31)
        )
        with client.app.state.database.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM knowledge_entities").fetchone()[0] == 0


def test_claim_decisions_are_append_only_and_latest_remains_effective(tmp_path: Path) -> None:
    text = "西湖开放时间是8点"
    with client_for(tmp_path) as client:
        authenticate(client)
        item_id = client.post(
            "/api/knowledge/items/text", json={"text": text}, headers={"Origin": ORIGIN}
        ).json()["item_id"]
        value = {
            "entities": [{
                "entity_type": "attraction", "name": "西湖", "city": "杭州",
                "claims": [{
                    "predicate": "opening_hours", "value": "8点", "evidence_text": "开放时间是8点",
                    "evidence_start": 2, "evidence_end": len(text), "fact_type": "hard",
                    "model_confidence": 0.99,
                }],
            }]
        }

        class Model:
            provider = "fake"
            model_id = "fake-v1"

        claim_id = KnowledgeRepository(client.app.state.database).persist_extraction(
            item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), Model(), "v1"
        )[0]
        review = client.get("/api/knowledge/reviews").json()["claims"]
        assert review[0]["id"] == claim_id
        for decided_value in ("8:00", "8:30"):
            response = client.post(
                f"/api/knowledge/claims/{claim_id}/decisions",
                json={"decision": "edit", "decided_value": decided_value},
                headers={"Origin": ORIGIN},
            )
            assert response.status_code == 201
        with client.app.state.database.connect() as connection:
            decisions = connection.execute(
                "SELECT decided_value_json FROM knowledge_decisions WHERE claim_id = ? ORDER BY created_at",
                (claim_id,),
            ).fetchall()
            machine_value = connection.execute(
                "SELECT value_json FROM knowledge_claims WHERE id = ?", (claim_id,)
            ).fetchone()[0]
        assert len(decisions) == 2
        assert json.loads(decisions[-1][0]) == "8:30"
        assert json.loads(machine_value) == "8点"


def test_recycled_review_claim_is_hidden_and_requires_explicit_restore(tmp_path: Path) -> None:
    text = "西湖开放时间是8点"
    value = {
        "entities": [{
            "entity_type": "attraction", "name": "西湖", "city": "杭州",
            "claims": [{
                "predicate": "opening_hours", "value": "8点", "evidence_text": "开放时间是8点",
                "evidence_start": 2, "evidence_end": len(text), "fact_type": "hard",
                "model_confidence": 0.99,
            }],
        }]
    }

    class Model:
        provider = "fake"
        model_id = "fake-v1"

    with client_for(tmp_path) as client:
        authenticate(client)
        item_id = client.post(
            "/api/knowledge/items/text", json={"text": text}, headers={"Origin": ORIGIN}
        ).json()["item_id"]
        claim_id = KnowledgeRepository(client.app.state.database).persist_extraction(
            item_id, text, ExtractionResponse.model_validate(value), json.dumps(value), Model(), "v1"
        )[0]

        assert any(claim["id"] == claim_id for claim in client.get("/api/knowledge/reviews").json()["claims"])
        assert client.delete(
            f"/api/knowledge/items/{item_id}", headers={"Origin": ORIGIN}
        ).status_code == 200
        assert client.get("/api/knowledge/reviews").json()["claims"] == []

        rejected = client.post(
            f"/api/knowledge/claims/{claim_id}/decisions", json={"decision": "accept"},
            headers={"Origin": ORIGIN},
        )
        assert rejected.status_code == 409
        with client.app.state.database.connect() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM knowledge_decisions WHERE claim_id=?", (claim_id,)
            ).fetchone()[0] == 0
            assert connection.execute(
                "SELECT status FROM knowledge_items WHERE id=?", (item_id,)
            ).fetchone()[0] == "recycled"

        restored = client.post(
            f"/api/knowledge/items/{item_id}/restore", headers={"Origin": ORIGIN}
        )
        assert restored.status_code == 200
        assert any(claim["id"] == claim_id for claim in client.get("/api/knowledge/reviews").json()["claims"])
        accepted = client.post(
            f"/api/knowledge/claims/{claim_id}/decisions", json={"decision": "accept"},
            headers={"Origin": ORIGIN},
        )
        assert accepted.status_code == 201
        assert len(EffectiveKnowledgeRepository(client.app.state.database).find(name="西湖", city="杭州")) == 1


def test_retry_only_accepts_failed_items_and_is_idempotent(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        authenticate(client)
        item_id = client.post(
            "/api/knowledge/items/text", json={"text": "资料"}, headers={"Origin": ORIGIN}
        ).json()["item_id"]
        assert client.post(
            f"/api/knowledge/items/{item_id}/retry", headers={"Origin": ORIGIN}
        ).status_code == 409
        with client.app.state.database.transaction() as connection:
            connection.execute("DELETE FROM knowledge_jobs WHERE item_id = ?", (item_id,))
            connection.execute("UPDATE knowledge_items SET status = 'failed' WHERE id = ?", (item_id,))
        first = client.post(f"/api/knowledge/items/{item_id}/retry", headers={"Origin": ORIGIN})
        second = client.post(f"/api/knowledge/items/{item_id}/retry", headers={"Origin": ORIGIN})
        assert first.status_code == second.status_code == 202
        assert first.json()["created"] is True
        assert second.json() == {"job_id": first.json()["job_id"], "created": False}
