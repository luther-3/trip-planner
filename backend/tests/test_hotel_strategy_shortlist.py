from datetime import datetime, timezone
from hashlib import sha256
import json

import pytest

from app.adapters.hotel.amap import HotelAmapError
from app.db import Database
from app.models.hotel_lists import HotelListQueryContext
from app.models.hotel_lists import HotelShortlistReason
from app.models.hotels import TransportPreference
from app.repositories.hotel_list_repository import HotelListError
from app.repositories.hotel_property_repository import EffectiveHotelEvidence
from app.repositories.hotel_shortlist_repository import HotelShortlistRepository
from app.services.hotel_list_merge import merge_observations
from app.services.hotel_list_shortlist import HotelListShortlistPipeline
from app.storage.image_storage import ImageUpload

from test_hotel_list_storage import png, setup


def _strategy_batch(tmp_path, strategy: str):
    database, _storage, lists, context = setup(tmp_path)
    area_id = f"area-{strategy}"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_search_sessions SET config_snapshot=? WHERE id='session'",
            ('{"thin_flow_compat":true}',),
        )
        connection.execute(
            "INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'derived','accepted',?,?,?)",
            (area_id, "session", "main", "策略区域", 106.58, 29.56, 1500,
             json.dumps({"strategy_kind": strategy}), "now", "now"),
        )
    strategy_context = context.model_copy(update={
        "accepted_area_ids": [area_id],
        "strategy_kind": strategy,
        "strategy_area_id": area_id,
    })
    result = lists.create_thin_images(
        "session", [ImageUpload(png(), "image/png")], context=strategy_context,
        source_platform="ctrip", captured_at=datetime.now(timezone.utc),
        idempotency_key=f"strategy-upload-{strategy}",
    )
    return database, lists, result.batch_id, strategy_context, area_id


async def _build_explicit_ranking_batch(tmp_path, area_strategy: str, ranking_preference: str, rows, facts):
    database, lists, batch_id, context, area_id = _strategy_batch(tmp_path, area_strategy)
    _add_candidates(database, lists, batch_id, rows)
    with database.transaction() as connection:
        connection.executemany(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",
            [(f"property-{index}", name) for index, (name, _price) in enumerate(rows)],
        )
        stored_context = json.loads(connection.execute(
            "SELECT query_context_json FROM hotel_list_batches WHERE id=?", (batch_id,),
        ).fetchone()[0])
        stored_context["ranking_preference"] = ranking_preference
        serialized_context = json.dumps(stored_context, ensure_ascii=False, sort_keys=True)
        connection.execute(
            "UPDATE hotel_list_batches SET query_context_json=?,query_context_hash=? WHERE id=?",
            (serialized_context, sha256(serialized_context.encode("utf-8")).hexdigest(), batch_id),
        )
    mapping = {name: f"property-{index}" for index, (name, _price) in enumerate(rows)}
    mapping["facts"] = facts
    provider = StrategyProvider(mapping)
    pipeline = HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), provider, max_external_calls=100,
    )
    pipeline._brand_evidence = lambda _property_id: EffectiveHotelEvidence(
        "brand_id", "unknown", None, None, [],
    )
    digest = lists.thin_names(batch_id)[1]
    lists.confirm_thin_names(batch_id, expected_digest=digest)
    shortlist_id = await pipeline.build_thin(batch_id)
    return database, lists, provider, batch_id, shortlist_id, context, area_id


def _add_candidates(database, lists, batch_id: str, rows: list[tuple[str, int | None]]):
    ids = {}
    for index, (name, price) in enumerate(rows):
        merged = merge_observations([{
            "id": f"observation-{index}",
            "data": {"hotel_name": name, "first_seen_order": index, "visible_start_price_minor": price},
            "asset_sequence": 0, "slice_sequence": 0, "card_order": index,
            "global_order": index, "overlap_related": False, "completeness": "complete",
        }])
        ids[name] = lists.save_merge_result(batch_id, merged)[0]
    return ids


