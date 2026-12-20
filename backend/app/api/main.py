"""FastAPI application factory."""

from collections import defaultdict, deque
from contextlib import asynccontextmanager
import asyncio
import json
import sys

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from ..config import Settings, get_settings, safe_config_summary
from ..db import Database
from ..repositories.session_repository import SessionRepository
from ..repositories.server_identity_repository import ServerIdentityRepository
from ..repositories.mobile_notebook_repository import MobileNotebookRepository
from ..repositories.mobile_inbox_repository import MobileInboxRepository
from ..repositories.trip_repository import TripRepository
from ..repositories.planning_repository import PlanningRunRepository
from ..repositories.planning_request_repository import PlanningRequestRepository
from ..repositories.knowledge_job_repository import KnowledgeJobRepository
from ..repositories.job_repository import JobRepository
from ..repositories.audit_repository import AuditRepository
from ..repositories.readiness_repository import ReadinessRepository
from ..repositories.restaurant_repository import RestaurantRepository
from ..repositories.ticket_repository import TicketRepository
from ..services.ticket_pipeline import TicketResearchPipeline
from ..adapters.extraction.ticket_rule_extractor import TicketRuleExtractor
from ..services.readiness_pipeline import ReadinessPipeline
from ..repositories.knowledge_item_repository import KnowledgeItemRepository
from ..repositories.knowledge_decision_repository import KnowledgeDecisionRepository
from ..repositories.knowledge_repository import KnowledgeRepository
from ..repositories.effective_knowledge_repository import EffectiveKnowledgeRepository
from ..storage.knowledge_storage import KnowledgeStorage
from ..storage.hotel_storage import HotelStorage
from ..services.knowledge_pipeline import DefaultKnowledgePipeline, PendingKnowledgePipeline
from ..services.ocr_service import OCRService
from ..adapters.ocr.vision_api import VisionAPIProvider
from ..adapters.extraction.knowledge_extractor import KnowledgeExtractor
from ..adapters.extraction.openai_compatible import OpenAIExtractionModel
from ..workers.job_worker import JobWorker
from ..services.job_dispatcher import JobDispatcher
from ..models.jobs import JobType
from ..services.trip_audit_pipeline import TripAuditPipeline
from ..services.planning_request_handler import PlanningRequestHandler
from ..repositories.hotel_session_repository import HotelSessionRepository
from ..repositories.hotel_city_core_repository import HotelCityCoreRepository
from ..repositories.hotel_import_repository import HotelImportRepository
from ..repositories.hotel_property_repository import HotelPropertyRepository
from ..repositories.hotel_decision_repository import HotelDecisionRepository
from ..services.hotel_import_pipeline import HotelImportPipeline
from ..services.hotel_evidence_service import HotelEvidenceService
from ..services.hotel_discovery_pipeline import HotelDiscoveryPipeline
from ..services.hotel_decision_pipeline import HotelDecisionPipeline
from ..repositories.hotel_list_repository import HotelListRepository
from ..repositories.hotel_shortlist_repository import HotelShortlistRepository
from ..services.hotel_image_tiler import HotelImageTiler
from ..services.hotel_list_pipeline import HotelListPipeline
from ..services.hotel_shortlist_service import HotelShortlistService
from ..services.hotel_detail_service import HotelDetailService
from ..adapters.extraction.hotel_list_extractor import HotelListCardExtractor
from ..adapters.extraction.hotel_extractor import HotelExtractor
from ..adapters.audit.official_page import SafeOfficialPageProvider
from ..adapters.audit.amap import AmapAuditProvider
from ..adapters.audit.public_search import DisabledPublicSearchProvider
from ..adapters.hotel.amap import HotelAmapProvider, HotelListAmapPrescreenProvider
from ..services.hotel_list_shortlist import HotelListShortlistPipeline
from ..services.hotel_thin_flow import HotelThinFlowService
from ..services.hotel_area_rules import propose_city_core_names
from ..services.hotel_itinerary_finalize import HotelItineraryFinalizeHandler
from ..adapters.restaurant.amap import RestaurantAmapProvider
from ..services.restaurant_research import RestaurantResearchPipeline
from ..services.restaurant_run_ensurer import RestaurantRunEnsurer
from ..services.restaurant_meal_projection import RestaurantMealProjectionService
from ..services.llm_service import get_llm
from ..services.amap_service import AmapService
from ..agents.trip_planner_agent import MultiAgentTripPlanner, get_trip_planner_agent
from .dependencies import require_session
from .routes import (
    auth,
    mobile,
    mobile_notebooks,
    mobile_inbox,
    knowledge,
    planning_requests,
    map as map_routes,
    poi,
    trip,
    trips,
    audits,
    hotels,
    hotel_lists,
    readiness,
    restaurants,
    tickets,
    web_map,
)
from .routes import hotel_thin_flow


