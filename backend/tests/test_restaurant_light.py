import json
from types import SimpleNamespace

from app.adapters.restaurant.amap import RestaurantAmapProvider
from app.api.routes.trip import _enqueue_default_restaurant_run
from app.db import Database
from app.models.jobs import JobTargetKind, JobType
from app.models.schemas import Attraction, DayPlan, Hotel, Location, TripPlan
from app.repositories.job_repository import JobRepository
from app.repositories.restaurant_repository import RestaurantRepository
from app.repositories.trip_repository import TripRepository
from app.services.hotel_itinerary_finalizer import build_attraction_tokens, validate_and_rebuild
from app.services.restaurant_research import RestaurantResearchPipeline


def _plan(day_count: int = 1) -> TripPlan:
    point = Location(longitude=106.5, latitude=29.5)
    days = []
    for index in range(day_count):
        attraction = Attraction(
            name=f"景点{index + 1}", address="地址", location=point,
            visit_duration=60, description="说明",
        )
        days.append(DayPlan(
            date=f"2026-09-{index + 1:02d}", day_index=index, description="行程",
            transportation="公共交通", accommodation="酒店", attractions=[attraction],
        ))
    return TripPlan(
        city="重庆", start_date="2026-09-01", end_date=f"2026-09-{day_count:02d}",
        days=days,
        overall_suggestions="建议",
    )


def _seed_knowledge(
    db: Database, names: tuple[str, ...] = ("知识店",),
    *, predicate: str = "recommendation_reason",
) -> None:
    with db.transaction() as connection:
        for index, name in enumerate(names):
            item = f"item-{index}"
            entity = f"entity-{index}"
            artifact = f"artifact-{index}"
            claim = f"claim-{index}"
            text = f"推荐{name}" if predicate == "recommendation_reason" else f"资料提到{name}的位置"
            connection.execute(
                "INSERT INTO knowledge_items(id,input_type,content_hash,status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                (item, "text", item, "published", "2026-01-01", "2026-01-01"),
            )
            connection.execute(
                "INSERT INTO knowledge_entities(id,entity_type,canonical_name,normalized_name,city,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (entity, "restaurant", name, name, "重庆", "active", "2026-01-01", "2026-01-01"),
            )
            connection.execute(
                "INSERT INTO knowledge_artifacts(id,item_id,kind,content_text,provider,model_id,prompt_version,input_hash,version,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (artifact, item, "normalized_text", text, "local", "none", "v1", item, 1, "2026-01-01"),
            )
            connection.execute(
                "INSERT INTO knowledge_claims(id,entity_id,item_id,artifact_id,predicate,value_json,evidence_text,evidence_start,evidence_end,fact_type,policy_status,machine_version,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim, entity, item, artifact, predicate, json.dumps("本地推荐", ensure_ascii=False), text, 0, len(text), "soft", "published", 1, "2026-01-01"),
            )


class _Service:
    is_configured = True

    def search_poi(self, keywords, city, citylimit=True):
        from app.models.schemas import POIInfo

        if keywords.startswith("知识"):
            return [POIInfo(
                id=f"poi-{keywords}", name=keywords, type="050000", address="重庆景点附近",
                location=Location(longitude=106.5, latitude=29.5),
            )]
        return [
            POIInfo(id="poi-a", name=f"{keywords}（解放碑店）", type="050000", address="解放碑",
                    location=Location(longitude=106.5, latitude=29.5)),
            POIInfo(id="poi-b", name=f"{keywords}（观音桥店）", type="050000", address="观音桥",
                    location=Location(longitude=106.51, latitude=29.51)),
        ]


class _Model:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0
        self.last_prompt = ""

    def complete(self, prompt):
        self.calls += 1
        self.last_prompt = prompt
        return json.dumps(self.payload, ensure_ascii=False)


def _light_run(tmp_path, *, model=None, day_count=1, knowledge_names=("知识店",), service=None, provider_budget=20, knowledge_predicate="recommendation_reason", plan=None):
    db = Database(tmp_path)
    db.initialize()
    trips = TripRepository(db)
    trip_id = trips.save(plan or _plan(day_count))
    with db.connect() as connection:
        version = connection.execute("SELECT * FROM trip_versions WHERE trip_id=?", (trip_id,)).fetchone()
    _seed_knowledge(db, knowledge_names, predicate=knowledge_predicate)
    repository = RestaurantRepository(db)
    run_id, _ = repository.create_run(
        trip_id=trip_id, trip_version_id=version["id"], trip_version_no=version["version_no"],
        plan_hash=version["plan_hash"], config={"mode": "meal_options_v1"},
        provider_budget={"max_external_calls": provider_budget}, idempotency_key="light-test",
    )
    jobs = JobRepository(db)
    job_id, _ = jobs.enqueue(JobTargetKind.RESTAURANT_RUN, run_id, JobType.RESTAURANT_RESEARCH, max_attempts=1)
    job = jobs.lease_next("light-test", lease_seconds=60)
    assert job and job.id == job_id
    RestaurantResearchPipeline(
        repository, trips, RestaurantAmapProvider(service or _Service()),
        max_external_calls=provider_budget, extraction_model=model,
    ).run(job)
    return db, repository.get_run(run_id)


