"""Single-call trip Planner backed by trusted, structured map facts."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
import math
import re
import unicodedata
from typing import Any
import uuid

from hello_agents import SimpleAgent

from ..adapters.planning.amap import AmapPlanningMapProvider
from ..adapters.planning.base import PlanningMapProvider, PlanningMapSnapshot
from ..config import get_settings
from ..models.planning import (
    PlanningKnowledgeContext,
    PlanningKnowledgeRef,
    PlanningProviderResult,
    PlanningResult,
    PlanningRunStatus,
    ProviderStatus,
)
from ..models.schemas import Budget, Location, TripRequest, TripPlan, WeatherInfo
from ..repositories.effective_knowledge_repository import EffectiveKnowledgeRepository
from ..services.amap_service import AmapService
from ..services.llm_service import get_llm


class TripPlanningError(RuntimeError):
    """Raised when a trusted planning prerequisite or Planner output fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "trip_planning_failed",
        run_id: str | None = None,
        sources: tuple[PlanningProviderResult[Any], ...] = (),
        call_budget: int = 0,
        calls_used: int = 0,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.run_id = run_id
        self.sources = sources
        self.call_budget = call_budget
        self.calls_used = calls_used


MAX_PLANNER_CONTEXT_CHARS = 12000
PLANNER_CHUNK_DAYS = 5

PLANNER_AGENT_PROMPT = """你是行程规划专家。你只能根据用户请求以及下方结构化的、带来源的景点和天气事实生成旅行计划。

硬性边界：
1. 景点只能从“已验证景点事实”中选择，不得凭常识新增景点、地址或坐标。
2. 天气状态为 unknown 的日期必须保留 unknown，不得猜测温度或天气。
3. 初始规划不搜索或推荐酒店；住宿字段只表达用户偏好，hotel 可以省略。酒店由后续薄流程处理。
4. 餐饮必须返回空数组；本次只是景点骨架，餐厅知识候选不会直接生成每日三餐。
5. 本地知识分为景点推荐、行程技巧和餐厅候选三类。景点知识只能作为软推荐，
   只有与已验证景点事实名称规范化后唯一相同时才可选；不得从知识中复制地址、坐标、
   营业时间、价格或预约信息。行程技巧只能作为软提示，不得把动态事实当作约束。
6. 餐厅候选只能被阅读为后续餐厅管线的快照，不能输出到 meals。
7. 若 verified_attractions.data 中存在 knowledge_candidate=true 的已验证景点，
   在不违反用户明确要求的前提下，至少选择其中一个；仍必须使用该条高德名称、地址、坐标和POI ID。
8. 只返回 JSON 对象，不要 Markdown 代码块或解释文字。

请严格返回以下最小 JSON 结构（字段名必须保持不变；可选 hotel 不要填写）：
```json
{
  "city": "请求城市",
  "start_date": "YYYY-MM-DD",
  "end_date": "YYYY-MM-DD",
  "days": [
    {
      "date": "YYYY-MM-DD",
      "day_index": 0,
      "description": "",
      "transportation": "请求中的交通方式",
      "accommodation": "请求中的住宿偏好",
      "attractions": [
        {
          "name": "已验证景点名称",
          "address": "已验证景点地址",
          "location": {"longitude": 0, "latitude": 0},
          "visit_duration": 60,
          "description": ""
        }
      ],
      "meals": []
    }
  ],
  "weather_info": [],
  "overall_suggestions": "",
  "budget": {
    "total_attractions": 0,
    "total_hotels": 0,
    "total_meals": 0,
    "total_transportation": 0,
    "total": 0
  }
}
```
每天至少安排一个已验证景点，并保持请求的日期、天数、交通方式和预算结构。"""


