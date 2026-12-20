"""旅行规划API路由"""

import asyncio
import inspect
from fastapi import APIRouter, HTTPException, Request
from ...models.schemas import (
    TripRequest,
    TripPlan,
    TripPlanResponse,
    ErrorResponse
)
from ...models.planning import PlanningResult, PlanningRunStatus
from ...agents.trip_planner_agent import TripPlanningError, get_trip_planner_agent
from ...repositories.restaurant_repository import RestaurantConflictError

router = APIRouter(prefix="/trip", tags=["旅行规划"])


def _enqueue_default_restaurant_run(request: Request, trip_id: str) -> None:
    """Start the lightweight restaurant job after a TripVersion commits.

    This is intentionally best-effort: a restaurant worker/provider outage
    must never roll back an otherwise valid itinerary.  The idempotency key is
    bound to the immutable version, so retries or duplicate UI requests reuse
    one run/job pair.
    """

    ensurer = getattr(request.app.state, "restaurant_run_ensurer", None)
    if ensurer is not None:
        ensurer.ensure_current(trip_id)
        return
    settings = getattr(request.app.state, "settings", None)
    if not settings or not getattr(settings, "restaurant_enabled", False):
        return
    repository = getattr(request.app.state, "restaurant_repository", None)
    trips = getattr(request.app.state, "trip_repository", None)
    if repository is None or trips is None:
        return
    snapshot = trips.get_current_snapshot(trip_id)
    if snapshot is None:
        return
    try:
        repository.create_run_with_job(
            trip_id=trip_id,
            trip_version_id=snapshot.version_id,
            trip_version_no=snapshot.version_no,
            plan_hash=snapshot.plan_hash,
            preferences={},
            config={
                "mode": "meal_options_v1",
                "max_recall": getattr(settings, "restaurant_max_recall", 30),
                "automatic": True,
            },
            provider_budget={
                "max_external_calls": min(
                    int(getattr(settings, "restaurant_max_external_calls", 24)), 24
                ),
            },
            idempotency_key=f"auto-restaurant:{snapshot.version_id}",
            max_attempts=getattr(settings, "restaurant_job_max_attempts", 2),
        )
    except RestaurantConflictError:
        # A concurrent newer version or identical request is harmless; the
        # committed itinerary remains the source of truth.
        return
    except Exception as exc:  # pragma: no cover - defensive operational guard
        print(f"⚠️ 自动餐厅建议任务未创建: {type(exc).__name__}")


def _enqueue_default_restaurant_run_best_effort(request: Request, trip_id: str) -> None:
    """Do not let post-commit enrichment change a saved trip's outcome."""

    try:
        _enqueue_default_restaurant_run(request, trip_id)
    except Exception as exc:  # pragma: no cover - defensive operational guard
        print(f"⚠️ 自动餐厅建议任务未创建: {type(exc).__name__}")