def test_light_worker_uses_slot_llm_and_merges_knowledge(tmp_path):
    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "知识火锅", "cuisine_type": "火锅", "area_label": "十八梯", "reason": "知识命中"},
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "模型江湖菜", "cuisine_type": "江湖菜", "area_label": "解放碑", "reason": "补足"},
        {"day_pointer": "/days/0", "meal_segment": "dinner", "display_name": "知识小面", "cuisine_type": "重庆小面", "area_label": "较场口", "reason": "知识命中"},
        {"day_pointer": "/days/0", "meal_segment": "dinner", "display_name": "模型烧烤", "cuisine_type": "烧烤", "area_label": "观音桥", "reason": "补足"},
    ]})
    db, result = _light_run(
        tmp_path, model=model, knowledge_names=("知识火锅", "知识小面"),
    )
    assert result["summary"]["mode"] == "meal_options_v1"
    assert model.calls == 1
    for segment in ("lunch", "dinner"):
        options = [item for item in result["meal_options"] if item["meal_segment"] == segment]
        assert len(options) == 2
        assert {item["source_kind"] for item in options} == {"local_knowledge", "llm"}
        assert len({item["cuisine_type"] for item in options}) == len(options)
        assert all(item["area_label"] != "区域待确认" for item in options)
    assert any(item["verification_status"] == "brand_area" for item in result["meal_options"])
    assert result["summary"]["knowledge_used"] == 2
    assert result["summary"]["poi_calls"] <= 20


def test_light_worker_does_not_replicate_three_knowledge_names_across_six_slots(tmp_path):
    options = []
    for day in range(3):
        for meal, suffix in (("lunch", "午"), ("dinner", "晚")):
            for index in range(2):
                options.append({
                    "day_pointer": f"/days/{day}", "meal_segment": meal,
                    "display_name": f"模型{day}{suffix}{index}",
                    "cuisine_type": f"类型{day}{suffix}{index}",
                    "area_label": f"第{day + 1}天景点区", "reason": "模型补足",
                })
    _, result = _light_run(
        tmp_path, day_count=3, model=_Model({"options": options}),
        knowledge_names=("知识火锅", "知识小面", "知识烧烤"),
    )
    selected = result["meal_options"]
    assert len(selected) == 12
    assert len({item["display_name"] for item in selected}) == 12
    assert all(item["source_kind"] == "llm" for item in selected)
    assert all(item["verification_status"] == "brand_area" for item in selected)
    assert all(count == 2 for count in result["summary"]["meal_option_counts"].values())


def test_light_worker_drops_unverified_concrete_names(tmp_path):
    class MissingPOI(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            if keywords == "坏店":
                return []
            return super().search_poi(keywords, city, citylimit)

    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "知识店", "cuisine_type": "本地菜", "area_label": "景点区", "reason": "知识"},
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "坏店", "cuisine_type": "烧烤", "area_label": "景点区", "reason": "补足"},
        {"day_pointer": "/days/0", "meal_segment": "dinner", "display_name": "坏店", "cuisine_type": "烧烤", "area_label": "景点区", "reason": "补足"},
    ]})
    _, result = _light_run(tmp_path, model=model, service=MissingPOI())
    assert all(item["display_name"] != "坏店" for item in result["meal_options"])
    assert all(item["verification_status"] != "unverified" for item in result["meal_options"])
    assert result["status"] == "partial"


def test_local_knowledge_name_mismatch_stays_soft_without_poi_identity(tmp_path):
    class DifferentCanonicalName(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            from app.models.schemas import POIInfo

            if keywords == "好又来酸辣粉(好吃街店)":
                return [POIInfo(
                    id="amap-bayilu", name="好又来(八一路总店)",
                    type="餐饮服务;中餐厅", address="八一路183号",
                    location=Location(longitude=106.5775, latitude=29.5557),
                )]
            return super().search_poi(keywords, city, citylimit)

    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "好又来酸辣粉(好吃街店)", "cuisine_type": "酸辣粉", "area_label": "解放碑", "reason": "本地资料"},
    ]})
    _, result = _light_run(
        tmp_path, model=model, knowledge_names=("好又来酸辣粉(好吃街店)",),
        service=DifferentCanonicalName(),
    )
    item = next(option for option in result["meal_options"] if option["display_name"] == "好又来酸辣粉(好吃街店)")
    assert item["source_kind"] == "local_knowledge"
    assert item["verification_status"] == "unverified"
    assert item["amap_poi_id"] is None and item["address"] is None
    assert item["area_label"] == "区域待确认"  # LLM-only area is not evidence.
    assert any("具体门店" in risk for risk in item["risks"])
    assert result["summary"]["knowledge_soft_kept"] == 1
    assert result["summary"]["verified_candidates"] == 0


