"""Mobile-only notebook backup and durable receipt endpoints."""

import hashlib
import json

from fastapi import APIRouter, Request, Response, status
from pydantic import ValidationError
from uuid import UUID

from ...models.mobile_notebook import (
    MAX_NOTEBOOK_PAYLOAD_BYTES,
    MobileNotebook,
    MobileNotebookWire,
)
from ...repositories.mobile_notebook_repository import (
    MobileNotebookConflict,
    MobileNotebookInvalid,
    MobileNotebookNotFound,
    MobileNotebookServerMismatch,
    MobileNotebookSessionInvalid,
    MobileNotebookSourceMismatch,
    MobileNotebookStoredInvalid,
    parse_json_no_duplicates,
)
from .mobile import (
    _ensure_enabled,
    _error,
    _no_store,
    _valid_mobile_session,
)


router = APIRouter(prefix="/mobile", tags=["移动端个人记录备份"])
MAX_RAW_BODY_BYTES = 4 * 1024 * 1024


def _path_uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST) from None


def _map_repository_error(exc: Exception) -> None:
    if isinstance(exc, MobileNotebookSessionInvalid):
        raise _error("mobile_session_invalid", status.HTTP_401_UNAUTHORIZED) from None
    if isinstance(exc, MobileNotebookServerMismatch):
        raise _error("mobile_server_mismatch", status.HTTP_409_CONFLICT) from None
    if isinstance(exc, MobileNotebookConflict):
        raise _error("mobile_notebook_conflict", status.HTTP_409_CONFLICT) from None
    if isinstance(exc, MobileNotebookSourceMismatch):
        raise _error("mobile_notebook_source_mismatch", status.HTTP_409_CONFLICT) from None
    if isinstance(exc, MobileNotebookNotFound):
        raise _error("mobile_notebook_not_found", status.HTTP_404_NOT_FOUND) from None
    if isinstance(exc, MobileNotebookStoredInvalid):
        raise _error("mobile_notebook_invalid", status.HTTP_500_INTERNAL_SERVER_ERROR) from None
    if isinstance(exc, MobileNotebookInvalid):
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST) from None
    raise exc


async def _read_bounded_body(request: Request) -> bytes:
    length_header = request.headers.get("content-length")
    if length_header is not None:
        try:
            if int(length_header) > MAX_RAW_BODY_BYTES:
                raise _error("mobile_notebook_too_large", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        except ValueError:
            raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST) from None

    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_RAW_BODY_BYTES:
                raise _error(
                    "mobile_notebook_too_large",
                    status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                )
            chunks.append(chunk)
    except Exception as exc:
        from fastapi import HTTPException

        if isinstance(exc, HTTPException):
            raise
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST) from None
    return b"".join(chunks)


def _parse_wire(raw_body: bytes) -> tuple[MobileNotebookWire, MobileNotebook, str]:
    try:
        outer = parse_json_no_duplicates(raw_body.decode("utf-8"))
        wire = MobileNotebookWire.model_validate(outer)
        payload_bytes = wire.payload_json.encode("utf-8")
        if len(payload_bytes) > MAX_NOTEBOOK_PAYLOAD_BYTES:
            raise OverflowError
        if hashlib.sha256(payload_bytes).hexdigest() != wire.payload_sha256:
            raise ValueError("payload_hash_mismatch")
        payload = MobileNotebook.model_validate(parse_json_no_duplicates(wire.payload_json))
        return wire, payload, wire.payload_json
    except OverflowError:
        raise _error("mobile_notebook_too_large", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE) from None
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, TypeError, ValueError, ValidationError):
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST) from None


@router.post("/trips/{trip_id}/notebooks/{notebook_id}/revisions/{revision}")
async def save_mobile_notebook_revision(
    trip_id: str,
    notebook_id: str,
    revision: str,
    request: Request,
    response: Response,
) -> dict[str, object]:
    _no_store(response)
    _ensure_enabled(request)
    _, session = _valid_mobile_session(request)
    canonical_trip_id = _path_uuid(trip_id)
    canonical_notebook_id = _path_uuid(notebook_id)
    try:
        numeric_revision = int(revision)
    except ValueError:
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST) from None
    if numeric_revision < 1 or numeric_revision > 9_007_199_254_740_991:
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST)

    raw_body = await _read_bounded_body(request)
    _, notebook, payload_json = _parse_wire(raw_body)
    try:
        receipt = request.app.state.mobile_notebook_repository.store_revision(
            token_hash=session["token_hash"],
            trip_id=canonical_trip_id,
            notebook_id=canonical_notebook_id,
            revision=numeric_revision,
            notebook=notebook,
            payload_json=payload_json,
            payload_sha256=hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
        )
    except (
        MobileNotebookConflict,
        MobileNotebookInvalid,
        MobileNotebookNotFound,
        MobileNotebookServerMismatch,
        MobileNotebookSessionInvalid,
        MobileNotebookSourceMismatch,
    ) as exc:
        _map_repository_error(exc)
    return receipt.model_dump(mode="json")


@router.get("/trips/{trip_id}/notebooks/{notebook_id}/revisions/{revision}/receipt")
def get_mobile_notebook_receipt(
    trip_id: str,
    notebook_id: str,
    revision: str,
    request: Request,
    response: Response,
) -> dict[str, object]:
    _no_store(response)
    _ensure_enabled(request)
    _valid_mobile_session(request)
    canonical_trip_id = _path_uuid(trip_id)
    canonical_notebook_id = _path_uuid(notebook_id)
    try:
        numeric_revision = int(revision)
    except ValueError:
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST) from None
    if numeric_revision < 1 or numeric_revision > 9_007_199_254_740_991:
        raise _error("mobile_notebook_invalid", status.HTTP_400_BAD_REQUEST)
    try:
        receipt = request.app.state.mobile_notebook_repository.get_receipt(
            trip_id=canonical_trip_id,
            notebook_id=canonical_notebook_id,
            revision=numeric_revision,
        )
    except (MobileNotebookInvalid, MobileNotebookNotFound) as exc:
        _map_repository_error(exc)
    return receipt.model_dump(mode="json")
