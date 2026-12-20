"""Mobile-only M3 draft intake, durable receipt, and read-only status APIs."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, status

from ...repositories.mobile_inbox_repository import MobileInboxError, MobileInboxStoredInvalid
from .mobile import _ensure_enabled, _error, _no_store, _valid_mobile_session
from ...models.mobile_inbox import MAX_RAW_BODY_BYTES


router = APIRouter(prefix="/mobile/inbox", tags=["移动端资料收件箱"])


def _canonical_uuid(value: str) -> str:
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise _error("mobile_inbox_invalid", status.HTTP_400_BAD_REQUEST) from None
    if str(parsed) != value:
        raise _error("mobile_inbox_invalid", status.HTTP_400_BAD_REQUEST)
    return value


async def _read_bounded_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_RAW_BODY_BYTES:
                raise _error("mobile_inbox_too_large", status.HTTP_413_CONTENT_TOO_LARGE)
        except ValueError:
            raise _error("mobile_inbox_invalid", status.HTTP_400_BAD_REQUEST) from None
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_RAW_BODY_BYTES:
                raise _error("mobile_inbox_too_large", status.HTTP_413_CONTENT_TOO_LARGE)
            chunks.append(chunk)
    except HTTPException:
        raise
    except Exception:
        raise _error("mobile_inbox_invalid", status.HTTP_400_BAD_REQUEST) from None
    return b"".join(chunks)


def _raise_repository_error(exc: MobileInboxError) -> None:
    if isinstance(exc, MobileInboxStoredInvalid):
        raise _error("mobile_inbox_invalid", status.HTTP_500_INTERNAL_SERVER_ERROR) from None
    statuses = {
        "mobile_session_invalid": status.HTTP_401_UNAUTHORIZED,
        "mobile_server_mismatch": status.HTTP_409_CONFLICT,
        "mobile_inbox_invalid": status.HTTP_400_BAD_REQUEST,
        "mobile_inbox_too_large": status.HTTP_413_CONTENT_TOO_LARGE,
        "mobile_inbox_disabled": status.HTTP_503_SERVICE_UNAVAILABLE,
        "mobile_inbox_conflict": status.HTTP_409_CONFLICT,
        "mobile_inbox_context_stale": status.HTTP_409_CONFLICT,
        "mobile_inbox_not_found": status.HTTP_404_NOT_FOUND,
    }
    raise _error(exc.code, statuses.get(exc.code, status.HTTP_400_BAD_REQUEST)) from None


@router.get("/options")
def get_options(request: Request, response: Response) -> dict:
    _no_store(response)
    _ensure_enabled(request)
    _valid_mobile_session(request)
    result = request.app.state.mobile_inbox_repository.options()
    return result.model_dump(mode="json")


@router.post("/drafts/{draft_id}")
async def submit_draft(draft_id: str, request: Request, response: Response) -> dict:
    _no_store(response)
    _ensure_enabled(request)
    _, session = _valid_mobile_session(request)
    canonical_draft_id = _canonical_uuid(draft_id)
    raw_body = await _read_bounded_body(request)
    try:
        receipt = request.app.state.mobile_inbox_repository.submit(
            token_hash=session["token_hash"], raw_body=raw_body,
            expected_draft_id=canonical_draft_id,
        )
    except MobileInboxError as exc:
        _raise_repository_error(exc)
    return receipt.model_dump(mode="json")


@router.get("/drafts/{draft_id}/receipt")
def get_receipt(draft_id: str, request: Request, response: Response) -> dict:
    _no_store(response)
    _ensure_enabled(request)
    _valid_mobile_session(request)
    canonical_draft_id = _canonical_uuid(draft_id)
    try:
        receipt = request.app.state.mobile_inbox_repository.get_receipt(
            canonical_draft_id, server_id=request.app.state.mobile_server_id
        )
    except MobileInboxError as exc:
        _raise_repository_error(exc)
    return receipt.model_dump(mode="json")


@router.get("/drafts/{draft_id}/status")
def get_status(draft_id: str, request: Request, response: Response) -> dict:
    _no_store(response)
    _ensure_enabled(request)
    _valid_mobile_session(request)
    canonical_draft_id = _canonical_uuid(draft_id)
    try:
        result = request.app.state.mobile_inbox_repository.get_status(
            canonical_draft_id, server_id=request.app.state.mobile_server_id
        )
    except MobileInboxError as exc:
        _raise_repository_error(exc)
    return result.model_dump(mode="json")
