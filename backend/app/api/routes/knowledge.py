"""Authenticated knowledge inbox, review, and recycle endpoints."""

from pathlib import Path
import json

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from ...models.knowledge import ClaimValue, DecisionType, EntityType, ItemStatus, JobType
from ...repositories.knowledge_decision_repository import (
    KnowledgeDecisionRepository,
    RecycledKnowledgeItemError,
)
from ...storage.knowledge_storage import ImageUpload, KnowledgeStorageError

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


class TextSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=200_000)
    source_url: AnyHttpUrl | None = None
    city_hint: str | None = Field(default=None, max_length=100)
    user_note: str | None = Field(default=None, max_length=2000)


class DecisionSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: DecisionType
    decided_value: ClaimValue | None = None
    reason: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def edit_requires_value(self) -> "DecisionSubmission":
        if self.decision == DecisionType.EDIT and self.decided_value is None:
            raise ValueError("编辑决定必须提供新值")
        return self


def _created_response(created) -> dict:
    return {"item_id": created.item_id, "status": created.status, "duplicate": created.duplicate}


@router.post("/items/text", status_code=status.HTTP_202_ACCEPTED)
def create_text(body: TextSubmission, request: Request) -> dict:
    created = request.app.state.knowledge_item_repository.create_text(
        body.text,
        source_url=str(body.source_url) if body.source_url else None,
        city_hint=body.city_hint,
        user_note=body.user_note,
    )
    return _created_response(created)


@router.post("/items/images", status_code=status.HTTP_202_ACCEPTED)
async def create_images(
    request: Request,
    files: list[UploadFile] = File(...),
    source_url: str | None = Form(default=None),
    city_hint: str | None = Form(default=None),
    user_note: str | None = Form(default=None),
) -> dict:
    settings = request.app.state.settings
    if not settings.knowledge_enable_image_upload:
        raise HTTPException(status_code=503, detail="截图入口尚未启用")
    if len(files) > settings.knowledge_image_max_count:
        raise HTTPException(status_code=413, detail="图片数量超过限制")
    uploads: list[ImageUpload] = []
    for file in files:
        content = await file.read(settings.knowledge_image_max_bytes + 1)
        uploads.append(ImageUpload(content, file.content_type))
    try:
        created = request.app.state.knowledge_item_repository.create_images(
            uploads, source_url=source_url, city_hint=city_hint, user_note=user_note
        )
    except KnowledgeStorageError as exc:
        raise HTTPException(status_code=413 if "exceeded" in exc.code or "large" in exc.code else 422, detail=str(exc)) from exc
    return _created_response(created)


