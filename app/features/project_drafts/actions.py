"""Read-only affordances for three UC5 chat commands; never grant publication authority."""

import hashlib

from sqlalchemy import select

from app.core.errors import AppError
from app.core.logging import log_step
from app.db.models import ChatMessage, ProjectDraftTurnReceipt
from app.features.chat.schemas import DraftChatAction
from app.features.project_drafts.creation import CreationRepository, offer_text
from app.features.project_drafts.routing import SessionWorkflowResolver, WorkflowKind


async def actions_for_messages(db, user, session_id, message_ids):
    try:
        return await _actions_for_messages(db, user, session_id, message_ids)
    except AppError:
        raise  # Never turn an ownership/access denial into a content response.
    except Exception as exc:
        # Affordances are optional. A read failure after delivery must not hide
        # a committed confirmation/publication or encourage a fresh request.
        log_step("uc5_v2.chat_actions.lookup_failed", error_type=type(exc).__name__)
        return {}


async def _actions_for_messages(db, user, session_id, message_ids):
    """Owner guards precede content reads; availability is rechecked on every response/history read."""
    if not message_ids or user.role not in {"USER", "ROLE_USER"}:
        return {}
    if await SessionWorkflowResolver(db, user.user_id).resolve(session_id) != WorkflowKind.DRAFT:
        return {}
    repo = CreationRepository(db, user)
    try:
        state = await repo.get(session_id)
        preview = state.active_preview
        if not preview:
            return {}
        await repo.preview(state, display=True)  # immutable body/date/currentness/display guards

        async def delivered(mid, *, receipt_id=None, operation=None, expected_text=None):
            if not mid or mid not in message_ids:
                return False
            message = await db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == mid,
                    ChatMessage.session_id == session_id,
                    ChatMessage.user_id == user.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
            )
            if not message or (expected_text is not None and message.display_text != expected_text):
                return False
            rows = (
                await db.scalars(
                    select(ProjectDraftTurnReceipt).where(
                        ProjectDraftTurnReceipt.draft_id == state.draft_id,
                        ProjectDraftTurnReceipt.message_id == mid,
                        ProjectDraftTurnReceipt.execution_status == "DELIVERED",
                        ProjectDraftTurnReceipt.revision_after == state.revision,
                    )
                )
            ).all()
            return any(
                (receipt_id is None or r.id == receipt_id)
                and (
                    operation is None
                    or r.outcome_metadata.get("core_creation_operation") == operation
                )
                and r.outcome_metadata.get("run_id") == message.run_id
                and r.render_hash == hashlib.sha256(message.display_text.encode()).hexdigest()
                for r in rows
            )

        def action(mid, kind, label, command):
            return {
                mid: [
                    DraftChatAction(
                        kind=kind,
                        label=label,
                        command=command,
                        sessionId=session_id,
                        messageId=mid,
                        previewVersion=preview.version,
                        previewHash=preview.content_hash,
                        revision=state.revision,
                    )
                ]
            }

        if state.stage == "READY_FOR_REVIEW":
            mid = preview.display_message_id
            if await delivered(mid):
                creation = await repo.record(state)
                if creation and creation.outcome_metadata.get("core_status") != "OFFERED":
                    return {}
                return action(
                    mid,
                    "create_project",
                    "Tạo bản nháp lên Core",
                    "TẠO PROJECT THẬT " + preview.confirmation_code,
                )
            return {}
        if state.stage != "CONFIRMED_DRAFT":
            return {}
        await repo.export(session_id)
        creation = await repo.record(state)
        if creation is None:
            confirmation = state.active_confirmation
            receipt = await db.get(
                ProjectDraftTurnReceipt, confirmation.receipt_id, populate_existing=True
            )
            mid = receipt.message_id if receipt else preview.display_message_id
            if mid and await delivered(mid):
                return action(
                    mid,
                    "create_project",
                    "Tạo bản nháp lên Core",
                    "TẠO PROJECT THẬT " + preview.confirmation_code,
                )
            return {}
        meta = creation.outcome_metadata
        if meta.get("core_status") != "OFFERED":
            return {}  # SENT/ATTEMPTING/UNKNOWN/NOT_ROUTED never offer a new publish click
        rows = (
            await db.scalars(
                select(ProjectDraftTurnReceipt)
                .where(
                    ProjectDraftTurnReceipt.draft_id == state.draft_id,
                    ProjectDraftTurnReceipt.execution_status == "DELIVERED",
                    ProjectDraftTurnReceipt.revision_after == state.revision,
                )
                .order_by(ProjectDraftTurnReceipt.created_at.desc())
            )
        ).all()
        for r in rows:
            if r.outcome_metadata.get("core_creation_id") == creation.id and await delivered(
                r.message_id, receipt_id=r.id, operation="offer", expected_text=offer_text(meta)
            ):
                return action(
                    r.message_id,
                    "create_project",
                    "Tạo bản nháp lên Core",
                    "TẠO PROJECT THẬT " + meta["creation_code"],
                )
        if preview.display_message_id and await delivered(preview.display_message_id):
            return action(
                preview.display_message_id,
                "create_project",
                "Tạo bản nháp lên Core",
                "TẠO PROJECT THẬT " + preview.confirmation_code,
            )
        return {}
    except (AppError, ValueError) as exc:
        # A stale/expired/incomplete affordance is unavailable; commands keep their own guards.
        log_step("uc5_v2.chat_actions.unavailable", error_type=type(exc).__name__)
        return {}
