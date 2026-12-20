import json
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

import pytest

from app.repositories.hotel_list_repository import HotelListError, HotelListRepository
from app.services.hotel_list_merge import merge_thin_observations
from app.storage.image_storage import ImageUpload
from test_hotel_list_storage import png, setup


def _saved_thin_batch(tmp_path: Path):
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session",
        [ImageUpload(png(1080, 300), "image/png")],
        context=context,
        source_platform="ctrip",
        captured_at=datetime.now(timezone.utc),
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            (json.dumps({"thin_flow_compat": True}),),
        )
        connection.execute(
            "UPDATE jobs SET status='succeeded' WHERE target_id=?", (batch_id,)
        )
        slice_row = connection.execute(
            "SELECT id FROM hotel_list_slices WHERE batch_id=?", (batch_id,)
        ).fetchone()
        slice_id = slice_row["id"]
        connection.execute(
            "UPDATE hotel_list_slices SET status='succeeded' WHERE id=?", (slice_id,)
        )
        ocr = "山\n城酒店 680元\n江景酒店 720元\n江畔酒店 730元"
        raw = json.dumps(
            {
                "cards": [
                    {
                        "hotel_name": name,
                        "card_order": index,
                        "completeness": "complete",
                        "evidence_spans": {
                            "hotel_name": {
                                "start": 0,
                                "end": 0,
                                "exact_text": "",
                            }
                        },
                    }
                    for index, name in enumerate(("山城酒店", "江景酒店", "江畔酒店"))
                ]
            },
            ensure_ascii=False,
        )
        connection.execute(
            """INSERT INTO hotel_list_artifacts(
                       id,batch_id,slice_id,kind,version,content_text,
                       provider,model_id,prompt_version,source_hash,created_at)
                VALUES('saved-ocr',?,?, 'ocr_text',1,?,'saved','saved','v1','h','now')""",
            (batch_id, slice_id, ocr),
        )
        connection.execute(
            """INSERT INTO hotel_list_artifacts(
                       id,batch_id,slice_id,kind,version,content_text,
                       provider,model_id,prompt_version,source_hash,created_at)
                VALUES('saved-extraction',?,?, 'card_extraction_json',1,?,'saved','saved','v1','h','now')""",
            (batch_id, slice_id, raw),
        )
        existing_payload = {
            "hotel_name": "山城酒店",
            "visible_start_price_minor": None,
            "rating_text": None,
            "review_count": None,
            "distance_text": None,
            "visible_tags": [],
            "opening_signal_text": None,
            "low_stock_text": None,
            "card_order": 0,
            "completeness": "complete",
        }
        existing_hash = sha256(
            json.dumps(existing_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        connection.execute(
            """INSERT INTO hotel_list_card_observations(
                       id,batch_id,slice_id,artifact_id,card_order,data_json,
                       evidence_json,completeness,observation_hash,created_at)
                VALUES('existing-observation',?,?,?,0,?,?, 'complete',?,'now')""",
            (
                batch_id,
                slice_id,
                "saved-extraction",
                json.dumps(existing_payload, ensure_ascii=False, sort_keys=True),
                json.dumps({"hotel_name": {"start": 0, "end": 4, "exact_text": "山城酒店"}}, ensure_ascii=False),
                existing_hash,
            ),
        )
        connection.execute(
            """INSERT INTO hotel_list_candidates(
                       id,batch_id,logical_key,version,data_json,
                       source_observation_ids_json,merge_reason_codes_json,
                       resolution_status,status,created_at)
                VALUES('old-candidate',?,?,1,?,'[]','["single_observation"]',
                       'unresolved','issue','now')""",
            (batch_id, "旧酒店:0", json.dumps({"hotel_name": "旧酒店"}, ensure_ascii=False)),
        )
    return database, repository, batch_id


def test_replay_saved_thin_artifacts_is_append_only_and_idempotent(tmp_path) -> None:
    database, repository, batch_id = _saved_thin_batch(tmp_path)
    names_before, _ = repository.thin_names(batch_id)
    with database.connect() as connection:
        before_artifacts = connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=?", (batch_id,)
        ).fetchone()[0]
        before_issues = connection.execute(
            "SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=?", (batch_id,)
        ).fetchone()[0]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_list_batches SET status='review_required',name_confirmation_hash='old',enrichment_digest='old' WHERE id=?",
            (batch_id,),
        )

    first = repository.replay_thin_saved_artifacts(batch_id)
    assert first["before_observation_count"] == 1
    assert first["after_observation_count"] == 3
    assert first["before_name_count"] == len(names_before) == 1
    assert first["after_name_count"] == 3
    assert first["reused"] is False
    names_after, _ = repository.thin_names(batch_id)
    assert [item["name"] for item in names_after] == ["山城酒店", "江景酒店", "江畔酒店"]
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_artifacts WHERE batch_id=?", (batch_id,)
        ).fetchone()[0] == before_artifacts
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_issues WHERE batch_id=?", (batch_id,)
        ).fetchone()[0] == before_issues
        assert connection.execute(
            "SELECT status FROM hotel_list_candidates WHERE id='old-candidate'"
        ).fetchone()[0] == "issue"
        assert connection.execute(
            """SELECT status FROM hotel_list_candidates
                 WHERE batch_id=? AND logical_key='旧酒店:0'
                 ORDER BY version DESC LIMIT 1""",
            (batch_id,),
        ).fetchone()[0] == "excluded"
        batch = connection.execute(
            "SELECT status,name_confirmation_hash,enrichment_digest,enrichment_job_id FROM hotel_list_batches WHERE id=?",
            (batch_id,),
        ).fetchone()
        assert tuple(batch) == ("review_required", None, None, None)
        candidate_versions = connection.execute(
            "SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=?", (batch_id,)
        ).fetchone()[0]

    second = repository.replay_thin_saved_artifacts(batch_id)
    assert second["reused"] is True
    assert second["before_observation_count"] == second["after_observation_count"] == 3
    assert second["before_name_count"] == second["after_name_count"] == 3
    with database.connect() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_card_observations WHERE batch_id=?", (batch_id,)
        ).fetchone()[0] == 3
        assert connection.execute(
            "SELECT COUNT(*) FROM hotel_list_candidates WHERE batch_id=?", (batch_id,)
        ).fetchone()[0] == candidate_versions