@router.get("/items")
def list_items(
    request: Request,
    item_status: ItemStatus | None = Query(default=None, alias="status"),
    input_type: str | None = Query(default=None, pattern="^(text|images)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict:
    clauses, params = [], []
    if item_status:
        clauses.append("status = ?")
        params.append(item_status.value)
    if input_type:
        clauses.append("input_type = ?")
        params.append(input_type)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with request.app.state.database.connect() as connection:
        total = connection.execute("SELECT COUNT(*) FROM knowledge_items" + where, params).fetchone()[0]
        rows = connection.execute(
            "SELECT id, input_type, source_url, city_hint, status, failure_code, deleted_at, purge_after, created_at, updated_at "
            + "FROM knowledge_items" + where + " ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()
    return {"items": [dict(row) for row in rows], "total": total, "page": page, "page_size": page_size}


@router.get("/items/{item_id}")
def get_item(item_id: str, request: Request) -> dict:
    with request.app.state.database.connect() as connection:
        item = connection.execute("SELECT * FROM knowledge_items WHERE id = ?", (item_id,)).fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="资料条目不存在")
        jobs = connection.execute(
            "SELECT id, job_type, status, attempt_count, max_attempts, error_code, created_at, updated_at FROM knowledge_jobs WHERE item_id = ? ORDER BY created_at",
            (item_id,),
        ).fetchall()
        assets = connection.execute(
            "SELECT id, sequence_no, mime_type, byte_size, pixel_width, pixel_height FROM knowledge_assets WHERE item_id = ? ORDER BY sequence_no",
            (item_id,),
        ).fetchall()
        claims = connection.execute(
            """SELECT c.*, e.entity_type, e.canonical_name, e.city,
               (SELECT d.decision FROM knowledge_decisions d WHERE d.claim_id = c.id ORDER BY d.created_at DESC LIMIT 1) AS current_decision
               FROM knowledge_claims c JOIN knowledge_entities e ON e.id = c.entity_id
               WHERE c.item_id = ? ORDER BY c.created_at""",
            (item_id,),
        ).fetchall()
    safe_item = dict(item)
    safe_item.pop("content_hash", None)
    return {
        "item": safe_item,
        "jobs": [dict(row) for row in jobs],
        "assets": [{**dict(row), "url": f"/api/knowledge/assets/{row['id']}"} for row in assets],
        "claims": [dict(row) for row in claims],
    }


@router.get("/assets/{asset_id}")
def get_asset(asset_id: str, request: Request):
    with request.app.state.database.connect() as connection:
        row = connection.execute(
            """SELECT a.relative_path, a.mime_type FROM knowledge_assets a
               JOIN knowledge_items i ON i.id = a.item_id WHERE a.id = ?""",
            (asset_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="图片不存在")
    root = request.app.state.knowledge_storage.root.resolve()
    path = (root / row["relative_path"]).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(status_code=404, detail="图片不存在")
    return FileResponse(path, media_type=row["mime_type"], headers={"Cache-Control": "private, no-store"})


@router.delete("/items/{item_id}")
def recycle_item(item_id: str, request: Request) -> dict:
    purge_after = request.app.state.knowledge_item_repository.recycle(
        item_id, recycle_days=request.app.state.settings.knowledge_recycle_days
    )
    if purge_after is None:
        raise HTTPException(status_code=404, detail="资料条目不存在或已在回收站")
    return {"item_id": item_id, "status": "recycled", "purge_after": purge_after}


@router.post("/items/{item_id}/restore")
def restore_item(item_id: str, request: Request) -> dict:
    if not request.app.state.knowledge_item_repository.restore(item_id):
        raise HTTPException(status_code=404, detail="回收站中不存在该条目")
    return {"item_id": item_id, "restored": True}


@router.post("/items/{item_id}/retry", status_code=202)
def retry_item(item_id: str, request: Request) -> dict:
    with request.app.state.database.connect() as connection:
        item = connection.execute(
            "SELECT input_type, status FROM knowledge_items WHERE id = ?", (item_id,)
        ).fetchone()
    if item is None or item["status"] == "recycled":
        raise HTTPException(status_code=404, detail="资料条目不存在")
    if item["status"] != "failed":
        raise HTTPException(status_code=409, detail="只有处理失败的条目可以重试")
    job_type = JobType.OCR if item["input_type"] == "images" else JobType.EXTRACT
    job_id, created = request.app.state.knowledge_job_repository.enqueue(
        item_id, job_type, max_attempts=request.app.state.settings.knowledge_job_max_attempts
    )
    return {"job_id": job_id, "created": created}


@router.get("/reviews")
def list_reviews(request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)) -> dict:
    with request.app.state.database.connect() as connection:
        rows = connection.execute(
            """SELECT c.*, e.entity_type, e.canonical_name, e.city
               FROM knowledge_claims c JOIN knowledge_entities e ON e.id = c.entity_id
               JOIN knowledge_items i ON i.id = c.item_id
               WHERE c.policy_status = 'review_required'
                 AND i.status != 'recycled'
                 AND NOT EXISTS (SELECT 1 FROM knowledge_decisions d WHERE d.claim_id = c.id)
               ORDER BY c.created_at LIMIT ? OFFSET ?""",
            (page_size, (page - 1) * page_size),
        ).fetchall()
    return {"claims": [dict(row) for row in rows], "page": page, "page_size": page_size}


@router.post("/claims/{claim_id}/decisions", status_code=201)
def decide_claim(claim_id: str, body: DecisionSubmission, request: Request) -> dict:
    try:
        decision_id = request.app.state.knowledge_decision_repository.decide(
            claim_id, body.decision, decided_value=body.decided_value, reason=body.reason
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="声明不存在") from exc
    except RecycledKnowledgeItemError as exc:
        raise HTTPException(status_code=409, detail="该资料已回收，请先恢复后再审核") from exc
    return {"decision_id": decision_id, "claim_id": claim_id}


@router.get("/entities")
def list_entities(request: Request, entity_type: EntityType | None = None) -> dict:
    query = "SELECT * FROM knowledge_entities WHERE status != 'merged'"
    params = ()
    if entity_type:
        query += " AND entity_type = ?"
        params = (entity_type.value,)
    with request.app.state.database.connect() as connection:
        rows = connection.execute(query + " ORDER BY updated_at DESC", params).fetchall()
    return {"entities": [dict(row) for row in rows]}


@router.get("/entities/{entity_id}")
def get_entity(entity_id: str, request: Request) -> dict:
    with request.app.state.database.connect() as connection:
        entity = connection.execute("SELECT * FROM knowledge_entities WHERE id = ?", (entity_id,)).fetchone()
        if entity is None:
            raise HTTPException(status_code=404, detail="知识实体不存在")
        claims = connection.execute(
            """SELECT c.*,
               (SELECT d.decision FROM knowledge_decisions d WHERE d.claim_id = c.id ORDER BY d.created_at DESC LIMIT 1) AS decision,
               (SELECT d.decided_value_json FROM knowledge_decisions d WHERE d.claim_id = c.id ORDER BY d.created_at DESC LIMIT 1) AS decided_value_json
               FROM knowledge_claims c JOIN knowledge_items i ON i.id = c.item_id
               WHERE c.entity_id = ? AND i.status != 'recycled' ORDER BY c.created_at DESC""",
            (entity_id,),
        ).fetchall()
    return {"entity": dict(entity), "claims": [dict(row) for row in claims]}
