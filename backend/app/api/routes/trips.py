from fastapi import APIRouter, HTTPException, Request

from ...db import CorruptDataError, UnsupportedSchemaError
from ...models.schemas import PlanningMetadata, TripPlanResponse
from ...services.trip_public_projection import public_trip_plan
from ...services.hotel_selection_projection import selected_hotel_metadata

router = APIRouter(prefix="/trips", tags=["已保存行程"])


@router.get("/{trip_id}/versions")
def list_versions(trip_id: str, request: Request):
    current = request.app.state.trip_repository.get_current_snapshot(trip_id)
    if current is None:
        raise HTTPException(status_code=404, detail="行程不存在")
    return [{"trip_id": item.trip_id, "trip_version_id": item.version_id, "version_no": item.version_no, "parent_version_id": item.parent_version_id, "plan_hash": item.plan_hash, "created_at": item.created_at, "is_current": item.version_id == current.version_id} for item in request.app.state.trip_repository.list_versions(trip_id)]


@router.get("/{trip_id}/versions/{version_id}")
def get_version(trip_id: str, version_id: str, request: Request):
    snapshot = request.app.state.trip_repository.get_version(trip_id, version_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="行程版本不存在")
    return {"trip_id": snapshot.trip_id, "trip_version_id": snapshot.version_id, "version_no": snapshot.version_no, "parent_version_id": snapshot.parent_version_id, "plan_hash": snapshot.plan_hash, "data": public_trip_plan(snapshot.plan)}


@router.get("/{trip_id}", response_model=TripPlanResponse)
def get_trip(trip_id: str, request: Request) -> TripPlanResponse:
    try:
        snapshot = request.app.state.trip_repository.get_current_snapshot(trip_id)
    except (CorruptDataError, UnsupportedSchemaError) as exc:
        raise HTTPException(status_code=500, detail="已保存行程不可读取") from exc
    if snapshot is None:
        raise HTTPException(status_code=404, detail="行程不存在")
    planning = None
    planning_repo = getattr(request.app.state, "planning_repository", None)
    if snapshot.legacy:
        planning = PlanningMetadata(
            status="legacy",
            legacy=True,
            trip_version_id=snapshot.version_id,
        )
    elif planning_repo is not None:
        run = (
            planning_repo.get(snapshot.planning_run_id)
            if snapshot.planning_run_id
            else planning_repo.for_trip(trip_id, version_id=snapshot.version_id)
        )
        if run is not None:
            planning = PlanningMetadata.model_validate(run.as_dict())
    return TripPlanResponse(
        success=True,
        message="行程读取成功",
        trip_id=trip_id,
        data=public_trip_plan(snapshot.plan),
        planning=planning,
        hotel_selection=selected_hotel_metadata(request.app.state.database, snapshot),
    )
