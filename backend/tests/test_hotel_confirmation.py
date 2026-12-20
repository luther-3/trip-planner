from datetime import datetime, timezone
import json

import pytest

from app.models.hotels import HotelArtifactKind
from app.repositories.hotel_import_repository import HotelImportError
from app.repositories.hotel_property_repository import HotelPropertyRepository

from test_hotel_extraction import offer_payload
from test_hotel_imports import SOURCE, setup_repository


def prepare_import(tmp_path, *, max_budget: int | None = None):
    database, repository = setup_repository(tmp_path)
    if max_budget is not None:
        with database.transaction() as connection:
            context = json.loads(
                connection.execute(
                    "SELECT context_json FROM hotel_search_sessions WHERE id='session'"
                ).fetchone()[0]
            )
            context["max_total_price_minor"] = max_budget
            connection.execute(
                "UPDATE hotel_search_sessions SET context_json=? WHERE id='session'",
                (json.dumps(context),),
            )
    created = repository.create_text(
        "session",
        SOURCE,
        purpose="main",
        source_platform="ctrip",
        captured_at=datetime.now(timezone.utc),
    )
    drafts = []
    for index in range(3):
        draft = offer_payload(f"酒店{index}")
        draft["hotel_name"] = f"酒店{index}"
        draft["source_offer_ref"] = f"source-{index}"
        drafts.append(draft)
    artifact_id = repository.append_artifact(
        created.import_id,
        kind=HotelArtifactKind.EXTRACTION_JSON,
        content_text=json.dumps({"offers": drafts}, ensure_ascii=False),
        provider="fake",
        model_id="fake-v1",
        prompt_version="v1",
        source_hash="source-hash",
    )
    with database.transaction() as connection:
        for index in range(3):
            connection.execute(
                "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES (?,?,?,'resolved','now','now')",
                (f"property-{index}", "杭州", f"酒店{index}"),
            )
            connection.execute(
                "INSERT INTO hotel_property_source_ids(id,provider,source_property_id,property_id,created_at) VALUES (?,?,?,?, 'now')",
                (f"mapping-{index}", "ctrip", f"source-{index}", f"property-{index}"),
            )
    return database, repository, created.import_id, artifact_id


def confirmed_offer(index: int, scope: str, price: int = 50000) -> dict:
    return {
        "draft_index": index,
        "include": True,
        "hotel_name": f"酒店{index}",
        "address": "杭州市测试路",
        "displayed_price_minor": price,
        "price_scope": scope,
        "tax_status": "unknown",
        "availability": "available",
        "source_offer_ref": f"source-{index}",
    }


def test_batch_confirmation_normalizes_all_price_scopes_and_is_idempotent(tmp_path) -> None:
    database, repository, import_id, artifact_id = prepare_import(tmp_path)
    offers = [
        confirmed_offer(0, "per_room_per_night", 50000),
        confirmed_offer(1, "all_rooms_per_night", 60000),
        confirmed_offer(2, "stay_total_all_rooms", 70000),
    ]
    result = repository.confirm(
        import_id,
        expected_artifact_id=artifact_id,
        offers=offers,
        idempotency_key_hash="idem",
    )
    replay = repository.confirm(
        import_id,
        expected_artifact_id=artifact_id,
        offers=offers,
        idempotency_key_hash="idem",
    )
    assert replay.reused is True
    assert replay.snapshot_ids == result.snapshot_ids
    with database.connect() as connection:
        rows = connection.execute(
            "SELECT normalized_total_price_minor,tax_status FROM hotel_offer_snapshots ORDER BY normalized_total_price_minor"
        ).fetchall()
    assert [row[0] for row in rows] == [70000, 100000, 120000]
    assert {row[1] for row in rows} == {"unknown"}