def test_drinks_and_dishes_do_not_occupy_lunch_options(tmp_path):
    class ColdDrinkPOI(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            from app.models.schemas import POIInfo

            if keywords == "李若桃":
                return [POIInfo(
                    id="yogurt-poi", name="李若桃·手作酸奶铺", type="餐饮服务;冷饮店",
                    address="八一路", location=Location(longitude=106.5, latitude=29.5),
                )]
            return super().search_poi(keywords, city, citylimit)

    names = ("李若桃", "三样子-芋泥啵啵鲜奶麻薯", "知识火锅")
    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": name,
         "cuisine_type": "本地特色", "area_label": "解放碑", "reason": "本地资料"}
        for name in names
    ]})
    _, result = _light_run(tmp_path, model=model, knowledge_names=names, service=ColdDrinkPOI())
    assert {item["display_name"] for item in result["meal_options"]} == {"知识火锅"}


def test_llm_name_mismatch_remains_unpublished(tmp_path):
    class DifferentCanonicalName(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            from app.models.schemas import POIInfo

            if keywords == "模型解放碑店":
                return [POIInfo(
                    id="other-branch", name="模型观音桥店", type="餐饮服务;中餐厅",
                    address="观音桥", location=Location(longitude=106.5, latitude=29.5),
                )]
            return super().search_poi(keywords, city, citylimit)

    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "模型解放碑店", "cuisine_type": "火锅", "area_label": "解放碑", "reason": "模型补充"},
    ]})
    _, result = _light_run(tmp_path, model=model, knowledge_names=(), service=DifferentCanonicalName())
    assert not result["meal_options"]
    assert result["summary"]["unverified_dropped"] == 1


def test_prompt_does_not_force_a_new_name_when_knowledge_is_sufficient(tmp_path):
    model = _Model({"options": []})
    _light_run(tmp_path, model=model, knowledge_names=("知识火锅", "知识小面"))
    assert "每个有知识命中的餐次最多选1个知识候选" not in model.last_prompt
    assert "至少1个新的具体餐厅名称" not in model.last_prompt
    assert "优先使用 KNOWLEDGE_CANDIDATES" in model.last_prompt


def test_prompt_receives_unified_trip_hotel_and_dinner_return_direction(tmp_path):
    base = _plan()
    hotel = Hotel(
        name="统一住宿酒店", address="重庆某处",
        location=Location(longitude=106.56, latitude=29.5),
    )
    attractions = [
        base.days[0].attractions[0].model_copy(update={
            "name": f"景点{i + 1}",
            "location": Location(longitude=106.4 + i * 0.001, latitude=29.5),
        })
        for i in range(9)
    ]
    attractions.append(base.days[0].attractions[0].model_copy(update={
        "name": "实际最后景点",
        "location": Location(longitude=106.51, latitude=29.5),
    }))
    plan = base.model_copy(update={
        "days": [base.days[0].model_copy(update={
            "hotel": hotel, "accommodation": hotel.name, "attractions": attractions,
        })],
    })
    model = _Model({"options": []})
    _, result = _light_run(tmp_path, model=model, knowledge_names=(), plan=plan)

    assert '"trip_hotel"' in model.last_prompt
    assert hotel.name in model.last_prompt
    assert "106.56" in model.last_prompt
    assert "dinner_return_direction" in model.last_prompt
    assert "实际最后景点" in model.last_prompt
    assert "straight_line_direction_only_not_a_road_route" in model.last_prompt
    assert "不必固定最后景点" in model.last_prompt
    assert result["summary"]["trip_hotel_context"]["source"] == "trip_plan.hotel"
    assert result["summary"]["trip_hotel_context"]["confirmation"] == "plan_context_only"
    assert result["summary"]["dinner_return_geometry"] == "straight_line_from_last_attraction_to_trip_hotel_not_a_route"


def test_trip_hotel_context_requires_one_consistent_hotel_across_days():
    plan = _plan(day_count=2)
    hotel_a = Hotel(
        name="酒店甲", location=Location(longitude=106.56, latitude=29.5),
    )
    hotel_b = Hotel(
        name="酒店乙", location=Location(longitude=106.56, latitude=29.5),
    )
    with_hotels = plan.model_copy(update={
        "days": [
            plan.days[0].model_copy(update={"hotel": hotel_a}),
            plan.days[1].model_copy(update={"hotel": hotel_b}),
        ],
    })
    assert RestaurantResearchPipeline._trip_hotel_context(with_hotels) is None
    assert RestaurantResearchPipeline._trip_hotel_context(_plan()) is None


def test_location_only_knowledge_is_discovery_not_endorsement(tmp_path):
    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "位置火锅",
         "cuisine_type": "火锅", "area_label": "景点附近", "reason": "模型编写的好评"},
    ]})
    _, result = _light_run(
        tmp_path, model=model, knowledge_names=("位置火锅",),
        knowledge_predicate="location_description",
    )
    assert result["summary"]["candidate_count"] == 1
    assert "位置火锅" in model.last_prompt
    item = next(option for option in result["meal_options"] if option["display_name"] == "位置火锅")
    assert item["source_kind"] == "local_knowledge"
    assert item["knowledge_discovery_only"] is True
    assert "未提供明确口碑评价" in item["reason"]
    assert "模型编写的好评" not in item["reason"]
    assert any("未提供明确口碑评价" in risk for risk in item["risks"])