class StrategyProvider:
    def __init__(self, mapping):
        self.mapping = mapping
        self.resolve_calls = []
        self.prescreen_calls = []

    async def resolve(self, name, _context):
        self.resolve_calls.append(name)
        return [self.mapping[name]]

    async def prescreen(self, property_id, _context):
        self.prescreen_calls.append(property_id)
        facts = self.mapping["facts"][property_id]
        return {
            "total_commute_seconds": facts["total"],
            "worst_day_seconds": facts["worst"],
            "transfer_count": facts["transfers"],
            "metro_walk_meters": 500,
            "route_complete": True,
            "source_refs": ["fake"],
        }


async def _build_strategy(tmp_path, strategy: str, rows, facts, new_property=None):
    database, lists, batch_id, _context, _area_id = _strategy_batch(tmp_path, strategy)
    _add_candidates(database, lists, batch_id, rows)
    with database.transaction() as connection:
        connection.executemany(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES(?, '重庆', ?, 'resolved','now','now')",
            [(property_id, name) for name, property_id in (
                (item[0], f"property-{index}") for index, item in enumerate(rows)
            )],
        )
    mapping = {name: f"property-{index}" for index, (name, _price) in enumerate(rows)}
    mapping["facts"] = facts
    provider = StrategyProvider(mapping)
    pipeline = HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), provider, max_external_calls=100,
    )
    if new_property:
        pipeline._opening_evidence = lambda property_id: EffectiveHotelEvidence(
            "opening_date", "confirmed" if property_id == new_property else "unknown",
            "2025" if property_id == new_property else None,
            "year" if property_id == new_property else None,
            [],
        )
    pipeline._brand_evidence = lambda _property_id: EffectiveHotelEvidence(
        "brand_id", "unknown", None, None, [],
    )
    digest = lists.thin_names(batch_id)[1]
    lists.confirm_thin_names(batch_id, expected_digest=digest)
    shortlist_id = await pipeline.build_thin(batch_id)
    return database, lists, provider, batch_id, shortlist_id


@pytest.mark.asyncio
async def test_strategy_kind_is_bound_from_accepted_area_to_batch_and_version(tmp_path):
    rows = [("酒店甲", 10000), ("酒店乙", 9000), ("酒店丙", 8000)]
    facts = {
        f"property-{index}": {"total": (index + 1) * 100, "worst": (index + 1) * 100, "transfers": index}
        for index in range(len(rows))
    }
    database, lists, _provider, batch_id, shortlist_id = await _build_strategy(
        tmp_path, "value_potential", rows, facts,
    )
    with database.connect() as connection:
        batch = connection.execute(
            "SELECT strategy_kind,strategy_area_id,query_context_json FROM hotel_list_batches WHERE id=?",
            (batch_id,),
        ).fetchone()
        version = connection.execute(
            "SELECT strategy_kind,config_snapshot FROM hotel_shortlist_versions WHERE id=?",
            (shortlist_id,),
        ).fetchone()
    context = json.loads(batch["query_context_json"])
    config = json.loads(version["config_snapshot"])
    assert tuple(batch[:2]) == ("value_potential", "area-value_potential")
    assert context["strategy_kind"] == version["strategy_kind"] == "value_potential"
    assert context["strategy_area_id"] == config["strategy_area_id"] == "area-value_potential"
    assert config["input_names_digest"] == lists.thin_names(batch_id)[1]


@pytest.mark.asyncio
async def test_value_strategy_uses_verified_new_then_price_then_ota_order(tmp_path):
    rows = [("旧近店", 15000), ("普通便宜店", 5000), ("新开酒店", 18000), ("未报价", None)]
    facts = {
        "property-0": {"total": 100, "worst": 100, "transfers": 0},
        "property-1": {"total": 900, "worst": 900, "transfers": 3},
        "property-2": {"total": 1200, "worst": 1200, "transfers": 4},
        "property-3": {"total": 50, "worst": 50, "transfers": 0},
    }
    database, _lists, _provider, _batch_id, shortlist_id = await _build_strategy(
        tmp_path, "value_potential", rows, facts, new_property="property-2",
    )
    entries = HotelShortlistRepository(database).version_detail(shortlist_id)["entries"]
    assert [entry["candidate_summary"]["hotel_name"] for entry in entries] == [
        "新开酒店", "普通便宜店", "旧近店", "未报价",
    ]
    assert entries[0]["reason_codes_json"] == json.dumps([HotelShortlistReason.VISIBLE_OPENING_SIGNAL.value])