@router.post(
    "/plan",
    response_model=TripPlanResponse,
    summary="生成旅行计划",
    description="根据用户输入的旅行需求,生成详细的旅行计划"
)
async def plan_trip(payload: TripRequest, request: Request):
    """
    生成旅行计划

    Args:
        request: 旅行请求参数

    Returns:
        旅行计划响应
    """
    try:
        print(f"\n{'='*60}")
        print(f"📥 收到旅行规划请求:")
        print(f"   城市: {payload.city}")
        print(f"   日期: {payload.start_date} - {payload.end_date}")
        print(f"   天数: {payload.travel_days}")
        print(f"{'='*60}\n")

        # The trusted planner records provider attempts before binding its
        # successful output to a TripVersion.  Compatibility test agents may
        # still expose only the old plan_trip method.
        print("🔄 获取可信规划系统实例...")
        agent = request.app.state.trip_planner_factory()

        planner_method = getattr(agent, "plan_trip_with_metadata", None)
        planning_repo = getattr(request.app.state, "planning_repository", None)
        if callable(planner_method) and planning_repo is not None:
            settings = request.app.state.settings
            run = planning_repo.start(
                payload, call_budget=settings.planning_max_external_calls
            )
            run_calls_used = 0

            def invoke_planner():
                value = planner_method(payload, run_id=run.id)
                if inspect.isawaitable(value):
                    return asyncio.run(value)
                return value

            trip_id = None
            try:
                print("🚀 开始生成可信旅行计划...")
                result = await asyncio.to_thread(invoke_planner)
                if not isinstance(result, PlanningResult):
                    raise TripPlanningError(
                        "可信规划器未返回结构化结果",
                        code="planning_result_invalid",
                        run_id=run.id,
                    )
                run_calls_used = result.calls_used
                if result.knowledge_context is not None:
                    # The real planner persists this before its LLM call; the
                    # idempotent write also supports compatibility test agents
                    # and keeps the route as the final persistence boundary.
                    planning_repo.record_knowledge_snapshot(
                        run.id, result.knowledge_context.to_snapshot()
                    )
                planning_repo.record_results(run.id, result.sources)
                trip_plan = TripPlan.model_validate(result.plan)
                trip_id = request.app.state.trip_repository.save(
                    trip_plan,
                    planning_run_id=run.id,
                    planning_status=result.status.value,
                    planning_calls_used=result.calls_used,
                    planning_summary={"sources": result.source_dicts()},
                    planning_error_code=result.error_code,
                    planning_knowledge_used_refs=result.knowledge_used_refs,
                )
            except TripPlanningError as exc:
                sources = tuple(getattr(exc, "sources", ()) or ())
                if sources:
                    planning_repo.record_results(run.id, sources)
                planning_repo.finish(
                    run.id,
                    status=PlanningRunStatus.FAILED,
                    calls_used=int(getattr(exc, "calls_used", 0) or 0),
                    error_code=getattr(exc, "code", "trip_planning_failed"),
                    summary={"sources": [item.public_dict() for item in sources]},
                )
                print(f"❌ 旅行计划未生成: {getattr(exc, 'code', 'trip_planning_failed')}")
                raise HTTPException(
                    status_code=502,
                    detail={
                        "error_code": getattr(exc, "code", "trip_planning_failed"),
                        "message": "可信景点或规划服务不可用，未保存行程",
                    },
                ) from exc
            except Exception as exc:
                # Provider-attempt persistence and TripRepository.save are in
                # the trusted boundary.  Finish the run even when either
                # fails; TripRepository.save itself is transactional, so no
                # half-written trip is exposed.
                try:
                    planning_repo.finish(
                        run.id,
                        status=PlanningRunStatus.FAILED,
                        calls_used=run_calls_used,
                        error_code="planning_persistence_failed",
                        summary={"sources": []},
                    )
                except Exception:
                    pass
                print("❌ 可信规划持久化失败: planning_persistence_failed")
                raise HTTPException(
                    status_code=500,
                    detail={
                        "error_code": "planning_persistence_failed",
                        "message": "行程生成或来源记录失败，未保存行程",
                    },
                ) from exc

            # Saving the trip, bound planning run, and used-knowledge refs is
            # the commit point. Nothing below may change that run to FAILED.
            # Restaurant enrichment and response metadata are optional follow-up
            # work and degrade independently if they fail.
            _enqueue_default_restaurant_run_best_effort(request, trip_id)
            try:
                planning = planning_repo.get(run.id)
            except Exception as exc:  # pragma: no cover - defensive operational guard
                print(f"⚠️ 已保存行程的规划元数据读取失败: {type(exc).__name__}")
                planning = None
            try:
                planning_payload = planning.as_dict() if planning else None
            except Exception as exc:  # pragma: no cover - defensive operational guard
                print(f"⚠️ 已保存行程的规划元数据序列化失败: {type(exc).__name__}")
                planning_payload = None
            print("✅ 可信旅行计划生成成功,准备返回响应\n")
            success_message = (
                "旅行计划生成成功"
                if result.status == PlanningRunStatus.SUCCESS
                else "旅行计划生成成功（部分来源不可用）"
            )
            try:
                return TripPlanResponse(
                    success=True,
                    message=success_message,
                    trip_id=trip_id,
                    data=trip_plan,
                    planning=planning_payload,
                )
            except Exception as exc:  # pragma: no cover - defensive operational guard
                # Optional provenance must not make a committed itinerary look
                # unsuccessful if its response projection is malformed.
                print(f"⚠️ 已保存行程的规划响应降级: {type(exc).__name__}")
                return TripPlanResponse(
                    success=True,
                    message=success_message,
                    trip_id=trip_id,
                    data=trip_plan,
                )

        # Compatibility path for local test doubles and non-core experiments.
        print("🚀 开始生成旅行计划...")
        trip_plan = TripPlan.model_validate(
            await asyncio.to_thread(agent.plan_trip, payload)
        )
        trip_id = request.app.state.trip_repository.save(trip_plan)
        _enqueue_default_restaurant_run_best_effort(request, trip_id)

        print("✅ 旅行计划生成成功,准备返回响应\n")

        return TripPlanResponse(
            success=True,
            message="旅行计划生成成功",
            trip_id=trip_id,
            data=trip_plan
        )

    except HTTPException:
        raise
    except TripPlanningError as e:
        print(f"❌ 旅行计划未生成: {getattr(e, 'code', 'trip_planning_failed')}")
        raise HTTPException(
            status_code=502,
            detail={"error_code": getattr(e, "code", "trip_planning_failed"), "message": str(e)}
        ) from e
    except Exception as e:
        print(f"❌ 生成旅行计划失败: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail="行程生成或保存失败")


@router.get(
    "/health",
    summary="健康检查",
    description="检查旅行规划服务是否正常"
)
async def health_check():
    """健康检查"""
    try:
        # 检查Agent是否可用
        agent = get_trip_planner_agent()
        
        return {
            "status": "healthy",
            "service": "trip-planner",
            "agent_name": agent.agent.name,
            "tools_count": len(agent.agent.list_tools())
        }
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"服务不可用: {str(e)}"
        )