def test_unmatched_location_only_knowledge_keeps_uncertain_identity_without_endorsement(tmp_path):
    class MissingPOI(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            return [] if keywords == "位置火锅" else super().search_poi(keywords, city, citylimit)

    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "位置火锅",
         "cuisine_type": "火锅", "area_label": "模型猜测区域", "reason": "模型编写的好评"},
    ]})
    _, result = _light_run(
        tmp_path, model=model, knowledge_names=("位置火锅",),
        knowledge_predicate="location_description", service=MissingPOI(),
    )
    item = next(option for option in result["meal_options"] if option["display_name"] == "位置火锅")
    assert item["verification_status"] == "unverified"
    assert item["area_label"] == "区域待确认"
    assert item["amap_poi_id"] is None and item["address"] is None
    assert all("本地资料推荐" not in risk for risk in item["risks"])
    assert any("本地资料仅提及该店" in risk for risk in item["risks"])


def test_local_knowledge_consumes_provider_budget_before_model_only_names(tmp_path):
    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": name,
         "cuisine_type": "火锅", "area_label": "解放碑", "reason": "补充"}
        for name in ("模型甲", "模型乙", "模型丙", "知识火锅")
    ]})
    _, result = _light_run(
        tmp_path, model=model, knowledge_names=("知识火锅",), provider_budget=1,
    )
    assert result["summary"]["poi_calls"] == 1
    assert {item["display_name"] for item in result["meal_options"]} == {"知识火锅"}
    assert result["meal_options"][0]["source_kind"] == "local_knowledge"


def test_knowledge_roles_preserve_sources_and_do_not_use_broad_substring_exclusion():
    candidates = [
        {
            "display_name": name, "source_ref": source,
            "knowledge_signals": {"cuisine_type": [cuisine]},
            "evidence": [{"claim_id": claim, "predicate": "recommendation_reason"}],
        }
        for name, source, claim, cuisine in (
            ("李若桃酸奶", "source-a", "claim-a", "酸奶饮品"),
            ("李若桃酸奶", "source-b", "claim-b", "酸奶饮品"),
        )
    ]
    projected = RestaurantResearchPipeline._light_knowledge(candidates)

    assert len(projected) == 1
    assert set(projected[0]["claim_ids"]) == {"claim-a", "claim-b"}
    assert projected[0]["source_refs"] == ["source-a", "source-b"]
    assert projected[0]["role"] == "drink"
    assert "酸奶饮品" in projected[0]["knowledge_cuisine_type"]
    assert not RestaurantResearchPipeline._is_meal_place(projected[0], [])
    assert RestaurantResearchPipeline._is_meal_place({
        "display_name": "年糕火锅", "cuisine_type": "火锅",
    }, [])
    assert RestaurantResearchPipeline._is_meal_place({
        "display_name": "咖啡餐厅", "cuisine_type": "咖啡",
    }, [])