@pytest.mark.asyncio
async def test_new_balanced_ranking_is_independent_from_value_area_role_and_persists_truth(tmp_path):
    rows = [("低价但不均衡", 5000), ("最稳均衡", 9000), ("总通勤最短", 15000)]
    facts = {
        "property-0": {"total": 700, "worst": 800, "transfers": 2},
        "property-1": {"total": 400, "worst": 200, "transfers": 0},
        "property-2": {"total": 100, "worst": 300, "transfers": 1},
    }
    database, _lists, _provider, batch_id, shortlist_id, _context, area_id = await _build_explicit_ranking_batch(
        tmp_path, "value_potential", "balanced", rows, facts,
    )
    with database.connect() as connection:
        batch = connection.execute(
            "SELECT strategy_kind,strategy_area_id,query_context_json FROM hotel_list_batches WHERE id=?",
            (batch_id,),
        ).fetchone()
        version = connection.execute(
            "SELECT strategy_kind,config_snapshot FROM hotel_shortlist_versions WHERE id=?",
            (shortlist_id,),
        ).fetchone()
    context = json.loads(batch["query_context_json"])
    config = json.loads(version["config_snapshot"])
    detail = HotelShortlistRepository(database).version_detail(shortlist_id)
    assert [entry["candidate_summary"]["hotel_name"] for entry in detail["entries"]] == [
        "最稳均衡", "总通勤最短", "低价但不均衡",
    ]
    assert tuple(batch[:2]) == ("value_potential", area_id)
    assert context["strategy_kind"] == config["strategy_kind"] == version["strategy_kind"] == "value_potential"
    assert context["strategy_area_id"] == config["strategy_area_id"] == area_id
    assert config["ranking_preference"] == detail["ranking_preference"] == "balanced"
    assert detail["strategy_area_id"] == area_id
    assert json.loads(detail["entries"][0]["reason_codes_json"]) == [HotelShortlistReason.COMMUTE_CORE.value]


@pytest.mark.asyncio
async def test_explicit_low_price_ranking_is_independent_from_balanced_area_role(tmp_path):
    rows = [("低价酒店", 5000), ("中价酒店", 9000), ("通勤最短酒店", 15000)]
    facts = {
        "property-0": {"total": 700, "worst": 800, "transfers": 2},
        "property-1": {"total": 400, "worst": 200, "transfers": 0},
        "property-2": {"total": 100, "worst": 300, "transfers": 1},
    }
    database, _lists, _provider, _batch_id, shortlist_id, _context, area_id = await _build_explicit_ranking_batch(
        tmp_path, "balanced", "value_potential", rows, facts,
    )
    detail = HotelShortlistRepository(database).version_detail(shortlist_id)
    assert detail["strategy_kind"] == "balanced"
    assert detail["strategy_area_id"] == area_id
    assert detail["ranking_preference"] == "value_potential"
    assert [entry["candidate_summary"]["hotel_name"] for entry in detail["entries"]] == [
        "低价酒店", "中价酒店", "通勤最短酒店",
    ]
    assert json.loads(detail["entries"][0]["reason_codes_json"]) == [
        HotelShortlistReason.VISIBLE_PRICE_ADVANTAGE.value,
    ]


def test_new_value_preference_conflicts_with_balanced_default_replay(tmp_path):
    database, _storage, lists, context = setup(tmp_path)
    captured_at = datetime(2026, 9, 1, 10, tzinfo=timezone.utc)
    upload = [ImageUpload(png(), "image/png")]
    value_context = context.model_copy(update={"ranking_preference": "value_potential"})
    balanced_context = context.model_copy(update={"ranking_preference": "balanced"})
    lists.create_thin_images(
        "session", upload, context=value_context, source_platform="ctrip",
        captured_at=captured_at, idempotency_key="ranking-preference-idem-key",
    )
    with pytest.raises(HotelListError) as conflict:
        lists.create_thin_images(
            "session", upload, context=balanced_context, source_platform="ctrip",
            captured_at=captured_at, idempotency_key="ranking-preference-idem-key",
        )
    assert conflict.value.code == "hotel_list_upload_conflict"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM hotel_list_batches").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_central_and_balanced_strategies_have_distinct_stable_order(tmp_path):
    rows = [("通勤短但最差", 10000), ("均衡最稳", 9000), ("换乘少", 8000)]
    facts = {
        "property-0": {"total": 100, "worst": 500, "transfers": 0},
        "property-1": {"total": 250, "worst": 120, "transfers": 2},
        "property-2": {"total": 300, "worst": 120, "transfers": 0},
    }
    central_db, _lists, _provider, _batch, central_shortlist = await _build_strategy(
        tmp_path / "central", "central_convenience", rows, facts,
    )
    balanced_db, _lists, _provider, _batch, balanced_shortlist = await _build_strategy(
        tmp_path / "balanced", "balanced", rows, facts,
    )
    central_entries = HotelShortlistRepository(central_db).version_detail(central_shortlist)["entries"]
    balanced_entries = HotelShortlistRepository(balanced_db).version_detail(balanced_shortlist)["entries"]
    assert [item["candidate_summary"]["hotel_name"] for item in central_entries] == [
        "通勤短但最差", "均衡最稳", "换乘少",
    ]
    assert [item["candidate_summary"]["hotel_name"] for item in balanced_entries] == [
        "换乘少", "均衡最稳", "通勤短但最差",
    ]


