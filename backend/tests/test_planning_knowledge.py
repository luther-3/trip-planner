"""Batch 2 typed knowledge context and provider-gated adoption tests."""

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.adapters.planning.amap import AmapPlanningMapProvider
from app.adapters.planning.base import PlanningMapSnapshot
from app.agents.trip_planner_agent import MultiAgentTripPlanner, TripPlanningError
from app.api.main import create_app
from app.config import Settings
from app.models.planning import (
    PlanningKnowledgeContext,
    PlanningKnowledgeRef,
    PlanningProviderResult,
    PlanningResult,
    PlanningRunStatus,
    ProviderBudget,
    ProviderStatus,
)
from app.models.schemas import (
    Attraction,
    DayPlan,
    Location,
    POIInfo,
    TripPlan,
    TripRequest,
    WeatherInfo,
)
from app.repositories.effective_knowledge_repository import EffectiveKnowledgeClaim


def claim(
    *,
    claim_id: str,
    entity_type: str,
    entity_name: str,
    predicate: str,
    value: object,
    evidence: str,
    fact_type: str = "soft",
) -> EffectiveKnowledgeClaim:
    return EffectiveKnowledgeClaim(
        claim_id=claim_id,
        item_id=f"item-{claim_id}",
        entity_id=f"entity-{entity_name}",
        entity_type=entity_type,
        entity_name=entity_name,
        city="重庆",
        predicate=predicate,
        value=value,
        evidence_text=evidence,
        source_url="https://example.com/source" if claim_id != "no-url" else None,
        confirmed_at="2026-01-01T00:00:00+00:00",
        valid_until="2026-07-01T00:00:00+00:00",
        decision="accept",
        decision_id=f"decision-{claim_id}",
        fact_type=fact_type,
    )


class FakeKnowledgeRepository:
    def __init__(self, values: list[EffectiveKnowledgeClaim]):
        self.values = values

    def list_effective_claims(self, *, city: str, entity_type: str, limit: int):
        assert city == "重庆"
        return [item for item in self.values if item.entity_type == entity_type][:limit]


class FakePlanningProvider:
    max_external_calls = 8

    def __init__(self):
        self.verified_names: tuple[str, ...] = ()

    def collect_sync(self, **_kwargs):
        return PlanningMapSnapshot(
            attractions=PlanningProviderResult(
                provider="fake-amap", purpose="attractions", status=ProviderStatus.SUCCESS,
                data=[POIInfo(
                    id="poi-generic", name="通用景点", type="景点", address="地址",
                    location=Location(longitude=106.5, latitude=29.5),
                )], source_ref="fake:generic", captured_at="2026-09-01T00:00:00+00:00",
                budget=ProviderBudget(limit=8, used=2),
            ),
            weather=PlanningProviderResult(
                provider="fake-amap", purpose="weather", status=ProviderStatus.SUCCESS,
                data=[WeatherInfo(
                    date="2026-09-01", day_weather="晴", night_weather="晴", day_temp=28,
                    night_temp=18,
                )], source_ref="fake:weather", captured_at="2026-09-01T00:00:00+00:00",
                budget=ProviderBudget(limit=8, used=2),
            ),
        )

    def verify_attractions(self, city: str, names: tuple[str, ...]):
        assert city == "重庆"
        self.verified_names = names
        return PlanningProviderResult(
            provider="fake-amap", purpose="knowledge_attractions", status=ProviderStatus.SUCCESS,
            data=[POIInfo(
                id="poi-knowledge", name="知识景点", type="景点", address="高德地址",
                location=Location(longitude=106.51, latitude=29.51),
            )], source_ref="fake:verify", captured_at="2026-09-01T00:00:00+00:00",
            budget=ProviderBudget(limit=8, used=3),
        )