def test_light_worker_verifies_four_before_taking_three(tmp_path):
    class SelectivePOI(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            if keywords in {"坏店A", "坏店B", "坏店E", "坏店F"}:
                return []
            return super().search_poi(keywords, city, citylimit)

    model = _Model({"options": [
        *[
            {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": name, "cuisine_type": cuisine, "area_label": "午餐区", "reason": "补足"}
            for name, cuisine in (("坏店A", "类型A"), ("坏店B", "类型B"), ("好店C", "类型C"), ("好店D", "类型D"))
        ],
        *[
            {"day_pointer": "/days/0", "meal_segment": "dinner", "display_name": name, "cuisine_type": cuisine, "area_label": "晚餐区", "reason": "补足"}
            for name, cuisine in (("坏店E", "类型E"), ("坏店F", "类型F"), ("好店G", "类型G"), ("好店H", "类型H"))
        ],
    ]})
    _, result = _light_run(tmp_path, model=model, service=SelectivePOI())
    names = {item["display_name"] for item in result["meal_options"]}
    assert {"好店C", "好店D", "好店G", "好店H"} <= names
    assert not {"坏店A", "坏店B", "坏店E", "坏店F"} & names


def test_light_worker_budget_is_fair_across_late_slots(tmp_path):
    model_options = []
    for day in range(3):
        for meal in ("lunch", "dinner"):
            for index in range(4):
                model_options.append({
                    "day_pointer": f"/days/{day}", "meal_segment": meal,
                    "display_name": f"候选{day}-{meal}-{index}",
                    "cuisine_type": f"类型{day}-{meal}-{index}",
                    "area_label": f"第{day + 1}天区域", "reason": "补足",
                })
    _, result = _light_run(
        tmp_path, day_count=3, model=_Model({"options": model_options}),
        provider_budget=24,
    )
    assert result["summary"]["poi_calls"] == 24
    assert all(count == 3 for count in result["summary"]["meal_option_counts"].values())
    assert result["summary"]["verified_candidates"] == 24


def test_all_days_get_two_before_early_slots_get_a_third(tmp_path):
    lunch_names = ("知识火锅甲", "知识小面乙", "知识烧烤丙")
    dinner_names = ("知识江湖菜丁", "知识酸辣粉戊", "知识串串己")
    proposals = []
    for day in (0, 1):
        for segment, names in (("lunch", lunch_names), ("dinner", dinner_names)):
            proposals.extend({
                "day_pointer": f"/days/{day}", "meal_segment": segment,
                "display_name": name, "cuisine_type": name, "area_label": "景点附近",
                "reason": "本地资料",
            } for name in names)
    _, result = _light_run(
        tmp_path, model=_Model({"options": proposals}), day_count=3,
        knowledge_names=lunch_names + dinner_names,
    )
    assert all(count == 2 for count in result["summary"]["meal_option_counts"].values())
    assert result["summary"]["meal_option_status"] == "ready"
    assert len(result["meal_options"]) == 12
    assert max(sum(item["display_name"] == name for item in result["meal_options"])
               for name in lunch_names + dinner_names) == 2
    for day in range(3):
        names = [item["display_name"] for item in result["meal_options"]
                 if item["day_pointer"] == f"/days/{day}"]
        assert len(names) == len(set(names))


def test_breakfast_hints_vary_by_day_without_inventing_a_restaurant(tmp_path):
    _, result = _light_run(
        tmp_path, model=_Model({"options": []}), day_count=3, knowledge_names=(),
    )
    hints = result["breakfast_options"]
    assert len(hints) == 3
    assert len({item["display_name"] for item in hints}) == 3
    assert all(item["source_kind"] == "system_rule" for item in hints)
    assert all(item["verification_status"] == "unverified" for item in hints)
    assert all(item["amap_poi_id"] is None and item["address"] is None for item in hints)
    assert all("附近是否有售" in item["risks"][0] for item in hints)


def test_allocator_excludes_obviously_far_poi_and_keeps_near_one():
    center = Location(longitude=106.5, latitude=29.5)
    near = {"display_name": "近店", "source_kind": "local_knowledge", "cuisine_type": "火锅",
            "verification_status": "exact_poi", "_poi_points": [center.model_dump(mode="json")], "risks": []}
    far = {"display_name": "远店", "source_kind": "local_knowledge", "cuisine_type": "小面",
           "verification_status": "exact_poi", "_poi_points": [{"longitude": 107.0, "latitude": 30.0}], "risks": []}
    result = RestaurantResearchPipeline._allocate_meal_options(
        {("/days/0", "lunch"): [far, near]}, {"远店": far, "近店": near},
        [("/days/0", "lunch", center)],
    )
    assert [item["display_name"] for item in result] == ["近店"]
    assert result[0]["location_fit"]["status"] == "near"
    assert result[0]["location_fit"]["basis"] == "straight_line_to_meal_anchor"
    assert result[0]["location_fit"]["route_verified"] is False
    assert "_poi_points" not in result[0]


def test_dinner_allocator_accepts_trip_hotel_nearby_with_existing_distance_cap():
    last_attraction = Location(longitude=106.5, latitude=29.5)
    hotel = Location(longitude=106.56, latitude=29.5)
    candidate = {
        "display_name": "酒店旁晚餐店", "source_kind": "llm", "cuisine_type": "火锅",
        "verification_status": "exact_poi", "_poi_points": [hotel.model_dump(mode="json")],
        "risks": [],
    }
    slot_candidates = {("/days/0", "dinner"): [candidate]}
    pool = {"酒店旁晚餐店": candidate}
    slots = [("/days/0", "dinner", last_attraction)]

    legacy_without_hotel = RestaurantResearchPipeline._allocate_meal_options(
        slot_candidates, pool, slots,
    )
    hotel_aware = RestaurantResearchPipeline._allocate_meal_options(
        slot_candidates, pool, slots, hotel_location=hotel,
    )

    assert legacy_without_hotel == []  # ~5.8 km from the attraction: still beyond the old 5 km cap.
    assert len(hotel_aware) == 1
    fit = hotel_aware[0]["location_fit"]
    assert fit["status"] == "near"
    assert fit["basis"] == "straight_line_to_trip_hotel"
    assert fit["meters"] == 0
    assert fit["route_verified"] is False
    assert "未核查道路或公共交通路线" in fit["explanation"]


def test_dinner_allocator_uses_finite_return_corridor_as_coarse_geometry():
    last_attraction = Location(longitude=106.5, latitude=29.5)
    hotel = Location(longitude=106.56, latitude=29.5)
    candidate = {
        "display_name": "回程方向店", "source_kind": "local_knowledge", "cuisine_type": "小面",
        "verification_status": "exact_poi",
        "_poi_points": [{"longitude": 106.53, "latitude": 29.5}], "risks": [],
    }
    far_from_corridor = {
        "display_name": "偏离回程店", "source_kind": "local_knowledge", "cuisine_type": "烧烤",
        "verification_status": "exact_poi",
        "_poi_points": [{"longitude": 106.53, "latitude": 29.58}], "risks": [],
    }
    result = RestaurantResearchPipeline._allocate_meal_options(
        {("/days/0", "dinner"): [candidate, far_from_corridor]},
        {"回程方向店": candidate, "偏离回程店": far_from_corridor},
        [("/days/0", "dinner", last_attraction)], hotel_location=hotel,
    )

    assert len(result) == 1
    assert result[0]["display_name"] == "回程方向店"
    fit = result[0]["location_fit"]
    assert fit["status"] == "near"
    assert fit["basis"] == "straight_line_to_dinner_return_corridor"
    assert fit["meters"] == 0
    assert fit["route_verified"] is False
    assert "直线回程走廊" in fit["explanation"]
    assert "未核查实际路线" in fit["explanation"]


def test_exactly_resolved_aliases_share_poi_reuse_cap_and_same_day_exclusion():
    center = Location(longitude=106.5, latitude=29.5)
    point = center.model_dump(mode="json")
    alias_a = {
        "display_name": "品牌别名甲", "source_kind": "local_knowledge", "cuisine_type": "火锅",
        "verification_status": "exact_poi", "amap_poi_id": "same-poi", "_poi_points": [point], "risks": [],
    }
    alias_b = {
        "display_name": "品牌别名乙", "source_kind": "local_knowledge", "cuisine_type": "火锅",
        "verification_status": "exact_poi", "amap_poi_id": "same-poi", "_poi_points": [point], "risks": [],
    }
    result = RestaurantResearchPipeline._allocate_meal_options(
        {
            ("/days/0", "lunch"): [alias_a],
            ("/days/0", "dinner"): [alias_b],
            ("/days/1", "lunch"): [alias_b],
        },
        {"品牌别名甲": alias_a, "品牌别名乙": alias_b},
        [
            ("/days/0", "lunch", center),
            ("/days/0", "dinner", center),
            ("/days/1", "lunch", center),
        ],
    )

    assert len(result) == 2
    assert len({item["day_pointer"] for item in result}) == 2
    assert {item["amap_poi_id"] for item in result} == {"same-poi"}


def test_reuse_priority_uses_shared_poi_identity_key():
    day0 = Location(longitude=106.5, latitude=29.5)
    day1 = Location(longitude=106.6, latitude=29.6)
    alias_points = [day0.model_dump(mode="json"), day1.model_dump(mode="json")]
    history = {
        "display_name": "历史POI名", "source_kind": "local_knowledge", "cuisine_type": "火锅",
        "verification_status": "exact_poi", "amap_poi_id": "shared-poi",
        "_poi_points": alias_points, "risks": [],
    }
    alias = {
        "display_name": "A同POI别名", "source_kind": "local_knowledge", "cuisine_type": "火锅",
        "verification_status": "exact_poi", "amap_poi_id": "shared-poi",
        "_poi_points": alias_points, "risks": [],
    }
    independent = {
        "display_name": "Z独立餐厅", "source_kind": "local_knowledge", "cuisine_type": "小面",
        "verification_status": "exact_poi", "amap_poi_id": "independent-poi",
        "_poi_points": [day1.model_dump(mode="json")], "risks": [],
    }
    result = RestaurantResearchPipeline._allocate_meal_options(
        {
            ("/days/0", "lunch"): [history],
            ("/days/1", "lunch"): [alias, independent],
        },
        {"历史POI名": history, "A同POI别名": alias, "Z独立餐厅": independent},
        [("/days/0", "lunch", day0), ("/days/1", "lunch", day1)],
    )

    next_day = [item for item in result if item["day_pointer"] == "/days/1"]
    assert next_day[0]["display_name"] == "Z独立餐厅"
    assert next_day[0].get("fallback_reused") is None
    assert sum(item.get("amap_poi_id") == "shared-poi" for item in result) <= 2


def test_brand_area_uses_nearby_possible_branch_without_claiming_identity():
    center = Location(longitude=106.5, latitude=29.5)
    option = {
        "display_name": "多店品牌", "source_kind": "local_knowledge", "cuisine_type": "火锅",
        "verification_status": "brand_area", "area_label": "模型猜测的远处商圈",
        "amap_poi_id": None, "address": None, "risks": [],
        "_poi_points": [center.model_dump(mode="json"), {"longitude": 107.0, "latitude": 30.0}],
    }
    result = RestaurantResearchPipeline._allocate_meal_options(
        {("/days/0", "dinner"): [option]}, {"多店品牌": option},
        [("/days/0", "dinner", center)],
    )
    assert len(result) == 1
    assert result[0]["amap_poi_id"] is None and result[0]["address"] is None
    assert "同品牌" in result[0]["area_label"]
    assert "具体分店" in "".join(result[0]["risks"])


def test_unknown_location_is_backup_not_a_verified_nearby_claim():
    center = Location(longitude=106.5, latitude=29.5)
    option = {"display_name": "本地待核查店", "source_kind": "local_knowledge",
              "cuisine_type": "小面", "verification_status": "unverified",
              "area_label": "区域待确认", "amap_poi_id": None, "risks": []}
    result = RestaurantResearchPipeline._allocate_meal_options(
        {("/days/0", "lunch"): [option]}, {"本地待核查店": option},
        [("/days/0", "lunch", center)],
    )
    assert result[0]["location_fit"]["status"] == "unknown"
    assert any("不能保证顺路" in risk for risk in result[0]["risks"])


def test_two_displayed_options_are_still_partial_when_one_has_unknown_location(tmp_path):
    class MissingKnowledgePOI(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            return [] if keywords == "好又来酸辣粉(好吃街店)" else super().search_poi(keywords, city, citylimit)

    proposals = [
        {"day_pointer": "/days/0", "meal_segment": segment,
         "display_name": name, "cuisine_type": cuisine,
         "area_label": "景点附近", "reason": "本地资料"}
        for segment, name, cuisine in (
            ("lunch", "知识火锅", "火锅"),
            ("lunch", "好又来酸辣粉(好吃街店)", "酸辣粉"),
            ("dinner", "知识小面", "小面"),
            ("dinner", "知识烧烤", "烧烤"),
        )
    ]
    _, result = _light_run(
        tmp_path, model=_Model({"options": proposals}),
        knowledge_names=tuple(item["display_name"] for item in proposals),
        service=MissingKnowledgePOI(),
    )
    assert set(result["summary"]["meal_option_counts"].values()) == {2}
    assert min(result["summary"]["meal_location_checked_counts"].values()) == 1
    assert result["summary"]["meal_option_status"] == "partial"
    assert "meal_location_unverified" in result["summary"]["issues"]


def test_llm_location_reason_is_replaced_after_exact_poi(tmp_path):
    class ExactSoupPOI(_Service):
        def search_poi(self, keywords, city, citylimit=True):
            from app.models.schemas import POIInfo

            if keywords == "胡记蹄花汤":
                return [POIInfo(
                    id="soup-poi", name=keywords, type="050000", address="四川美术学院",
                    location=Location(longitude=106.5, latitude=29.5),
                )]
            return super().search_poi(keywords, city, citylimit)

    model = _Model({"options": [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "胡记蹄花汤", "cuisine_type": "汤品", "area_label": "洪崖洞附近", "reason": "洪崖洞附近顺路"},
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "模型江湖菜", "cuisine_type": "江湖菜", "area_label": "解放碑", "reason": "补足"},
    ]})
    _, result = _light_run(tmp_path, model=model, service=ExactSoupPOI())
    soup = next(item for item in result["meal_options"] if item["display_name"] == "胡记蹄花汤")
    assert soup["verification_status"] == "exact_poi"
    assert soup["area_label"] == "四川美术学院"
    assert "洪崖洞" not in soup["reason"]
    assert "高德已确认同城餐饮 POI" in soup["reason"]


def test_verified_reuse_is_bounded_and_never_same_day(tmp_path):
    model_options = []
    for day in range(2):
        for meal in ("lunch", "dinner"):
            model_options.extend([
                {"day_pointer": f"/days/{day}", "meal_segment": meal, "display_name": "复用甲", "cuisine_type": "类型甲", "area_label": "区域", "reason": "补足"},
                {"day_pointer": f"/days/{day}", "meal_segment": meal, "display_name": "复用乙", "cuisine_type": "类型乙", "area_label": "区域", "reason": "补足"},
            ])
    _, result = _light_run(tmp_path, day_count=2, model=_Model({"options": model_options}))
    counts = {name: sum(item["display_name"] == name for item in result["meal_options"]) for name in ("复用甲", "复用乙")}
    assert counts == {"复用甲": 2, "复用乙": 2}
    for day in ("/days/0", "/days/1"):
        names = [item["display_name"] for item in result["meal_options"] if item["day_pointer"] == day]
        assert len(names) == len(set(names))
    assert all(item.get("fallback_reused") for item in result["meal_options"] if item["day_pointer"] == "/days/1")


def test_global_rebalance_can_fill_an_early_slot_from_later_verified_pool():
    options = [
        {"day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "早期甲", "cuisine_type": "小面", "risks": []},
        {"day_pointer": "/days/1", "meal_segment": "lunch", "display_name": "后期乙", "cuisine_type": "火锅", "risks": []},
    ]
    pool = {
        "早期甲": dict(options[0]),
        "后期乙": dict(options[1]),
    }
    slots = [
        ("/days/0", "lunch", None),
        ("/days/1", "lunch", None),
    ]
    result = RestaurantResearchPipeline._allocate_meal_options(
        {(item["day_pointer"], item["meal_segment"]): [item] for item in options}, pool, slots,
    )
    first = [item for item in result if item["day_pointer"] == "/days/0"]
    assert {item["display_name"] for item in first} == {"早期甲", "后期乙"}
    assert next(item for item in first if item["display_name"] == "后期乙")["fallback_reused"] is True


def test_invalid_llm_uses_rotating_knowledge_fallback_without_repetition(tmp_path):
    cuisines = ("火锅", "小面", "烧烤", "江湖菜", "酸辣粉", "串串")
    names = tuple(f"知识{cuisines[index % len(cuisines)]}{index}" for index in range(18))
    _, result = _light_run(
        tmp_path, day_count=3, model=_Model({"bad": "schema"}), knowledge_names=names,
    )
    selected = result["meal_options"]
    assert result["status"] == "partial"
    assert "llm_schema_invalid" in result["summary"]["issues"]
    assert len(selected) >= 12
    assert max(sum(item["display_name"] == name for item in selected) for name in {item["display_name"] for item in selected}) <= 2
    assert all(count >= 2 for count in result["summary"]["meal_option_counts"].values())
    assert all(item["area_label"] == "重庆景点附近" for item in selected)
    assert all(item["verification_status"] == "exact_poi" for item in selected)


def test_light_worker_invalid_llm_output_downgrades_without_blocking(tmp_path):
    db, result = _light_run(tmp_path, model=_Model({"bad": "schema"}))
    assert result["status"] == "partial"
    assert "llm_schema_invalid" in result["summary"]["issues"]
    assert result["meal_options"]


def test_automatic_run_is_idempotent_per_trip_version(tmp_path):
    db = Database(tmp_path)
    db.initialize()
    trips = TripRepository(db)
    trip_id = trips.save(_plan())
    repository = RestaurantRepository(db)
    state = SimpleNamespace(
        settings=SimpleNamespace(
            restaurant_enabled=True, restaurant_max_recall=30,
            restaurant_max_external_calls=20, restaurant_job_max_attempts=2,
        ), trip_repository=trips, restaurant_repository=repository,
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    _enqueue_default_restaurant_run(request, trip_id)
    _enqueue_default_restaurant_run(request, trip_id)
    with db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM restaurant_runs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE target_kind='restaurant_run'").fetchone()[0] == 1


def test_finalizer_writes_options_and_breakfast_without_anchor_routes():
    plan = _plan()
    tokens = list(build_attraction_tokens(plan))
    output = {
        "days": [{"date": plan.days[0].date, "attraction_tokens": [tokens[0]], "explanation": "保留"}],
        "change_summary": "保留景点", "hotel_return_explanation": "返回酒店",
    }
    result = validate_and_rebuild(
        plan,
        {"name": "最终酒店", "address": "酒店地址", "longitude": 106.55, "latitude": 29.55},
        output,
        restaurant_options=[{
            "day_pointer": "/days/0", "meal_segment": "lunch", "display_name": "本地候选",
            "cuisine_type": "江湖菜", "area_label": "景点附近", "source_kind": "local_knowledge",
            "source_ref": "knowledge:e", "verification_status": "exact_poi", "risks": [
                "营业、排队、价格和预约信息需临行确认",
                "本餐核验候选不足，跨餐次复用；同名全程最多两次",
            ],
        }],
        breakfast_options=[{
            "day_pointer": "/days/0", "meal_segment": "breakfast", "display_name": "酒店附近早餐：豆花、面食或包点",
            "cuisine_type": "早餐", "area_label": "最终酒店附近", "source_kind": "system_rule",
            "source_ref": "meal:hotel-nearby-breakfast",
        }],
    )
    assert [meal.type for meal in result.plan.days[0].meals] == ["lunch", "breakfast"]
    description = result.plan.days[0].meals[0].description
    assert "营业、排队" in description
    assert "本餐核验候选不足" not in description
    assert "同名全程最多" not in description
    assert {item["kind"] for item in result.restaurant_report} == {"meal_option", "breakfast_hint"}


def test_finalizer_keeps_soft_local_meal_without_inventing_a_location():
    plan = _plan()
    tokens = list(build_attraction_tokens(plan))
    result = validate_and_rebuild(
        plan,
        {"name": "最终酒店", "address": "酒店地址", "longitude": 106.55, "latitude": 29.55},
        {"days": [{"date": plan.days[0].date, "attraction_tokens": [tokens[0]], "explanation": "保留"}],
         "change_summary": "保留景点", "hotel_return_explanation": "返回酒店"},
        restaurant_options=[{
            "day_pointer": "/days/0", "meal_segment": "lunch",
            "display_name": "好又来酸辣粉(好吃街店)", "cuisine_type": "酸辣粉",
            "area_label": "区域待确认", "source_kind": "local_knowledge",
            "source_ref": "knowledge:entity", "verification_status": "unverified",
            "amap_poi_id": None, "address": None,
            "risks": ["本地资料推荐；高德未确认具体门店，位置与分店需临行核对"],
        }],
    )
    meal = result.plan.days[0].meals[0]
    assert meal.name == "好又来酸辣粉(好吃街店)"
    assert meal.address is None and meal.location is None
    assert "具体门店临行确认" in meal.description
    assert result.restaurant_report[0]["verification_status"] == "unverified"