def _configure_console_encoding() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


_configure_console_encoding()


class MobileNoStoreMiddleware:
    """Prevent caches from retaining mobile, queued, and map credential API data."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "")
        if scope.get("type") != "http" or not (
            path == "/api/mobile" or path.startswith("/api/mobile/")
            or path == "/api/trip/plan-requests"
            or path.startswith("/api/trip/plan-requests/")
            or path == "/api/map/runtime-config"
            or path == "/_AMapService" or path.startswith("/_AMapService/")
        ):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message) -> None:
            if message.get("type") == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() not in {b"cache-control", b"pragma"}
                ]
                headers.extend(
                    [(b"cache-control", b"no-store"), (b"pragma", b"no-cache")]
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_no_store)


def create_app(settings: Settings | None = None) -> FastAPI:
    selected = settings or get_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        warnings = selected.validate_runtime()
        database = Database(selected.app_data_dir)
        database.initialize()
        application.state.database = database
        application.state.server_identity_repository = ServerIdentityRepository(database)
        application.state.mobile_server_id = application.state.server_identity_repository.get_or_create()
        application.state.session_repository = SessionRepository(
            database, password=selected.app_access_password, server_id=application.state.mobile_server_id,
        )
        application.state.session_repository.revoke_unbound_sessions()
        application.state.mobile_notebook_repository = MobileNotebookRepository(database)
        application.state.trip_repository = TripRepository(database)
        application.state.planning_repository = PlanningRunRepository(database)
        application.state.planning_request_repository = PlanningRequestRepository(
            database, server_id=application.state.mobile_server_id
        )
        application.state.effective_knowledge_repository = EffectiveKnowledgeRepository(database)
        application.state.knowledge_job_repository = KnowledgeJobRepository(database)
        application.state.job_repository = JobRepository(database)
        application.state.audit_repository = AuditRepository(database)
        application.state.readiness_repository = ReadinessRepository(
            database, job_max_attempts=selected.readiness_job_max_attempts,
            user_action_limit=selected.readiness_user_action_limit,
        )
        application.state.restaurant_repository = RestaurantRepository(database)
        application.state.restaurant_run_ensurer = RestaurantRunEnsurer(
            application.state.restaurant_repository,
            application.state.trip_repository,
            enabled=selected.restaurant_enabled,
            max_recall=selected.restaurant_max_recall,
            max_external_calls=selected.restaurant_max_external_calls,
            max_attempts=selected.restaurant_job_max_attempts,
        )
        application.state.ticket_repository = TicketRepository(
            database, max_items=selected.ticket_max_items_per_run,
            job_max_attempts=selected.ticket_job_max_attempts,
        )
        application.state.hotel_config_snapshot = {
            "snapshot_ttl_hours": selected.hotel_snapshot_ttl_hours,
            "metro_walk_max_meters": selected.hotel_metro_walk_max_meters,
            "new_window_years": selected.hotel_new_window_years,
            "chain_window_years": selected.hotel_chain_window_years,
            "maturity_days": selected.hotel_new_maturity_days,
            "max_offers": selected.hotel_snapshot_max_offers,
            "price_advantage_ratio": selected.hotel_price_advantage_ratio,
            "commute_advantage_ratio": selected.hotel_commute_advantage_ratio,
            "area_commute_slack_ratio": selected.hotel_area_commute_slack_ratio,
            "max_external_calls": selected.hotel_max_external_calls,
            "route_cache_minutes": selected.hotel_route_cache_minutes,
            "brand_allowlist": [item.strip() for item in selected.hotel_brand_allowlist.split(",") if item.strip()],
            "departure_buffers": {
                "domestic_flight": selected.hotel_domestic_flight_buffer_minutes,
                "international_flight": selected.hotel_international_flight_buffer_minutes,
                "train": selected.hotel_train_buffer_minutes,
            },
        }
        knowledge_storage = KnowledgeStorage(
            selected.app_data_dir,
            max_bytes=selected.knowledge_image_max_bytes,
            max_count=selected.knowledge_image_max_count,
            max_pixels=selected.knowledge_image_max_pixels,
            quota_bytes=selected.knowledge_storage_quota_mb * 1024 * 1024,
        )
        application.state.knowledge_storage = knowledge_storage
        application.state.knowledge_item_repository = KnowledgeItemRepository(
            database, knowledge_storage, job_max_attempts=selected.knowledge_job_max_attempts
        )
        application.state.knowledge_decision_repository = KnowledgeDecisionRepository(database)
        hotel_storage = HotelStorage(
            selected.app_data_dir,
            max_bytes=selected.hotel_image_max_bytes,
            max_count=selected.hotel_image_max_count,
            max_pixels=selected.hotel_image_max_pixels,
            quota_bytes=selected.hotel_storage_quota_mb * 1024 * 1024,
        )
        application.state.hotel_storage = hotel_storage
        application.state.hotel_session_repository = HotelSessionRepository(
            database, application.state.trip_repository, job_max_attempts=selected.hotel_job_max_attempts
        )
        application.state.hotel_city_core_repository = HotelCityCoreRepository(database)
        application.state.hotel_thin_flow_service = HotelThinFlowService(
            database, application.state.trip_repository, application.state.hotel_session_repository,
            job_max_attempts=selected.hotel_job_max_attempts,
            restaurant_ensurer=application.state.restaurant_run_ensurer,
        )
        application.state.hotel_import_repository = HotelImportRepository(
            database, hotel_storage, job_max_attempts=selected.hotel_job_max_attempts,
            snapshot_ttl_hours=selected.hotel_snapshot_ttl_hours,
            max_offers=selected.hotel_snapshot_max_offers,
        )
        application.state.hotel_property_repository = HotelPropertyRepository(database)
        list_storage = HotelStorage(
            selected.app_data_dir,
            max_bytes=selected.hotel_image_max_bytes,
            max_count=selected.hotel_list_image_max_count,
            max_pixels=selected.hotel_image_max_pixels,
            quota_bytes=selected.hotel_storage_quota_mb * 1024 * 1024,
        )
        application.state.hotel_list_repository = HotelListRepository(
            database, list_storage,
            HotelImageTiler(
                tile_height=selected.hotel_list_tile_height_px,
                overlap=selected.hotel_list_tile_overlap_px,
                max_tiles=selected.hotel_list_max_tiles,
            ),
            job_max_attempts=selected.hotel_job_max_attempts,
        )
        application.state.mobile_inbox_repository = MobileInboxRepository(
            database,
            selected,
            server_id=application.state.mobile_server_id,
            knowledge_items=application.state.knowledge_item_repository,
            hotel_lists=application.state.hotel_list_repository,
        )
        application.state.hotel_shortlist_repository = HotelShortlistRepository(database)
        application.state.hotel_shortlist_service = HotelShortlistService(application.state.hotel_shortlist_repository)
        application.state.hotel_detail_service = HotelDetailService(
            application.state.hotel_import_repository, application.state.hotel_shortlist_repository
        )
        application.state.hotel_decision_repository = HotelDecisionRepository(
            database, job_max_attempts=selected.hotel_job_max_attempts
        )
        official_pages = SafeOfficialPageProvider(
            timeout_seconds=selected.audit_external_timeout_seconds,
            max_bytes=selected.audit_fetch_max_bytes,
            max_redirects=selected.audit_fetch_max_redirects,
        )
        application.state.hotel_evidence_service = HotelEvidenceService(
            application.state.hotel_property_repository, official_pages
        )
        purge_stop = asyncio.Event()

        async def purge_recycle_bin() -> None:
            while not purge_stop.is_set():
                await asyncio.to_thread(application.state.knowledge_item_repository.purge_expired)
                await asyncio.to_thread(application.state.hotel_import_repository.purge_expired)
                try:
                    await asyncio.wait_for(purge_stop.wait(), timeout=3600)
                except TimeoutError:
                    pass

        purge_task = asyncio.create_task(purge_recycle_bin(), name="knowledge-recycle-purge")
        ocr_primary_provider = None
        ocr_fallback_provider = None
        if selected.ocr_base_url and selected.ocr_api_key and selected.ocr_model_id:
            ocr_primary_provider = VisionAPIProvider(
                base_url=selected.ocr_base_url,
                api_key=selected.ocr_api_key,
                model_id=selected.ocr_model_id,
                timeout=selected.ocr_timeout,
            )
            if selected.ocr_fallback_model_id:
                ocr_fallback_provider = VisionAPIProvider(
                    base_url=selected.ocr_base_url,
                    api_key=selected.ocr_api_key,
                    model_id=selected.ocr_fallback_model_id,
                    timeout=selected.ocr_timeout,
                )
        pipeline = PendingKnowledgePipeline()
        extraction_model = None
        if selected.extraction_base_url and selected.extraction_api_key and selected.extraction_model_id:
            extraction_model = OpenAIExtractionModel(
                base_url=selected.extraction_base_url,
                api_key=selected.extraction_api_key,
                model_id=selected.extraction_model_id,
                timeout=selected.extraction_timeout,
                max_output_tokens=selected.extraction_max_output_tokens,
                thinking_mode=selected.extraction_thinking_mode,
            )
        if selected.knowledge_worker_enabled:
            if extraction_model is None:
                raise ValueError("启用知识 Worker 时缺少显式 EXTRACTION_* 配置")
            ocr_service = None
            if selected.knowledge_enable_image_upload:
                if ocr_primary_provider is None:
                    raise ValueError("启用知识截图入口时缺少显式 OCR_* 配置")
                ocr_service = OCRService(
                    database,
                    ocr_primary_provider,
                    knowledge_storage.root,
                    ocr_fallback_provider,
                )
            pipeline = DefaultKnowledgePipeline(
                item_repository=application.state.knowledge_item_repository,
                job_repository=application.state.knowledge_job_repository,
                knowledge_repository=KnowledgeRepository(database),
                extractor=KnowledgeExtractor(extraction_model),
                ocr_service=ocr_service,
                max_attempts=selected.knowledge_job_max_attempts,
            )
        dispatcher = JobDispatcher()
        planning_request_handler = PlanningRequestHandler(
            application.state.planning_request_repository,
            application.state.trip_repository,
            planner_factory=lambda: application.state.trip_planner_factory(),
            call_budget=selected.planning_max_external_calls,
            restaurant_ensurer=application.state.restaurant_run_ensurer,
        )
        dispatcher.register(JobType.TRIP_PLAN, planning_request_handler.process)

        async def knowledge_handler(job):
            await pipeline.process(application.state.knowledge_job_repository._from_job(job))
        dispatcher.register(JobType.KNOWLEDGE_OCR, knowledge_handler)
        dispatcher.register(JobType.KNOWLEDGE_EXTRACT, knowledge_handler)
        dispatcher.register(JobType.KNOWLEDGE_PURGE, knowledge_handler)
        amap_service = AmapService(api_key=selected.amap_api_key) if selected.amap_api_key else None
        dispatcher.register(
            JobType.TRIP_AUDIT,
            TripAuditPipeline(
                application.state.audit_repository,
                application.state.trip_repository,
                knowledge_repository=EffectiveKnowledgeRepository(database),
                amap=AmapAuditProvider(
                    amap_service, poi_ttl_days=selected.audit_poi_ttl_days
                ) if amap_service else None,
                public_search=DisabledPublicSearchProvider(),
                official_pages=official_pages,
                walk_max_meters=selected.audit_walk_max_meters,
                normal_load_minutes=selected.audit_normal_load_minutes,
                blocking_load_minutes=selected.audit_blocking_load_minutes,
                day_window_minutes=selected.audit_day_window_minutes,
                max_external_calls=selected.audit_max_external_calls,
            ).process,
        )
        restaurant_provider = RestaurantAmapProvider(amap_service)
        restaurant_meal_projector = RestaurantMealProjectionService(
            database, application.state.trip_repository
        )
        restaurant_pipeline = RestaurantResearchPipeline(
            application.state.restaurant_repository,
            application.state.trip_repository,
            restaurant_provider,
            max_external_calls=selected.restaurant_max_external_calls,
            max_recall=selected.restaurant_max_recall,
            area_radius_meters=selected.restaurant_area_radius_meters,
            area_min_pois=selected.restaurant_area_min_pois,
            extraction_model=extraction_model,
            meal_projector=restaurant_meal_projector,
        )
        application.state.restaurant_provider = restaurant_provider
        dispatcher.register(JobType.RESTAURANT_RESEARCH, restaurant_pipeline.process)
        if selected.ticket_enabled:
            async def ticket_handler(job):
                await asyncio.to_thread(TicketResearchPipeline(application.state.ticket_repository, extractor=TicketRuleExtractor(extraction_model) if extraction_model is not None else TicketRuleExtractor(), lead_days=selected.ticket_default_check_lead_days, max_external_calls=selected.ticket_max_external_calls, dynamic_ttl_days=selected.ticket_dynamic_ttl_days).run, job.target_id)
            dispatcher.register(JobType.TICKET_RESEARCH, ticket_handler)
        if selected.readiness_enabled:
            dispatcher.register(
                JobType.READINESS_GENERATE,
                ReadinessPipeline(
                    application.state.readiness_repository,
                    lead_days=selected.readiness_default_check_lead_days,
                    max_actions=selected.readiness_max_actions_per_run,
                    timezone_name=selected.readiness_timezone,
                ).process,
            )
        amap_provider = HotelAmapProvider(amap_service)
        hotel_list_shortlist_pipeline = HotelListShortlistPipeline(
            application.state.hotel_list_repository,
            application.state.hotel_shortlist_repository,
            HotelListAmapPrescreenProvider(
                database, application.state.hotel_property_repository, amap_provider
            ),
            max_external_calls=selected.hotel_max_external_calls,
            price_ratio=selected.hotel_list_price_signal_ratio,
            area_slack_ratio=selected.hotel_list_area_commute_slack_ratio,
        )
        hotel_ocr_provider = ocr_primary_provider if selected.hotel_enable_image_upload else None
        hotel_ocr_fallback_provider = (
            ocr_fallback_provider if selected.hotel_enable_image_upload else None
        )

        async def unavailable_hotel_import(job):
            from ..services.knowledge_pipeline import PipelineError
            application.state.hotel_import_repository.mark_failed(
                job.target_id, "pipeline_stage_unavailable", "酒店抽取模型尚未配置"
            )
            raise PipelineError("pipeline_stage_unavailable", "酒店抽取模型尚未配置", retryable=False)

        if extraction_model is not None:
            hotel_import_pipeline = HotelImportPipeline(
                application.state.hotel_import_repository,
                HotelExtractor(extraction_model, max_offers=selected.hotel_snapshot_max_offers),
                ocr_provider=hotel_ocr_provider,
                ocr_fallback_provider=hotel_ocr_fallback_provider,
            )
            dispatcher.register(JobType.HOTEL_OCR, hotel_import_pipeline.process)
            dispatcher.register(JobType.HOTEL_EXTRACT, hotel_import_pipeline.process)
            if selected.hotel_list_enabled and ocr_primary_provider is not None:
                hotel_list_pipeline = HotelListPipeline(
                    application.state.hotel_list_repository,
                    HotelListCardExtractor(extraction_model),
                    ocr_provider=ocr_primary_provider,
                    ocr_fallback_provider=ocr_fallback_provider,
                )

                async def hotel_list_process(job):
                    await hotel_list_pipeline.process(job)
                    result = application.state.hotel_list_repository.merge_for_batch(job.target_id)
                    application.state.hotel_list_repository.save_merge_result(
                        job.target_id, result
                    )

                dispatcher.register(JobType.HOTEL_LIST_PROCESS, hotel_list_process)
        else:
            dispatcher.register(JobType.HOTEL_OCR, unavailable_hotel_import)
            dispatcher.register(JobType.HOTEL_EXTRACT, unavailable_hotel_import)
        async def hotel_list_shortlist(job):
            with database.connect() as connection:
                acknowledged = connection.execute(
                    "SELECT partial_ack_hash FROM hotel_list_batches WHERE id=?", (job.target_id,)
                ).fetchone()
            try:
                with database.connect() as connection:
                    thin = connection.execute(
                        """SELECT s.config_snapshot FROM hotel_list_batches b
                           JOIN hotel_search_sessions s ON s.id=b.session_id
                          WHERE b.id=?""", (job.target_id,)
                    ).fetchone()
                is_thin = False
                if thin is not None:
                    try:
                        is_thin = bool(json.loads(thin["config_snapshot"] or "{}").get("thin_flow_compat"))
                    except (TypeError, ValueError):
                        is_thin = False
                if is_thin:
                    await hotel_list_shortlist_pipeline.build_thin(job.target_id, job_id=job.id)
                else:
                    await hotel_list_shortlist_pipeline.build(
                        job.target_id,
                        partial_acknowledged=bool(acknowledged and acknowledged["partial_ack_hash"]),
                    )
            except Exception as exc:
                retryable = bool(getattr(exc, "retryable", False))
                will_retry = retryable and job.attempt_count < job.max_attempts
                # A stale leased worker is expected after a user edits and
                # reconfirms names.  Its JobWorker.fail call will observe
                # cancel_requested and finish the old job as cancelled; the
                # current batch belongs to the newer confirmation and must
                # not be overwritten by this old worker.
                stale = str(getattr(exc, "code", "")) == "thin_enrichment_stale"
                if not will_retry and not stale:
                    application.state.hotel_list_repository.mark_shortlist_failure(
                        job.target_id,
                        str(getattr(exc, "code", "hotel_list_shortlist_failed")),
                        str(exc) if getattr(exc, "code", None) else "酒店短名单任务执行失败",
                        funnel=getattr(exc, "funnel", None),
                        expected_job_id=job.id,
                    )
                raise
        dispatcher.register(JobType.HOTEL_LIST_SHORTLIST, hotel_list_shortlist)
        dispatcher.register(
            JobType.HOTEL_ITINERARY_FINALIZE,
            HotelItineraryFinalizeHandler(
                database, application.state.trip_repository, get_llm,
                restaurant_repository=application.state.restaurant_repository,
                restaurant_provider=restaurant_provider,
                restaurant_max_external_calls=min(selected.restaurant_max_external_calls, 9),
                restaurant_ensurer=application.state.restaurant_run_ensurer,
            ).process,
        )
        dispatcher.register(
            JobType.HOTEL_DISCOVER,
            HotelDiscoveryPipeline(
                application.state.hotel_session_repository,
                amap_provider,
                core_repository=application.state.hotel_city_core_repository,
                core_proposer=lambda city: propose_city_core_names(get_llm(), city),
                max_external_calls=selected.hotel_max_external_calls,
                walk_fallback_max_meters=selected.audit_walk_max_meters,
            ).process,
        )
        dispatcher.register(
            JobType.HOTEL_DECIDE,
            HotelDecisionPipeline(
                application.state.hotel_decision_repository,
                application.state.hotel_property_repository,
                amap_provider,
            ).process,
        )
        job_worker = JobWorker(
            application.state.job_repository, dispatcher,
            poll_seconds=selected.knowledge_worker_poll_seconds,
            lease_seconds=selected.knowledge_job_lease_seconds,
        )
        application.state.job_worker = job_worker
        application.state.knowledge_worker = job_worker
        worker_enabled = selected.job_worker_enabled if selected.job_worker_enabled is not None else (
            selected.knowledge_worker_enabled or selected.audit_enabled or selected.hotel_enabled
            or selected.readiness_enabled or selected.restaurant_enabled or selected.ticket_enabled
        )
        if worker_enabled:
            job_worker.start()
        application.state.login_failures = defaultdict(deque)
        print(f"运行配置: {safe_config_summary(selected)}")
        for warning in warnings:
            print(f"配置警告: {warning}")
        try:
            yield
        finally:
            purge_stop.set()
            await purge_task
            if worker_enabled:
                await job_worker.stop()

    application = FastAPI(
        title=selected.app_name,
        version=selected.app_version,
        description="行旅计划本地旅行规划 API",
        docs_url="/docs" if selected.docs_enabled else None,
        redoc_url="/redoc" if selected.docs_enabled else None,
        openapi_url="/openapi.json" if selected.docs_enabled else None,
        lifespan=lifespan,
    )
    application.state.settings = selected
    # Keep the app-local planner bound to the app-local database. The global
    # health singleton remains for compatibility, while generated runs must
    # read and persist knowledge against this TestClient/server's database.
    planner_holder: dict[str, MultiAgentTripPlanner] = {}

    def app_trip_planner_factory() -> MultiAgentTripPlanner:
        if "planner" not in planner_holder:
            planner_holder["planner"] = MultiAgentTripPlanner(
                knowledge_repository=application.state.effective_knowledge_repository,
                planning_repository=application.state.planning_repository,
                settings=selected,
            )
        return planner_holder["planner"]

    application.state.trip_planner_factory = app_trip_planner_factory
    application.add_middleware(
        CORSMiddleware,
        allow_origins=selected.get_cors_origins_list(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.add_middleware(MobileNoStoreMiddleware)
    application.include_router(auth.router, prefix="/api")
    application.include_router(mobile.router, prefix="/api")
    application.include_router(mobile_notebooks.router, prefix="/api")
    application.include_router(mobile_inbox.router, prefix="/api")
    protected = [Depends(require_session)]
    application.include_router(planning_requests.router, prefix="/api", dependencies=protected)
    application.include_router(trip.router, prefix="/api", dependencies=protected)
    application.include_router(trips.router, prefix="/api", dependencies=protected)
    application.include_router(poi.router, prefix="/api", dependencies=protected)
    application.include_router(map_routes.router, prefix="/api", dependencies=protected)
    application.include_router(web_map.router, dependencies=protected)
    application.include_router(knowledge.router, prefix="/api", dependencies=protected)
    application.include_router(audits.router, prefix="/api", dependencies=protected)
    application.include_router(hotels.router, prefix="/api", dependencies=protected)
    application.include_router(hotel_lists.router, prefix="/api", dependencies=protected)
    application.include_router(hotel_thin_flow.router, prefix="/api", dependencies=protected)
    application.include_router(readiness.router, prefix="/api", dependencies=protected)
    application.include_router(restaurants.router, prefix="/api", dependencies=protected)
    application.include_router(tickets.router, prefix="/api", dependencies=protected)

    @application.get("/")
    async def root():
        if selected.is_production:
            return FileResponse(selected.app_frontend_dist / "index.html")
        return {"name": selected.app_name, "version": selected.app_version, "status": "running"}

    @application.get("/health")
    async def health() -> dict[str, object]:
        job_worker = getattr(application.state, "job_worker", None)
        return {
            "status": "healthy",
            "service": selected.app_name,
            "version": selected.app_version,
            "capabilities": {
                "audit_enabled": selected.audit_enabled,
                "restaurant_enabled": selected.restaurant_enabled,
                "ticket_enabled": selected.ticket_enabled,
                "readiness_enabled": selected.readiness_enabled,
                "hotel_thin_flow_enabled": selected.hotel_thin_flow_enabled,
                "trip_plan_async": bool(job_worker and job_worker.is_running),
            },
        }

    if selected.is_production:
        assets_dir = selected.app_frontend_dist / "assets"
        if assets_dir.is_dir():
            application.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        @application.get("/{frontend_path:path}", include_in_schema=False)
        async def spa_fallback(frontend_path: str):
            if frontend_path.startswith("api/") or frontend_path in {"docs", "redoc", "openapi.json"}:
                raise HTTPException(status_code=404, detail="Not Found")
            if "." in frontend_path.rsplit("/", 1)[-1]:
                raise HTTPException(status_code=404, detail="Static asset not found")
            return FileResponse(selected.app_frontend_dist / "index.html")

    return application


app = create_app()