class ApiKnowledgeAgent:
    def plan_trip_with_metadata(self, request: TripRequest, *, run_id: str):
        context = PlanningKnowledgeContext.from_claims(
            city=request.city,
            attractions=[claim(
                claim_id="api-claim", entity_type="attraction", entity_name="通用景点",
                predicate="recommendation_reason", value="推荐", evidence="值得推荐",
            )],
        )
        plan = TripPlan(
            city=request.city, start_date=request.start_date, end_date=request.end_date,
            days=[DayPlan(
                date=request.start_date, day_index=0, description="", transportation=request.transportation,
                accommodation=request.accommodation, attractions=[Attraction(
                    name="通用景点", address="高德地址", location=Location(longitude=106, latitude=29),
                    visit_duration=60, description="", poi_id="poi-generic",
                )], meals=[],
            )], overall_suggestions="",
        )
        ref = PlanningKnowledgeRef(
            claim_id="api-claim", entity_type="attraction", entity_id="entity-通用景点",
            entity_name="通用景点", predicate="recommendation_reason", evidence_text="值得推荐",
            source_url="https://example.com/source", target_pointer="/days/0/attractions/0",
        )
        return PlanningResult(
            plan=plan, run_id=run_id, status=PlanningRunStatus.SUCCESS,
            sources=(), call_budget=0, calls_used=0,
            knowledge_context=context, knowledge_used_refs=(ref,),
        )

def request() -> TripRequest:
    return TripRequest(
        city="重庆", start_date="2026-09-01", end_date="2026-09-01", travel_days=1,
        transportation="公共交通", accommodation="经济型酒店",
    )


def plan_payload(name: str, *, suggestion: str = "") -> str:
    return json.dumps({
        "city": "重庆", "start_date": "2026-09-01", "end_date": "2026-09-01",
        "days": [{
            "date": "2026-09-01", "day_index": 0, "description": "",
            "transportation": "公共交通", "accommodation": "经济型酒店",
            "attractions": [{
                "name": name, "address": "model address",
                "location": {"longitude": 0, "latitude": 0},
                "visit_duration": 60, "description": "",
            }],
            "meals": [{"type": "dinner", "name": "知识餐厅"}],
        }],
        "weather_info": [], "overall_suggestions": suggestion,
    }, ensure_ascii=False)


def test_context_is_type_isolated_and_dynamic_claims_are_excluded() -> None:
    values = [
        claim(claim_id="attraction", entity_type="attraction", entity_name="知识景点", predicate="recommendation_reason", value="夜景", evidence="夜景值得看"),
        claim(claim_id="hours", entity_type="attraction", entity_name="知识景点", predicate="opening_hours", value="09:00", evidence="每天九点开放"),
        claim(claim_id="hard", entity_type="attraction", entity_name="硬事实", predicate="recommendation_reason", value="x", evidence="x", fact_type="hard"),
        claim(claim_id="tip", entity_type="itinerary_tip", entity_name="重庆技巧", predicate="suggested_time", value="上午", evidence="上午出发"),
        claim(claim_id="restaurant", entity_type="restaurant", entity_name="知识餐厅", predicate="atmosphere", value="热闹", evidence="氛围热闹"),
        claim(claim_id="price", entity_type="restaurant", entity_name="知识餐厅", predicate="price", value="100", evidence="人均100元"),
    ]
    context = PlanningKnowledgeContext.from_claims(
        city="重庆",
        attractions=values,
        itinerary_tips=values,
        restaurants=values,
    )
    assert {item.claim_id for item in context.attractions} == {"attraction", "hours", "hard"}
    assert {item.claim_id for item in context.itinerary_tips} == {"tip"}
    assert {item.claim_id for item in context.restaurants} == {"restaurant", "price"}
    prompt = json.dumps(context.prompt_dict(), ensure_ascii=False)
    assert "知识餐厅" not in prompt
    assert "人均100元" not in prompt
    assert "每天九点开放" not in prompt
    assert '"candidate_only": true' in prompt
    assert "硬事实" in prompt
    stored = json.dumps(context.storage_dict(), ensure_ascii=False)
    assert "知识餐厅" in stored
    assert len(stored) <= context.max_chars
    assert set(context.considered_claim_ids) == {"attraction", "hours", "hard", "tip", "restaurant", "price"}