def test_confirmation_is_atomic_and_checks_latest_artifact(tmp_path) -> None:
    database, repository, import_id, artifact_id = prepare_import(tmp_path)
    offers = [
        confirmed_offer(0, "stay_total_all_rooms"),
        confirmed_offer(1, "invalid_scope"),
    ]
    with pytest.raises(HotelImportError, match="口径"):
        repository.confirm(
            import_id,
            expected_artifact_id=artifact_id,
            offers=offers,
            idempotency_key_hash="bad-batch",
        )
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_offer_snapshots").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM hotel_import_confirmations").fetchone()[0] == 0
    with pytest.raises(HotelImportError) as error:
        repository.confirm(
            import_id,
            expected_artifact_id="stale-artifact",
            offers=[confirmed_offer(0, "stay_total_all_rooms")],
            idempotency_key_hash="stale",
        )
    assert error.value.code == "hotel_artifact_conflict"


def test_unresolved_property_is_reviewed_and_budget_is_only_prechecked(tmp_path) -> None:
    database, repository, import_id, artifact_id = prepare_import(
        tmp_path, max_budget=60000
    )
    offer = confirmed_offer(0, "stay_total_all_rooms", 70000)
    unresolved = confirmed_offer(1, "stay_total_all_rooms", 50000)
    unresolved["source_offer_ref"] = "not-mapped"
    result = repository.confirm(
        import_id,
        expected_artifact_id=artifact_id,
        offers=[offer, unresolved, {**confirmed_offer(2, "stay_total_all_rooms"), "include": False}],
        idempotency_key_hash="review-and-budget",
    )
    assert result.budget_exceeded == [0]
    assert result.review_required == [1]
    assert result.excluded == [2]
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_offer_snapshots").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM hotel_review_issues").fetchone()[0] == 1


def test_unresolved_import_review_can_be_resolved_and_reconfirmed(tmp_path) -> None:
    database, repository, import_id, artifact_id = prepare_import(tmp_path)
    offer = confirmed_offer(0, "stay_total_all_rooms")
    offer["source_offer_ref"] = "new-source"
    first = repository.confirm(
        import_id,
        expected_artifact_id=artifact_id,
        offers=[offer],
        idempotency_key_hash="first-review",
    )
    assert first.review_required == [0] and first.snapshot_ids == []
    with database.connect() as connection:
        issue = connection.execute(
            "SELECT * FROM hotel_review_issues WHERE status='open'"
        ).fetchone()
        imported = connection.execute(
            "SELECT status FROM hotel_imports WHERE id=?", (import_id,)
        ).fetchone()
    assert issue["target_kind"] == "hotel_property"
    assert imported["status"] == "review_required"
    HotelPropertyRepository(database).resolve_property(
        issue["target_id"],
        expected_issue_id=issue["id"],
        expected_updated_at=issue["updated_at"],
        provider="ctrip",
        source_property_id="new-source",
        longitude=120.1,
        latitude=30.2,
    )
    second = repository.confirm(
        import_id,
        expected_artifact_id=artifact_id,
        offers=[offer],
        idempotency_key_hash="after-review",
    )
    assert len(second.snapshot_ids) == 1 and second.review_required == []
    with database.connect() as connection:
        assert connection.execute(
            "SELECT status FROM hotel_imports WHERE id=?", (import_id,)
        ).fetchone()[0] == "confirmed"


def test_confirmation_enforces_forty_offer_boundary(tmp_path) -> None:
    _, repository, import_id, artifact_id = prepare_import(tmp_path)
    forty = [
        {
            "draft_index": index % 3,
            "include": False,
            "availability": "unavailable",
        }
        for index in range(40)
    ]
    # Duplicate draft indices are independently invalid even within the count boundary.
    with pytest.raises(HotelImportError, match="索引"):
        repository.confirm(
            import_id,
            expected_artifact_id=artifact_id,
            offers=forty,
            idempotency_key_hash="forty",
        )
    with pytest.raises(HotelImportError) as error:
        repository.confirm(
            import_id,
            expected_artifact_id=artifact_id,
            offers=forty + [forty[0]],
            idempotency_key_hash="forty-one",
        )
    assert error.value.code == "hotel_offer_limit_exceeded"