def test_thin_merge_uses_saved_repository_observations_and_deduplicates_cross_slice(tmp_path) -> None:
    database, _storage, repository, context = setup(tmp_path)
    batch_id = repository.create_images(
        "session", [ImageUpload(png(1080, 3000), "image/png")], context=context,
        source_platform="meituan", captured_at=datetime.now(timezone.utc),
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            (json.dumps({"thin_flow_compat": True}),),
        )
        slices = connection.execute(
            "SELECT id,sequence_no FROM hotel_list_slices WHERE batch_id=? ORDER BY sequence_no",
            (batch_id,),
        ).fetchall()
        assert len(slices) >= 2
        for index, slice_row in enumerate(slices[:2]):
            artifact_id = f"saved-extraction-{index}"
            connection.execute(
                """INSERT INTO hotel_list_artifacts(
                           id,batch_id,slice_id,kind,version,content_text,provider,model_id,prompt_version,source_hash,created_at)
                    VALUES(?,?,?,'card_extraction_json',1,'{}','saved','saved','v2',?,'now')""",
                (artifact_id, batch_id, slice_row["id"], f"hash-{index}"),
            )
            payload = {
                "hotel_name": "维也纳酒店（解放碑店）" if index == 0 else "维也纳酒店 解放碑店",
                "visible_start_price_minor": 68000,
                "rating_text": "4.8分",
                "review_count": 120,
                "distance_text": None,
                "visible_tags": [],
                "opening_signal_text": None,
                "low_stock_text": None,
                "card_order": 0,
            }
            observation_hash = sha256(
                json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            connection.execute(
                """INSERT INTO hotel_list_card_observations(
                           id,batch_id,slice_id,artifact_id,card_order,data_json,evidence_json,completeness,observation_hash,created_at)
                    VALUES(?,?,?,?,0,?,'{}','complete',?,'now')""",
                (f"saved-observation-{index}", batch_id, slice_row["id"], artifact_id,
                 json.dumps(payload, ensure_ascii=False, sort_keys=True), observation_hash),
            )

    observations = repository.observations_for_merge(batch_id)
    assert [row["slice_id"] for row in observations] == [row["id"] for row in slices[:2]]
    projected = merge_thin_observations(observations)
    assert len(projected.candidates) == 1
    assert projected.candidates[0]["source_observation_ids"] == ["saved-observation-0", "saved-observation-1"]

    # The processing worker chooses the thin merge explicitly, while the
    # lower-level save method persists that already selected result unchanged.
    worker_result = repository.merge_for_batch(batch_id)
    assert worker_result == projected
    repository.save_merge_result(batch_id, worker_result)
    names, _digest = repository.thin_names(batch_id)
    assert [item["name"] for item in names] == ["维也纳酒店(解放碑店)"]


def test_replay_collapses_exact_names_from_nonadjacent_slices() -> None:
    candidates = [
        {
            "logical_key": "山城酒店:0",
            "data": {"hotel_name": "山城酒店", "distance_text": None},
            "source_observation_ids": ["first"],
            "merge_reason_codes": ["single_observation"],
            "first_seen_order": 0,
            "status": "issue",
        },
        {
            "logical_key": "山城酒店:3",
            "data": {"hotel_name": "山 城酒店", "distance_text": "距地铁300米"},
            "source_observation_ids": ["second"],
            "merge_reason_codes": ["single_observation"],
            "first_seen_order": 3,
            "status": "usable",
        },
    ]

    result = HotelListRepository._deduplicate_thin_replay_candidates(candidates)

    assert len(result) == 1
    assert result[0]["logical_key"] == "山城酒店:0"
    assert result[0]["data"]["distance_text"] == "距地铁300米"
    assert result[0]["source_observation_ids"] == ["first", "second"]
    assert "thin_exact_name_deduplicated" in result[0]["merge_reason_codes"]
    assert result[0]["status"] == "usable"


def test_replay_rejects_active_processing_job_and_manual_name_edit(tmp_path) -> None:
    database, repository, batch_id = _saved_thin_batch(tmp_path)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='queued' WHERE target_id=? AND job_type='hotel_list_process'",
            (batch_id,),
        )
    with pytest.raises(HotelListError) as active:
        repository.replay_thin_saved_artifacts(batch_id)
    assert active.value.code == "hotel_list_replay_active_job"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE jobs SET status='succeeded' WHERE target_id=?", (batch_id,)
        )
        connection.execute(
            """INSERT INTO hotel_list_candidates(
                       id,batch_id,logical_key,version,data_json,
                       source_observation_ids_json,merge_reason_codes_json,
                       resolution_status,status,created_at)
                VALUES('manual-edit',?,?,1,?,'[]','["thin_user_name_edit"]',
                       'unresolved','usable','now')""",
            (batch_id, "manual:0", json.dumps({"hotel_name": "用户酒店"}, ensure_ascii=False)),
        )
    with pytest.raises(HotelListError) as manual:
        repository.replay_thin_saved_artifacts(batch_id)
    assert manual.value.code == "hotel_list_replay_user_edit"