def test_knowledge_attraction_outside_generic_results_is_verified_and_used() -> None:
    repository = FakeKnowledgeRepository([
        claim(
            claim_id="knowledge-attraction", entity_type="attraction", entity_name="知识景点",
            predicate="recommendation_reason", value="夜景", evidence="夜景值得看",
        ),
        claim(
            claim_id="knowledge-attraction-transport", entity_type="attraction", entity_name="知识景点",
            predicate="transport_suggestion", value="步行可达", evidence="步行可达",
        ),
    ])
    provider = FakePlanningProvider()
    planner = MultiAgentTripPlanner(
        provider=provider, llm=object(), knowledge_repository=repository,
    )
    planner._run_agent_without_history = lambda _agent, _query: plan_payload("知识景点")
    result = planner.plan_trip_with_metadata(request(), run_id="knowledge-run")
    assert provider.verified_names == ("知识景点",)
    assert result.plan.days[0].attractions[0].name == "知识景点"
    assert result.plan.days[0].attractions[0].poi_id == "poi-knowledge"
    assert [item.claim_id for item in result.knowledge_used_refs] == [
        "knowledge-attraction", "knowledge-attraction-transport",
    ]
    assert result.knowledge_used_refs[0].target_pointer == "/days/0/attractions/0"
    assert result.knowledge_used_refs[0].usage_basis == "entity_recall"
    # Knowledge restaurant names cannot become initial daily meals.
    assert result.plan.days[0].meals == []
    assert result.calls_used == 3


def test_verified_knowledge_variant_is_annotated_and_linked_to_used_ref() -> None:
    context = PlanningKnowledgeContext.from_claims(
        city="重庆",
        attractions=[claim(
            claim_id="variant-recommendation", entity_type="attraction", entity_name="十八梯",
            predicate="recommendation_reason", value="值得游览", evidence="值得游览",
        ), claim(
            claim_id="variant", entity_type="attraction", entity_name="十八梯",
            predicate="transport_suggestion", value="旧交通内容",
            evidence="旧交通内容", fact_type="hard",
        )],
    )
    generic = PlanningProviderResult(
        provider="amap", purpose="attractions", status=ProviderStatus.SUCCESS,
        data=[], source_ref="amap:poi-search:重庆", captured_at="2026-09-11T00:00:00+00:00",
        budget=ProviderBudget(limit=8, used=1),
    )
    weather = PlanningProviderResult(
        provider="amap", purpose="weather", status=ProviderStatus.SUCCESS,
        data=[], source_ref="amap:weather:重庆", captured_at="2026-09-11T00:00:00+00:00",
        budget=ProviderBudget(limit=8, used=2),
    )
    verified = PlanningProviderResult(
        provider="amap", purpose="knowledge_attractions", status=ProviderStatus.SUCCESS,
        data=[POIInfo(
            id="poi-18", name="重庆十八梯传统风貌区", type="风景名胜", address="中兴路",
            location=Location(longitude=106.57, latitude=29.55),
        )],
        source_ref="amap:poi-verify:重庆", captured_at="2026-09-11T00:00:00+00:00",
        budget=ProviderBudget(limit=8, used=3),
    )
    planning_context = MultiAgentTripPlanner._build_planning_context(
        PlanningMapSnapshot(attractions=generic, weather=weather, knowledge_attractions=verified),
        context,
    )
    fact = planning_context["verified_attractions"]["data"][0]
    assert fact["knowledge_candidate"] is True
    assert fact["knowledge_entity_names"] == ["十八梯"]
    assert "旧交通内容" not in json.dumps(planning_context["knowledge"], ensure_ascii=False)
    assert {item.claim_id for item in context.attractions} == {"variant-recommendation", "variant"}

    plan = TripPlan(
        city="重庆", start_date="2026-09-01", end_date="2026-09-01",
        days=[DayPlan(
            date="2026-09-01", day_index=0, description="", transportation="公共交通",
            accommodation="待选择", meals=[], attractions=[Attraction(
                name="重庆十八梯传统风貌区", address="中兴路",
                location=Location(longitude=106.57, latitude=29.55),
                visit_duration=60, description="", poi_id="poi-18",
            )],
        )],
        overall_suggestions="",
    )
    refs = MultiAgentTripPlanner._determine_used_knowledge(
        plan, context, planning_context["verified_attractions"],
    )
    assert [(ref.claim_id, ref.usage_basis) for ref in refs] == [
        ("variant-recommendation", "entity_recall"), ("variant", "entity_recall"),
    ]


