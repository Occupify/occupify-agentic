import asyncio
import hashlib
import json
from typing import Any

from fastapi import APIRouter, Depends, File, Header, Response, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_recent_logs, subscribe_logs, unsubscribe_logs
from app.core.responses import success_response
from app.core.security import CurrentUser, get_current_user
from app.db.models import ChatSession
from app.db.session import get_db_session
from app.documents.extract import extract_pdf_text, validate_upload_file
from app.memory.service import MemoryService
from app.privacy.gate import clean
from app.state.task_progress import TaskProgressManager

router = APIRouter(prefix="/ai/dev", tags=["dev"])


async def _trace_owner(session_id, user, db):
    from app.features.project_drafts.routing import SessionWorkflowResolver

    if get_settings().APP_ENV not in {"local", "test"}:
        raise AppError(404, "Endpoint not found.", "NOT_FOUND")
    if user.role not in {"USER", "ROLE_USER"}:
        raise AppError(403, "An authenticated Occupify user is required", "USER_REQUIRED")
    await SessionWorkflowResolver(db, user.user_id).resolve(session_id)


@router.get("/uc5-traces")
async def uc5_traces(
    sessionId: str,
    response: Response,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
):
    from app.features.project_drafts.trace import owned_runs, retention

    await _trace_owner(sessionId, user, db)
    response.headers["Cache-Control"] = "no-store"
    runs = owned_runs(user.user_id, sessionId)
    return success_response(
        {
            "runs": [{k: v for k, v in r.items() if k != "events"} for r in runs],
            "retention": retention(),
        }
    )


@router.get("/uc5-traces/{run_id}")
async def uc5_trace(
    run_id: str,
    sessionId: str,
    response: Response,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
):
    from app.db.models import (
        ProjectDraft,
        ProjectDraftChange,
        ProjectDraftPreview,
        ProjectDraftTurnReceipt,
    )
    from app.features.project_drafts.trace import owned_runs, retention, sanitize

    await _trace_owner(sessionId, user, db)  # BEFORE content/store or durable trace reads.
    response.headers["Cache-Control"] = "no-store"
    runs = owned_runs(user.user_id, sessionId, run_id)
    if not runs:
        raise AppError(
            404,
            "Trace not captured here or expired after restart/retention.",
            "UC5_TRACE_NOT_CAPTURED",
        )
    trace = runs[0]
    persisted = {"status": "not_committed", "changes": [], "message": None}
    if trace["receipt_id"]:
        receipt = await db.scalar(
            select(ProjectDraftTurnReceipt)
            .join(ProjectDraft)
            .where(
                ProjectDraftTurnReceipt.id == trace["receipt_id"],
                ProjectDraft.session_id == sessionId,
                ProjectDraft.owner_id == user.user_id,
            )
        )
        if receipt:
            changes = await db.scalars(
                select(ProjectDraftChange)
                .where(
                    ProjectDraftChange.draft_id == receipt.draft_id,
                    ProjectDraftChange.receipt_id == receipt.id,
                )
                .order_by(ProjectDraftChange.revision)
            )
            persisted.update(
                status=receipt.execution_status,
                receipt_id=receipt.id,
                revision_before=receipt.revision_before,
                revision_after=receipt.revision_after,
                changes=[c for row in changes for c in row.changes],
                original_run_id=receipt.outcome_metadata.get("run_id"),
                render_hash=receipt.render_hash,
                browser_read_ack=False,
            )
            version = (
                receipt.outcome_metadata.get("preview_version")
                or receipt.outcome_metadata.get("confirmed_preview_version")
                or receipt.outcome_metadata.get("export_preview_version")
                or receipt.outcome_metadata.get("core_preview_version")
            )
            creation_id = receipt.outcome_metadata.get("core_creation_id")
            if creation_id:
                creation = await db.scalar(
                    select(ProjectDraftTurnReceipt).where(
                        ProjectDraftTurnReceipt.id == creation_id,
                        ProjectDraftTurnReceipt.draft_id == receipt.draft_id,
                        ProjectDraftTurnReceipt.request_key.like("core-create:%"),
                    )
                )
                if creation:
                    persisted["core_creation"] = {
                        k: v for k, v in creation.outcome_metadata.items() if k != "creation_code"
                    }
            if version:
                preview = await db.get(ProjectDraftPreview, (receipt.draft_id, version))
                if preview:
                    persisted["preview"] = {
                        "version": preview.version,
                        "content_hash": preview.content_hash,
                        "source_revision": preview.source_revision,
                        "bound_revision": preview.bound_revision,
                        "snapshot": preview.snapshot,
                    }
            if receipt.revision_before != receipt.revision_after and not persisted["changes"]:
                trace["capture_status"] = "partial"
                persisted["history_status"] = "missing"
            if receipt.message_id:
                from app.db.models import ChatMessage

                message = await db.scalar(
                    select(ChatMessage).where(
                        ChatMessage.id == receipt.message_id,
                        ChatMessage.session_id == sessionId,
                        ChatMessage.user_id == user.user_id,
                        ChatMessage.role == "assistant",
                    )
                )
                if message:
                    persisted["message"] = {
                        "id": message.id,
                        "status": message.status,
                        "text": message.display_text,
                    }
                    persisted["proof_status"] = (
                        "verified"
                        if (
                            message.status == "complete"
                            and message.run_id == receipt.outcome_metadata.get("run_id")
                            and hashlib.sha256(message.display_text.encode()).hexdigest()
                            == receipt.render_hash
                        )
                        else "inconsistent"
                    )
                else:
                    persisted["proof_status"] = "missing"
                if persisted.get("proof_status") != "verified":
                    trace["capture_status"] = "partial"
        else:
            persisted["status"] = "receipt_not_found"
            trace["capture_status"] = "partial"
    trace.update(persisted=sanitize(persisted), retention=retention())
    return success_response(trace)


