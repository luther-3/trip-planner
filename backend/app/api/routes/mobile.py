"""Mobile companion connection endpoints, isolated from web-cookie auth."""

from datetime import datetime, timedelta, timezone
import hashlib
import secrets

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from .auth import (
    clear_login_failures,
    login_attempts_limited,
    password_matches,
    record_login_failure,
)
from ...services.mobile_snapshot_reader import (
    MobileSnapshotInvalid,
    MobileSnapshotNotFound,
    MobileSnapshotReader,
    MobileSnapshotTooLarge,
)

router = APIRouter(prefix="/mobile", tags=["移动端连接"])
PROTOCOL_VERSION = 1
_MOBILE_TOKEN_NAMESPACE = b"trip-planner/mobile-bearer/v1\0"


class ConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=1, max_length=1024)
    expected_server_id: str | None = Field(default=None, max_length=64)


def hash_mobile_token(token: str) -> str:
    """Use a domain-separated digest so web cookies cannot cross-authenticate."""
    return hashlib.sha256(_MOBILE_TOKEN_NAMESPACE + token.encode("utf-8")).hexdigest()


def _error(code: str, status_code: int) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"error_code": code},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _ensure_enabled(request: Request) -> None:
    if not request.app.state.settings.mobile_enabled:
        raise _error("mobile_disabled", status.HTTP_503_SERVICE_UNAVAILABLE)


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        return None
    return parts[1]


def _valid_mobile_session(request: Request) -> tuple[str, dict[str, str]]:
    token = _bearer_token(request)
    if token is None:
        raise _error("mobile_session_invalid", status.HTTP_401_UNAUTHORIZED)
    session = request.app.state.session_repository.get_valid(
        hash_mobile_token(token), datetime.now(timezone.utc)
    )
    if session is None:
        raise _error("mobile_session_invalid", status.HTTP_401_UNAUTHORIZED)
    return token, session


@router.post("/connect")
def connect(payload: ConnectRequest, request: Request, response: Response) -> dict[str, object]:
    _no_store(response)
    _ensure_enabled(request)
    if login_attempts_limited(request):
        raise _error("mobile_rate_limited", status.HTTP_429_TOO_MANY_REQUESTS)

    settings = request.app.state.settings
    if not password_matches(payload.password, settings.app_access_password):
        record_login_failure(request)
        raise _error("mobile_auth_failed", status.HTTP_401_UNAUTHORIZED)

    clear_login_failures(request)
    server_id = request.app.state.mobile_server_id
    if payload.expected_server_id is not None and payload.expected_server_id != server_id:
        raise _error("mobile_server_mismatch", status.HTTP_409_CONFLICT)

    raw_token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=settings.app_session_days)
    request.app.state.session_repository.create(
        hash_mobile_token(raw_token), now, expires_at
    )
    return {
        "server_id": server_id,
        "protocol_version": PROTOCOL_VERSION,
        "access_token": raw_token,
        "expires_at": expires_at.isoformat(),
    }


@router.get("/session")
def session(request: Request, response: Response) -> dict[str, object]:
    _no_store(response)
    _ensure_enabled(request)
    _, stored = _valid_mobile_session(request)
    return {
        "server_id": request.app.state.mobile_server_id,
        "protocol_version": PROTOCOL_VERSION,
        "expires_at": stored["expires_at"],
    }


@router.post("/disconnect")
def disconnect(request: Request, response: Response) -> dict[str, bool]:
    _no_store(response)
    _ensure_enabled(request)
    token, _ = _valid_mobile_session(request)
    request.app.state.session_repository.revoke(hash_mobile_token(token))
    return {"disconnected": True}


@router.get("/trips")
def list_mobile_trips(
    request: Request,
    response: Response,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, object]:
    _no_store(response)
    _ensure_enabled(request)
    _valid_mobile_session(request)
    try:
        result = MobileSnapshotReader(request.app.state.database).list_trips(
            server_id=request.app.state.mobile_server_id,
            offset=offset,
            limit=limit,
        )
    except MobileSnapshotInvalid:
        raise _error("mobile_snapshot_invalid", status.HTTP_500_INTERNAL_SERVER_ERROR) from None
    return result.model_dump(mode="json")


@router.get("/trips/{trip_id}/versions/{version_id}/snapshot")
def get_mobile_snapshot(
    trip_id: str,
    version_id: str,
    request: Request,
    response: Response,
) -> dict[str, object]:
    _no_store(response)
    _ensure_enabled(request)
    _valid_mobile_session(request)
    try:
        wire = MobileSnapshotReader(request.app.state.database).snapshot(
            server_id=request.app.state.mobile_server_id,
            trip_id=trip_id,
            version_id=version_id,
            readiness_enabled=request.app.state.settings.readiness_enabled,
            ticket_enabled=request.app.state.settings.ticket_enabled,
        )
    except MobileSnapshotNotFound:
        raise _error("mobile_snapshot_not_found", status.HTTP_404_NOT_FOUND) from None
    except MobileSnapshotTooLarge:
        raise _error("mobile_snapshot_too_large", 413) from None
    except MobileSnapshotInvalid:
        raise _error("mobile_snapshot_invalid", status.HTTP_500_INTERNAL_SERVER_ERROR) from None
    return wire.model_dump(mode="json")