def test_attraction_location_or_transport_claims_cannot_nominate_an_entity() -> None:
    transport_text = "乘坐2号线后步行七八分钟"
    repository = FakeKnowledgeRepository([
        claim(
            claim_id="hard-transport", entity_type="attraction", entity_name="知识景点",
            predicate="transport_suggestion", value=transport_text,
            evidence=transport_text, fact_type="hard",
        ),
        claim(
            claim_id="address-only", entity_type="attraction", entity_name="另一个地点",
            predicate="address", value="重庆市渝中区", evidence="重庆市渝中区",
        )
    ])
    provider = FakePlanningProvider()
    planner = MultiAgentTripPlanner(provider=provider, llm=object(), knowledge_repository=repository)
    captured_query = ""

    def response(_agent, query):
        nonlocal captured_query
        captured_query = query
        return plan_payload("通用景点")

    planner._run_agent_without_history = response
    result = planner.plan_trip_with_metadata(request(), run_id="hard-recall-run")

    # Supporting location/transport claims are filtered as whole entities,
    # so the knowledge verification call is skipped and its budget remains
    # available.  The generic provider fact is still usable by the Planner.
    assert provider.verified_names == ()
    assert transport_text not in captured_query
    assert result.plan.days[0].attractions[0].poi_id == "poi-generic"
    assert result.knowledge_used_refs == ()
    assert result.knowledge_context is not None
    assert result.knowledge_context.attractions == ()
    assert result.knowledge_context.considered_claim_ids == ()
    assert result.calls_used == 2


def test_attraction_recommendation_is_retained_ahead_of_support_claims_under_bound() -> None:
    context = PlanningKnowledgeContext.from_claims(
        city="重庆",
        attractions=[
            claim(
                claim_id="support", entity_type="attraction", entity_name="十八梯",
                predicate="transport_suggestion", value="步行可达", evidence="步行可达",
                fact_type="hard",
            ),
            claim(
                claim_id="nomination", entity_type="attraction", entity_name="十八梯",
                predicate="recommendation_reason", value="值得游览", evidence="值得游览",
                fact_type="hard",
            ),
        ],
        max_claims_per_type=1,
        max_total_claims=1,
    )
    assert [item.claim_id for item in context.attractions] == ["nomination"]


def test_knowledge_attraction_verifier_rejects_road_and_accepts_unique_extended_name() -> None:
    class Service:
        is_configured = True

        def search_poi(self, name, _city, _citylimit):
            if name == "北城天街":
                return [POIInfo(
                    id="road", name="北城天街", type="地名地址信息;交通地名;道路名",
                    address="", location=Location(longitude=106.53, latitude=29.57),
                )]
            return [POIInfo(
                id="scenic", name="重庆十八梯传统风貌区", type="风景名胜;风景名胜",
                address="中兴路", location=Location(longitude=106.57, latitude=29.55),
            )]

    provider = AmapPlanningMapProvider(Service(), max_external_calls=5)
    result = asyncio.run(provider.verify_attractions("重庆", ("北城天街", "十八梯")))

    assert [item.id for item in result.data] == ["scenic"]
    assert result.missing == ("北城天街",)
    assert result.status == ProviderStatus.PARTIAL


def test_knowledge_attraction_verifier_prefers_main_poi_over_derivatives() -> None:
    class Service:
        is_configured = True

        def search_poi(self, _name, _city, _citylimit):
            return [
                POIInfo(id="main", name="重庆十八梯传统风貌区", type="风景名胜;风景名胜", address="", location=Location(longitude=106.57, latitude=29.55)),
                POIInfo(id="view", name="十八梯观景台", type="风景名胜;观景点", address="", location=Location(longitude=106.57, latitude=29.55)),
                POIInfo(id="station", name="十八梯(地铁站)", type="交通设施服务;地铁站", address="", location=Location(longitude=106.57, latitude=29.55)),
            ]

    result = asyncio.run(
        AmapPlanningMapProvider(Service(), max_external_calls=2).verify_attractions("重庆", ("十八梯",))
    )

    assert [item.id for item in result.data] == ["main"]
    assert result.missing == ()