class MultiAgentTripPlanner:
    """Compatibility-named Planner with one subjective LLM integration step."""

    def __init__(
        self,
        provider: PlanningMapProvider | None = None,
        *,
        llm: Any | None = None,
        knowledge_repository: EffectiveKnowledgeRepository | None = None,
        planning_repository: Any | None = None,
        settings: Any | None = None,
    ) -> None:
        settings = settings or get_settings()
        self.llm = llm or get_llm()
        if provider is None:
            service = AmapService(api_key=settings.amap_api_key) if settings.amap_api_key else None
            provider = AmapPlanningMapProvider(
                service,
                max_external_calls=settings.planning_max_external_calls,
            )
        self.map_provider = provider
        self.provider = provider
        self.knowledge_repository = knowledge_repository
        self.planning_repository = planning_repository
        self.planner_agent = SimpleAgent(
            name="行程规划专家",
            llm=self.llm,
            system_prompt=PLANNER_AGENT_PROMPT,
        )
        # Existing health/status callers used ``agent`` for the old planner.
        self.agent = self.planner_agent

    def plan_trip(self, request: TripRequest) -> TripPlan:
        """Preserve the old API while keeping provenance available to the API."""
        return self.plan_trip_with_metadata(request).plan

    def plan_trip_with_metadata(
        self, request: TripRequest, *, run_id: str | None = None
    ) -> PlanningResult:
        """Collect trusted facts, then make one Planner call per bounded window."""
        run_id = run_id or str(uuid.uuid4())
        snapshot: PlanningMapSnapshot | None = None
        knowledge_context: PlanningKnowledgeContext | None = None
        try:
            try:
                knowledge_context = self._build_knowledge_context(request)
                if self.planning_repository is not None:
                    self.planning_repository.record_knowledge_snapshot(
                        run_id, knowledge_context.to_snapshot()
                    )
            except TripPlanningError:
                raise
            except Exception as exc:
                raise TripPlanningError(
                    "本地知识读取失败，行程未生成",
                    code="planning_knowledge_unavailable",
                    run_id=run_id,
                ) from exc
            snapshot = self._collect_provider(request)
            snapshot = self._verify_knowledge_attractions(snapshot, knowledge_context)
            sources = tuple(snapshot.sources)
            if not snapshot.attractions.available or not snapshot.attractions.data:
                raise TripPlanningError(
                    "未能获得可用景点事实，行程未生成",
                    code="attractions_unavailable",
                    run_id=run_id,
                    sources=sources,
                    call_budget=snapshot.call_budget,
                    calls_used=snapshot.calls_used,
                )

            context = self._build_planning_context(snapshot, knowledge_context)
            plan = self._generate_plan(request, context)
            used_refs = self._determine_used_knowledge(
                plan,
                knowledge_context or PlanningKnowledgeContext.from_claims(city=request.city),
                context["verified_attractions"],
            )
            status = (
                PlanningRunStatus.SUCCESS
                if all(item.status == ProviderStatus.SUCCESS for item in sources)
                else PlanningRunStatus.PARTIAL
            )
            return PlanningResult(
                plan=plan,
                run_id=run_id,
                status=status,
                sources=sources,
                call_budget=snapshot.call_budget,
                calls_used=snapshot.calls_used,
                knowledge_context=knowledge_context,
                knowledge_used_refs=used_refs,
            )
        except TripPlanningError as exc:
            # Window/validation errors are raised below the provider boundary;
            # attach the same provenance envelope before the API persists the
            # failed run.  No provider exception text is added.
            if exc.run_id is None:
                exc.run_id = run_id
            if not exc.sources and snapshot is not None:
                exc.sources = tuple(snapshot.sources)
            if not exc.call_budget and snapshot is not None:
                exc.call_budget = snapshot.call_budget
            if not exc.calls_used and snapshot is not None:
                exc.calls_used = snapshot.calls_used
            raise
        except Exception as exc:
            sources = tuple(snapshot.sources) if snapshot is not None else ()
            raise TripPlanningError(
                "旅行计划生成失败，外部服务未返回有效结果，请稍后重试",
                code="planner_failed",
                run_id=run_id,
                sources=sources,
                call_budget=snapshot.call_budget if snapshot is not None else 0,
                calls_used=snapshot.calls_used if snapshot is not None else 0,
            ) from exc

    def _collect_provider(self, request: TripRequest) -> PlanningMapSnapshot:
        # The initial provider call is an attraction-domain fact source.
        # Cross-domain preferences such as “美食” must stay in the Planner
        # prompt for subjective selection and must not broaden the POI query
        # into restaurants, hotels or other non-attraction results.
        keywords = "景点"
        collect_sync = getattr(self.map_provider, "collect_sync", None)
        if callable(collect_sync):
            return collect_sync(
                city=request.city,
                start_date=request.start_date,
                end_date=request.end_date,
                keywords=keywords,
            )
        collect = getattr(self.map_provider, "collect", None)
        if collect is None:
            raise TripPlanningError("规划地图 Provider 不可用", code="provider_unavailable")
        value = collect(
            city=request.city,
            start_date=request.start_date,
            end_date=request.end_date,
            keywords=keywords,
        )
        if hasattr(value, "__await__"):
            value = asyncio.run(value)
        return value

    def _verify_knowledge_attractions(
        self,
        snapshot: PlanningMapSnapshot,
        knowledge: PlanningKnowledgeContext | None,
    ) -> PlanningMapSnapshot:
        """Run the bounded Python-Provider fact gate for local attractions."""

        if knowledge is None:
            return snapshot
        names: list[str] = []
        seen: set[str] = set()
        for claim in knowledge.attractions:
            normalized = self._normalized_name(claim.entity_name)
            if normalized and normalized not in seen:
                seen.add(normalized)
                names.append(claim.entity_name)
            if len(names) >= 5:
                break
        if not names:
            return snapshot
        verifier = getattr(self.map_provider, "verify_attractions", None)
        if not callable(verifier):
            # A provider that cannot perform the gate must not admit names.
            return snapshot
        resume_budget = getattr(self.map_provider, "resume_budget", None)
        if callable(resume_budget):
            # ``collect_sync`` and the optional knowledge gate use separate
            # asyncio.run bridges. Seed the request-local ContextVar with the
            # already consumed calls so the persisted total remains truthful.
            resume_budget(snapshot.calls_used)
        try:
            value = verifier(knowledge.city, tuple(names))
            if hasattr(value, "__await__"):
                value = asyncio.run(value)
            if not isinstance(value, PlanningProviderResult):
                return snapshot
        except Exception:
            return snapshot
        return PlanningMapSnapshot(
            attractions=snapshot.attractions,
            weather=snapshot.weather,
            knowledge_attractions=value,
        )

    def _build_knowledge_context(self, request: TripRequest) -> PlanningKnowledgeContext:
        if self.knowledge_repository is None:
            return PlanningKnowledgeContext.from_claims(city=request.city)
        return PlanningKnowledgeContext.from_repository(
            self.knowledge_repository,
            city=request.city,
        )

    @classmethod
    def _build_planning_context(
        cls,
        snapshot: PlanningMapSnapshot,
        knowledge: PlanningKnowledgeContext | None = None,
    ) -> dict[str, Any]:
        attractions = snapshot.attractions.planner_payload()
        attractions["data"] = [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in snapshot.attractions.data
        ]
        weather = snapshot.weather.planner_payload()
        weather["data"] = [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in snapshot.weather.data
        ]
        knowledge_facts = (
            snapshot.knowledge_attractions.planner_payload().get("data", [])
            if snapshot.knowledge_attractions is not None
            else []
        )
        if knowledge_facts:
            knowledge_names = list(dict.fromkeys(
                claim.entity_name for claim in (knowledge.attractions if knowledge else ())
            ))
            knowledge_by_id: dict[str, list[str]] = {}
            for item in knowledge_facts:
                if not isinstance(item, dict) or not item.get("id") or not item.get("name"):
                    continue
                poi_name = cls._normalized_name(str(item["name"]))
                matches = []
                for entity_name in knowledge_names:
                    entity = cls._normalized_name(entity_name)
                    shorter, longer = sorted((entity, poi_name), key=len)
                    if len(shorter) >= 3 and shorter in longer:
                        matches.append(entity_name)
                if len(matches) == 1:
                    knowledge_by_id[str(item["id"])] = matches

            combined: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for item in [*(attractions.get("data", []) or []), *knowledge_facts]:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                poi_id = str(item["id"])
                if poi_id in seen_ids:
                    continue
                seen_ids.add(poi_id)
                enriched = dict(item)
                if poi_id in knowledge_by_id:
                    enriched["knowledge_candidate"] = True
                    enriched["knowledge_entity_names"] = knowledge_by_id[poi_id]
                combined.append(enriched)
            attractions["data"] = combined
        return {
            "verified_attractions": attractions,
            "weather": weather,
            "knowledge": knowledge.prompt_dict() if knowledge is not None else {
                "attractions": [], "itinerary_tips": [], "restaurants": [],
            },
            "provider_call_budget": snapshot.call_budget,
            "provider_calls_used": snapshot.calls_used,
        }

    def _build_planner_query(
        self,
        request: TripRequest,
        context: dict[str, Any] | PlanningProviderResult[Any] | list[Any],
        weather: PlanningProviderResult[Any] | list[Any] | None = None,
        hotels: str | None = None,
    ) -> str:
        """Build a bounded JSON context; provider exception text never enters it."""
        if isinstance(context, dict) and "verified_attractions" in context:
            planning_context = context
        else:
            # Compatibility for local callers that supplied the old two strings.
            attraction_payload = self._safe_fact_payload(context, "attractions")
            weather_payload = self._safe_fact_payload(weather, "weather")
            planning_context = {
                "verified_attractions": attraction_payload,
                "weather": weather_payload,
                "knowledge": {
                    "attractions": [], "itinerary_tips": [], "restaurants": [],
                },
                "provider_call_budget": None,
                "provider_calls_used": None,
            }
        serialized = json.dumps(planning_context, ensure_ascii=False, sort_keys=True, default=str)
        serialized = self._limit_context(serialized)
        query = f"""请根据以下信息生成{request.city}的{request.travel_days}天旅行计划：

**基本信息:**
- 城市: {request.city}
- 日期: {request.start_date} 至 {request.end_date}
- 天数: {request.travel_days}天
- 交通方式: {request.transportation}
- 住宿偏好: {request.accommodation}
- 偏好: {', '.join(request.preferences) if request.preferences else '无'}

**可信规划上下文（仅可使用其中结构化事实）:**
{serialized}

**要求:**
1. 每天安排1-3个已验证景点；景点名称、地址和坐标必须来自 verified_attractions.data。
2. 天气只使用 weather.data；缺失日期必须写为 unknown。
3. knowledge.attractions 只是软推荐；只有同时出现在 verified_attractions.data 的景点才可输出。
4. knowledge.itinerary_tips 只是可选提示；不要把其中营业、价格、预约或季节信息当作事实。
5. knowledge.restaurants 为空且不用于本次输出；不要生成具体餐厅，所有 meals 必须为空数组。
6. 不要输出酒店搜索结果；hotel 字段可以省略。
7. 返回完整 JSON，日期和 day_index 必须覆盖整个请求区间。
"""
        if request.free_text_input:
            query += f"\n**额外要求:** {request.free_text_input}"
        return query

    @staticmethod
    def _safe_fact_payload(value: Any, purpose: str) -> dict[str, Any]:
        if isinstance(value, PlanningProviderResult):
            return value.planner_payload()
        if isinstance(value, list):
            data = [
                item.model_dump(mode="json") if hasattr(item, "model_dump") else item
                for item in value
            ]
            return {"status": "success", "source_ref": None, "captured_at": None, "data": data}
        # A raw transcript is not trusted planning context.  Preserve only an
        # explicit unknown marker for compatibility with old callers.
        return {"status": "unavailable", "source_ref": None, "captured_at": None, "data": [], "unknown": True}

    @staticmethod
    def _run_agent_without_history(agent: SimpleAgent, query: str) -> str:
        # Callers pass a newly-created agent for each request/window.  Clearing
        # a shared agent here would race with other plans that are using it.
        return agent.run(query)

    def _new_planner_agent(self) -> SimpleAgent:
        """Create an isolated conversation while sharing the stateless LLM client."""
        return SimpleAgent(
            name="行程规划专家",
            llm=self.llm,
            system_prompt=PLANNER_AGENT_PROMPT,
        )

    def _generate_plan(self, request: TripRequest, context: dict[str, Any]) -> TripPlan:
        """Keep the existing bounded-window behavior for long trips."""
        if request.travel_days <= PLANNER_CHUNK_DAYS:
            return self._generate_plan_window(request, context)

        plans: list[TripPlan] = []
        start = date.fromisoformat(request.start_date)
        end = date.fromisoformat(request.end_date)
        window_start = start
        while window_start <= end:
            window_end = min(window_start + timedelta(days=PLANNER_CHUNK_DAYS - 1), end)
            window_request = request.model_copy(
                update={
                    "start_date": window_start.isoformat(),
                    "end_date": window_end.isoformat(),
                    "travel_days": (window_end - window_start).days + 1,
                }
            )
            plans.append(self._generate_plan_window(window_request, context))
            window_start = window_end + timedelta(days=1)
        return self._merge_plan_windows(request, plans)

    def _generate_plan_window(self, request: TripRequest, context: dict[str, Any]) -> TripPlan:
        planner_query = self._build_planner_query(request, context)
        try:
            planner_response = self._run_agent_without_history(
                self._new_planner_agent(), planner_query
            )
            plan = self._parse_response(planner_response, request)
            plan = self._apply_verified_attractions(plan, context["verified_attractions"])
            plan = self._apply_verified_weather(plan, context["weather"], request)
            # Restaurant knowledge belongs to the later domain pipeline.  Do
            # not let a model turn the candidate snapshot into daily meals.
            plan = self._remove_planner_meals(plan)
            self._validate_plan(plan, request)
            return plan
        except TripPlanningError:
            raise
        except Exception as exc:
            raise TripPlanningError(
                "旅行计划生成失败，模型返回的数据不完整或格式无效",
                code="planner_output_invalid",
            ) from exc

    @staticmethod
    def _merge_plan_windows(request: TripRequest, plans: list[TripPlan]) -> TripPlan:
        if not plans:
            raise TripPlanningError("没有生成有效的行程窗口", code="planner_no_windows")
        days = []
        weather_by_date: dict[str, WeatherInfo] = {}
        suggestions: list[str] = []
        budgets: list[Budget] = []
        for plan in plans:
            day_offset = len(days)
            days.extend(day.model_copy(update={"day_index": day.day_index + day_offset}) for day in plan.days)
            for item in plan.weather_info:
                weather_by_date.setdefault(item.date, item)
            if plan.overall_suggestions.strip():
                suggestions.append(plan.overall_suggestions.strip())
            if plan.budget:
                budgets.append(plan.budget)
        budget = None
        if budgets:
            budget = Budget(
                total_attractions=sum(item.total_attractions for item in budgets),
                total_hotels=sum(item.total_hotels for item in budgets),
                total_meals=sum(item.total_meals for item in budgets),
                total_transportation=sum(item.total_transportation for item in budgets),
                total=sum(item.total for item in budgets),
            )
        merged = TripPlan(
            city=request.city,
            start_date=request.start_date,
            end_date=request.end_date,
            days=days,
            weather_info=list(weather_by_date.values()),
            overall_suggestions="\n\n".join(dict.fromkeys(suggestions)),
            budget=budget,
        )
        MultiAgentTripPlanner._validate_plan(merged, request)
        return merged

    @staticmethod
    def _limit_context(value: str, limit: int = MAX_PLANNER_CONTEXT_CHARS) -> str:
        text = str(value or "")
        return text if len(text) <= limit else text[:limit] + "\n[可信上下文已截断]"

    @staticmethod
    def _remove_planner_meals(plan: TripPlan) -> TripPlan:
        return plan.model_copy(
            update={
                "days": [day.model_copy(update={"meals": []}) for day in plan.days],
            }
        )

    def _parse_response(self, response: str, request: TripRequest) -> TripPlan:
        try:
            data = self._extract_json_object(response)
            data = self._normalize_planner_payload(data, request)
            trip_plan = TripPlan.model_validate(data)
            self._validate_plan(trip_plan, request)
            return trip_plan
        except TripPlanningError:
            raise
        except Exception as exc:
            raise TripPlanningError(
                "旅行计划生成失败，模型返回的数据不完整或格式无效",
                code="planner_output_invalid",
            ) from exc

    @staticmethod
    def _extract_json_object(response: str) -> dict:
        text = str(response or "").strip()
        decoder = json.JSONDecoder()
        for index, char in enumerate(text):
            if char != "{":
                continue
            try:
                value, _ = decoder.raw_decode(text[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
        raise ValueError("response does not contain a JSON object")

    @staticmethod
    def _normalize_planner_payload(data: dict[str, Any], request: TripRequest) -> dict[str, Any]:
        """Normalize only deterministic plan structure before Pydantic validation.

        This intentionally does not infer or repair attraction, weather,
        restaurant, or hotel facts.  It only supplies fields whose meaning is
        fixed by the request/schema and corrects day array bookkeeping.
        """
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        raw_days = data.get("days")
        if isinstance(raw_days, list):
            days: list[Any] = []
            start = date.fromisoformat(request.start_date)
            for index, raw_day in enumerate(raw_days):
                if not isinstance(raw_day, dict):
                    days.append(raw_day)
                    continue
                day = dict(raw_day)
                # Day order and requested date range are structural facts, not
                # provider facts; do not let a model's 1-based index leak into
                # the persisted plan.
                day["day_index"] = index
                day["date"] = (start + timedelta(days=index)).isoformat()
                if day.get("description") is None:
                    day["description"] = ""
                if day.get("transportation") is None:
                    day["transportation"] = request.transportation
                if day.get("accommodation") is None:
                    day["accommodation"] = request.accommodation
                if day.get("meals") is None:
                    day["meals"] = []
                days.append(day)
            normalized["days"] = days

        if data.get("overall_suggestions") is None:
            normalized["overall_suggestions"] = ""

        if "budget" in data:
            normalized["budget"] = MultiAgentTripPlanner._normalize_budget(data["budget"])
        return normalized

    @staticmethod
    def _normalize_budget(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        budget = dict(value)
        total_missing = "total" not in budget or budget.get("total") is None
        if not total_missing:
            return budget
        component_names = (
            "total_attractions",
            "total_hotels",
            "total_meals",
            "total_transportation",
        )
        values: list[int] = []
        for name in component_names:
            if name not in budget:
                continue
            value = budget[name]
            # Do not parse arbitrary strings or guess a malformed amount.
            if isinstance(value, bool):
                return None
            if isinstance(value, int):
                values.append(value)
                continue
            if isinstance(value, float) and math.isfinite(value) and value.is_integer():
                values.append(int(value))
                continue
            return None
        if not values:
            return None
        budget["total"] = sum(values)
        return budget

    @classmethod
    def _apply_verified_attractions(cls, plan: TripPlan, payload: dict[str, Any]) -> TripPlan:
        facts = payload.get("data") if isinstance(payload, dict) else []
        facts = facts if isinstance(facts, list) else []
        by_name: dict[str, list[dict[str, Any]]] = {}
        for item in facts:
            if not isinstance(item, dict) or not item.get("name") or not item.get("id"):
                continue
            by_name.setdefault(cls._normalized_name(str(item["name"])), []).append(item)
        updated_days = []
        for day in plan.days:
            updated_attractions = []
            for attraction in day.attractions:
                target = cls._normalized_name(attraction.name)
                matches = by_name.get(target, [])
                # Knowledge adoption and provider fact adoption both require
                # an exact normalized-name match to one unique POI.
                if len(matches) != 1:
                    raise TripPlanningError(
                        "模型输出包含未验证景点，行程未生成",
                        code="planner_attraction_unverified",
                    )
                fact = matches[0]
                updated_attractions.append(
                    attraction.model_copy(
                        update={
                            "name": fact.get("name") or attraction.name,
                            "address": fact.get("address") or attraction.address,
                            "location": Location.model_validate(
                                fact.get("location") or attraction.location.model_dump(mode="json")
                            ),
                            "category": fact.get("type") or attraction.category,
                            "poi_id": fact.get("id") or attraction.poi_id,
                        }
                    )
                )
            updated_days.append(day.model_copy(update={"attractions": updated_attractions}))
        return plan.model_copy(update={"days": updated_days})

    @classmethod
    def _determine_used_knowledge(
        cls,
        plan: TripPlan,
        knowledge: PlanningKnowledgeContext,
        attractions_payload: dict[str, Any],
    ) -> tuple[PlanningKnowledgeRef, ...]:
        """Prove adoption after provider validation; never mark prompt input used."""

        used: list[PlanningKnowledgeRef] = []
        facts = attractions_payload.get("data") if isinstance(attractions_payload, dict) else []
        facts_by_name: dict[str, list[dict[str, Any]]] = {}
        for item in facts if isinstance(facts, list) else []:
            if isinstance(item, dict) and item.get("name") and item.get("id"):
                facts_by_name.setdefault(cls._normalized_name(str(item["name"])), []).append(item)
        by_knowledge_name: dict[str, list[Any]] = {}
        for claim in knowledge.attractions:
            by_knowledge_name.setdefault(cls._normalized_name(claim.entity_name), []).append(claim)
        for day_index, day in enumerate(plan.days):
            for attraction_index, attraction in enumerate(day.attractions):
                target = cls._normalized_name(attraction.name)
                provider_matches = facts_by_name.get(target, [])
                fact = provider_matches[0] if len(provider_matches) == 1 else {}
                linked_names = fact.get("knowledge_entity_names", []) if isinstance(fact, dict) else []
                linked_keys = {
                    cls._normalized_name(str(name)) for name in linked_names if str(name).strip()
                }
                knowledge_matches = [
                    claim
                    for key, claims in by_knowledge_name.items()
                    if key == target or key in linked_keys
                    for claim in claims
                ]
                entity_ids = {claim.entity_id for claim in knowledge_matches}
                if (
                    len(provider_matches) != 1
                    or not attraction.poi_id
                    or str(attraction.poi_id) != str(provider_matches[0].get("id"))
                    or len(entity_ids) != 1
                ):
                    continue
                for claim in knowledge_matches:
                    used.append(
                        PlanningKnowledgeRef(
                            claim_id=claim.claim_id,
                            entity_type=claim.entity_type,
                            entity_id=claim.entity_id,
                            entity_name=claim.entity_name,
                            predicate=claim.predicate,
                            evidence_text=claim.evidence_text,
                            source_url=claim.source_url,
                            target_pointer=f"/days/{day_index}/attractions/{attraction_index}",
                            usage_basis="entity_recall",
                        )
                    )

        # Tip adoption is intentionally conservative.  Only an exact excerpt
        # or scalar value appearing in a persisted text field proves adoption;
        # model paraphrases remain considered-only.
        text_targets: list[tuple[str, str]] = [("/overall_suggestions", plan.overall_suggestions)]
        for day_index, day in enumerate(plan.days):
            text_targets.extend(
                [
                    (f"/days/{day_index}/description", day.description),
                    (f"/days/{day_index}/transportation", day.transportation),
                    (f"/days/{day_index}/accommodation", day.accommodation),
                ]
            )
        for claim in knowledge.itinerary_tips:
            phrases = [claim.evidence_text]
            if isinstance(claim.value, str):
                phrases.append(claim.value)
            elif isinstance(claim.value, list):
                phrases.extend(item for item in claim.value if isinstance(item, str))
            target_pointer = None
            for pointer, text in text_targets:
                text = str(text or "")
                if any(phrase and len(phrase.strip()) >= 2 and phrase.strip() in text for phrase in phrases):
                    target_pointer = pointer
                    break
            if target_pointer is None:
                continue
            used.append(
                PlanningKnowledgeRef(
                    claim_id=claim.claim_id,
                    entity_type=claim.entity_type,
                    entity_id=claim.entity_id,
                    entity_name=claim.entity_name,
                    predicate=claim.predicate,
                    evidence_text=claim.evidence_text,
                    source_url=claim.source_url,
                    target_pointer=target_pointer,
                    usage_basis="used_fact",
                )
            )
        # A stable de-duplication protects repeated attractions and repeated
        # claim mentions while retaining deterministic output order.
        deduped: list[PlanningKnowledgeRef] = []
        seen: set[tuple[str, str]] = set()
        for item in used:
            key = (item.claim_id, item.target_pointer)
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        return tuple(deduped)

    @staticmethod
    def _apply_verified_weather(plan: TripPlan, payload: dict[str, Any], request: TripRequest) -> TripPlan:
        facts = payload.get("data") if isinstance(payload, dict) else []
        by_date = {
            str(item.get("date")): WeatherInfo.model_validate(item)
            for item in (facts or [])
            if isinstance(item, dict) and item.get("date")
        }
        start = date.fromisoformat(request.start_date)
        weather = []
        for offset in range(request.travel_days):
            current = (start + timedelta(days=offset)).isoformat()
            weather.append(
                by_date.get(
                    current,
                    WeatherInfo(
                        date=current,
                        day_weather="unknown",
                        night_weather="unknown",
                        day_temp="unknown",
                        night_temp="unknown",
                        wind_direction="unknown",
                        wind_power="unknown",
                    ),
                )
            )
        return plan.model_copy(update={"weather_info": weather})

    @staticmethod
    def _normalized_name(value: str) -> str:
        normalized = unicodedata.normalize("NFKC", value).casefold()
        return "".join(re.findall(r"[0-9a-z\u4e00-\u9fff]+", normalized))

    @staticmethod
    def _validate_plan(plan: TripPlan, request: TripRequest) -> None:
        if len(plan.days) != request.travel_days:
            raise ValueError(f"计划只包含 {len(plan.days)} 天,期望 {request.travel_days} 天")
        start = date.fromisoformat(request.start_date)
        if plan.start_date != request.start_date or plan.end_date != request.end_date:
            raise ValueError("Plan dates do not match the requested date range")
        for index, day in enumerate(plan.days):
            expected_date = (start + timedelta(days=index)).isoformat()
            if day.day_index != index or day.date != expected_date:
                raise ValueError(f"第 {index + 1} 天的日期或索引不正确")
            if not day.attractions:
                raise ValueError(f"第 {index + 1} 天没有景点安排")
            for attraction in day.attractions:
                longitude = float(attraction.location.longitude)
                latitude = float(attraction.location.latitude)
                if not (
                    math.isfinite(longitude)
                    and math.isfinite(latitude)
                    and -180 <= longitude <= 180
                    and -90 <= latitude <= 90
                ):
                    raise ValueError(f"景点 {attraction.name} 的坐标无效")


_multi_agent_planner: MultiAgentTripPlanner | None = None


def get_trip_planner_agent() -> MultiAgentTripPlanner:
    global _multi_agent_planner
    if _multi_agent_planner is None:
        _multi_agent_planner = MultiAgentTripPlanner()
    return _multi_agent_planner