@router.post("/cv-preview")
async def cv_preview(file: UploadFile = File(...)):
    settings = get_settings()
    if settings.APP_ENV not in ("local", "test"):
        raise AppError(404, "Endpoint not found.", "NOT_FOUND")

    filename = file.filename or "cv.pdf"
    content, page_count = await validate_upload_file(file)
    raw_text, pages, extractor_used = await asyncio.to_thread(extract_pdf_text, content)
    cleaned_text, removed = clean(raw_text, source="cv_preview", is_file=True)

    return success_response(
        {
            "filename": filename,
            "pageCount": page_count,
            "extractor": extractor_used,
            "removedCounts": removed,
            "cleanedText": cleaned_text,
        }
    )


@router.get("/logs")
async def get_logs(
    limit: int = 200,
    sessionId: str | None = None,
):
    settings = get_settings()
    if settings.APP_ENV not in ("local", "test"):
        raise AppError(404, "Endpoint not found.", "NOT_FOUND")

    limit = max(1, min(1000, limit))
    entries = get_recent_logs(limit=limit, session_id=sessionId)
    return success_response(data=entries)


@router.get("/logs/stream")
async def stream_logs(sessionId: str | None = None):
    settings = get_settings()
    if settings.APP_ENV not in ("local", "test"):
        raise AppError(404, "Endpoint not found.", "NOT_FOUND")

    q, sub = subscribe_logs()

    async def event_generator():
        try:
            while True:
                try:
                    entry = await asyncio.wait_for(
                        q.get(), timeout=float(settings.CHAT_STREAM_HEARTBEAT_S)
                    )
                    if sessionId and entry.get("session_id") != sessionId:
                        continue
                    data_str = json.dumps(entry, ensure_ascii=False)
                    yield f"event: log\ndata: {data_str}\n\n"
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            unsubscribe_logs(sub)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/state/{session_id}")
async def get_session_state(
    session_id: str,
    x_user_id: str | None = Header(None, alias="x-user-id"),
    db: AsyncSession = Depends(get_db_session),
):
    settings = get_settings()
    if settings.APP_ENV not in ("local", "test"):
        raise AppError(404, "Endpoint not found.", "NOT_FOUND")

    chat_sess = None
    latest_cp = None
    history_cps = []
    state_mgr = TaskProgressManager(db)
    mem_svc = MemoryService(db)

    if session_id and session_id not in ("new", "current"):
        stmt = select(ChatSession).where(ChatSession.id == session_id)
        res = await db.execute(stmt)
        chat_sess = res.scalar_one_or_none()
        latest_cp = await state_mgr.get_latest_checkpoint(session_id)
        history_cps = await state_mgr.get_checkpoint_history(session_id)

    user_id = (
        (chat_sess.user_id if chat_sess else None)
        or (latest_cp.user_id if latest_cp else None)
        or x_user_id
    )
    if not latest_cp and user_id:
        latest_cp = await state_mgr.get_latest_user_checkpoint(user_id)

    active_memory_items: list[dict[str, Any]] = []
    if user_id:
        active_mem = await mem_svc.get_active_memory(user_id)
        active_memory_items = [m.model_dump(mode="json") for m in active_mem.items]

    return success_response(
        data={
            "session_id": session_id,
            "latest_checkpoint": latest_cp.model_dump(mode="json") if latest_cp else None,
            "checkpoints_history": [cp.model_dump(mode="json") for cp in history_cps],
            "active_user_memory": active_memory_items,
        }
    )


@router.delete("/state/{session_id}")
async def delete_session_state(
    session_id: str,
    x_user_id: str | None = Header(None, alias="x-user-id"),
    db: AsyncSession = Depends(get_db_session),
):
    settings = get_settings()
    if settings.APP_ENV not in ("local", "test"):
        raise AppError(404, "Endpoint not found.", "NOT_FOUND")

    state_mgr = TaskProgressManager(db)
    mem_svc = MemoryService(db)

    user_id = x_user_id
    if session_id and session_id not in ("new", "current"):
        stmt = select(ChatSession).where(ChatSession.id == session_id)
        res = await db.execute(stmt)
        chat_sess = res.scalar_one_or_none()
        if chat_sess and not user_id:
            user_id = chat_sess.user_id

    mem_count = 0
    cp_count = 0
    if user_id:
        mem_count = await mem_svc.clear_user_memory(user_id)
        cp_count = await state_mgr.clear_user_checkpoints(user_id)

    return success_response(
        data={
            "deleted": True,
            "session_id": session_id,
            "user_id": user_id,
            "memory_cleared_count": mem_count,
            "checkpoints_cleared_count": cp_count,
        }
    )