def test_knowledge_verification_continues_existing_request_budget() -> None:
    class Service:
        is_configured = True

        def search_poi(self, name, _city, _citylimit):
            if name == "景点":
                return [POIInfo(
                    id="generic", name="通用景点", type="风景名胜",
                    address="", location=Location(longitude=106.5, latitude=29.5),
                )]
            return []

        def get_weather(self, _city):
            return []

    provider = AmapPlanningMapProvider(Service(), max_external_calls=8)
    snapshot = provider.collect_sync(
        city="重庆", start_date="2026-09-11", end_date="2026-09-11", keywords="景点",
    )
    assert snapshot.calls_used == 2

    provider.resume_budget(snapshot.calls_used)
    verified = asyncio.run(provider.verify_attractions("重庆", ("知识景点甲", "知识景点乙")))

    assert verified.budget.used == 4
    combined = PlanningMapSnapshot(
        attractions=snapshot.attractions,
        weather=snapshot.weather,
        knowledge_attractions=verified,
    )
    assert combined.calls_used == 4


def test_itinerary_tip_without_exact_output_evidence_stays_considered_only() -> None:
    context = PlanningKnowledgeContext.from_claims(
        city="重庆",
        itinerary_tips=[claim(
            claim_id="tip", entity_type="itinerary_tip", entity_name="行程技巧",
            predicate="suggested_time", value="上午", evidence="上午出发",
        )],
    )
    empty_plan = TripPlan(
        city="重庆", start_date="2026-09-01", end_date="2026-09-01",
        days=[DayPlan(
            date="2026-09-01", day_index=0, description="早上出发",
            transportation="公共交通", accommodation="经济型酒店",
            attractions=[Attraction(
                name="通用景点", address="", location=Location(longitude=106, latitude=29),
                visit_duration=60, description="", poi_id="poi",
            )], meals=[],
        )], overall_suggestions="",
    )
    refs = MultiAgentTripPlanner._determine_used_knowledge(
        empty_plan, context, {"data": [{
            "id": "poi", "name": "通用景点", "address": "",
            "location": {"longitude": 106, "latitude": 29},
        }]},
    )
    assert refs == ()


def test_duplicate_provider_name_does_not_pass_attraction_gate() -> None:
    plan = TripPlan(
        city="重庆", start_date="2026-09-01", end_date="2026-09-01",
        days=[DayPlan(
            date="2026-09-01", day_index=0, description="", transportation="公共交通",
            accommodation="经济型酒店", attractions=[Attraction(
                name="同名", address="", location=Location(longitude=106, latitude=29),
                visit_duration=60, description="",
            )], meals=[],
        )], overall_suggestions="",
    )
    with pytest.raises(TripPlanningError) as raised:
        MultiAgentTripPlanner._apply_verified_attractions(
            plan,
            {"data": [
                {"id": "a", "name": "同名", "address": "", "location": {"longitude": 106, "latitude": 29}},
                {"id": "b", "name": "同名", "address": "", "location": {"longitude": 106, "latitude": 29}},
            ]},
        )
    assert raised.value.code == "planner_attraction_unverified"


def test_api_exposes_minimal_knowledge_metadata_and_hides_snapshot_context(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None, app_env="test", app_access_password="password", app_data_dir=tmp_path,
    )
    app = create_app(settings)
    app.state.trip_planner_factory = lambda: ApiKnowledgeAgent()
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"password": "password"}).status_code == 200
        response = client.post(
            "/api/trip/plan",
            json=request().model_dump(),
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 200
        body = response.json()
        metadata = body["planning"]
        assert metadata["knowledge"]["considered_count"] == 1
        assert metadata["knowledge"]["used_count"] == 1
        assert metadata["knowledge"]["used_claim_refs"][0]["entity_name"] == "通用景点"
        assert "context" not in metadata["knowledge"]
        trip_id = body["trip_id"]
        loaded = client.get(f"/api/trips/{trip_id}").json()
        assert loaded["planning"]["knowledge"]["used_claim_refs"][0]["target_pointer"] == "/days/0/attractions/0"