@pytest.mark.asyncio
async def test_strategy_pointer_change_cannot_publish_old_worker_result(tmp_path):
    database, lists, batch_id, _context, _area_id = _strategy_batch(tmp_path, "value_potential")
    _add_candidates(database, lists, batch_id, [("酒店甲", 10000)])
    digest = lists.thin_names(batch_id)[1]
    lists.confirm_thin_names(batch_id, expected_digest=digest)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE hotel_list_batches SET strategy_kind='central_convenience' WHERE id=?",
            (batch_id,),
        )
    pipeline = HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), StrategyProvider({"facts": {}}),
    )
    with pytest.raises(HotelListError) as error:
        await pipeline.build_thin(batch_id)
    assert error.value.code == "hotel_strategy_context_stale"


@pytest.mark.asyncio
async def test_missing_required_route_metrics_are_visible_as_route_incomplete(tmp_path):
    database, lists, batch_id, _context, _area_id = _strategy_batch(tmp_path, "central_convenience")
    _add_candidates(database, lists, batch_id, [("缺路线酒店", 10000)])
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_properties(id,city,canonical_name,resolution_status,created_at,updated_at) VALUES('missing-route-property','重庆','缺路线酒店','resolved','now','now')"
        )
    digest = lists.thin_names(batch_id)[1]
    lists.confirm_thin_names(batch_id, expected_digest=digest)

    class MissingRouteProvider:
        async def resolve(self, _name, _context):
            return ["missing-route-property"]

        async def prescreen(self, _property_id, _context):
            return {"route_complete": True, "metro_walk_meters": 500, "source_refs": ["fake"]}

    result = await HotelListShortlistPipeline(
        lists, HotelShortlistRepository(database), MissingRouteProvider(), max_external_calls=20,
    ).build_thin(batch_id)
    assert result is None
    with database.connect() as connection:
        failure = connection.execute(
            "SELECT failure_message FROM hotel_list_batches WHERE id=?", (batch_id,)
        ).fetchone()[0]
    funnel = json.loads(failure)["funnel"]
    assert funnel["route_rejected"] == 1 and funnel["reason_counts"]["route_incomplete"] == 1


def test_strategy_context_rejects_area_or_kind_mismatch(tmp_path):
    database, _storage, lists, context = setup(tmp_path)
    area_id = "area-balanced"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hotel_recommended_areas(id,session_id,purpose,name,center_longitude,center_latitude,radius_meters,source_kind,selection_status,metrics_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'derived','accepted',?,?,?)",
            (area_id, "session", "main", "均衡区域", 106.58, 29.56, 1500,
             json.dumps({"strategy_kind": "balanced"}), "now", "now"),
        )
    mismatched = context.model_copy(update={
        "accepted_area_ids": [area_id], "strategy_kind": "central_convenience", "strategy_area_id": area_id,
    })
    with pytest.raises(HotelListError) as error:
        lists.create_thin_images(
            "session", [ImageUpload(png(), "image/png")], context=mismatched,
            source_platform="ctrip", captured_at=datetime.now(timezone.utc),
            idempotency_key="strategy-mismatch",
        )
    assert error.value.code == "hotel_strategy_context_invalid"
