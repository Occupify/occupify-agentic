"""Project-only publication: separate displayed consent, durable claim, no auto retry.

Creation receipts use the existing turn-receipt table, under a server-only key.
They never change facts, claim Core creation, or infer a result from broker return.
"""

import hashlib
import hmac
import json
import re
import time
import unicodedata
import uuid
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.db.models import ChatMessage, ProjectDraft, ProjectDraftTurnReceipt
from app.db.repositories.project_draft_review import ProjectDraftReviewRepository
from app.db.repositories.project_drafts import utc_now
from app.features.project_drafts.preview import new_code
from app.features.project_drafts.routing import DraftConflict
from app.features.project_drafts.trace import current_trace, observer, trace_event


@observer
def observe(event, **payload):
    trace_event(event, **payload)


def creation_command(message):
    match = re.fullmatch(
        r"TẠO PROJECT THẬT ([A-Z2-7]{16})", unicodedata.normalize("NFC", message).strip()
    )
    return match[1] if match else None


def offer_command(message):
    match = re.fullmatch(
        r"YÊU CẦU TẠO PROJECT ([A-Z2-7]{16})", unicodedata.normalize("NFC", message).strip()
    )
    return match[1] if match else None


async def request_offer(o, before, message, client_id, digest, attachments, run_id, code):
    """A displayed chat button requests the existing offer, never publication."""
    if attachments or o.confirmation_context_supplied:
        raise DraftConflict("Gửi yêu cầu tạo Project riêng, không kèm file hoặc context")
    repo = repository(o)
    repo.identity()
    await o.service.export_confirmed_payload(o.session_id)
    if not before.active_preview or not hmac.compare_digest(
        before.active_preview.confirmation_code or "", code
    ):
        raise DraftConflict("Yêu cầu tạo không khớp bản nháp hiện tại")
    receipt = await o.repo.commit_conversation(
        before,
        before,
        [],
        str(uuid.uuid4()),
        client_id,
        digest,
        {
            "run_id": run_id,
            "cleaned_message": message,
            "model": "uc5-backend",
            "tokens_in": 0,
            "tokens_out": 0,
            "model_output_completed": True,
            "pending_reply": "Đã nhận yêu cầu chuẩn bị tạo Project.",
            "core_creation_operation": "prepare_offer",
        },
    )
    receipt = await offer(o, receipt, run_id)
    return await o._persist(receipt, message, client_id, attachments)


def status_text(meta):
    cid = meta["creation_id"]
    if meta["core_status"] == "SENT":
        return (
            "🚀 **Đã gửi yêu cầu tạo bản nháp dự án lên Core thành công!**\n"
            f"Hệ thống đang xử lý tạo dự án của bạn (mã tham chiếu: `{cid}`). "
            "Bạn có thể kiểm tra trong danh sách dự án sau ít phút nhé."
        )
    if meta["core_status"] == "NOT_ROUTED":
        return (
            f"⚠️ Chưa gửi được yêu cầu tạo dự án (mã `{cid}`) vì broker báo **không có tuyến nhận** phù hợp. "
            "Bạn kiểm tra lại RabbitMQ và `occupify-core` đang chạy nhé."
        )
    if meta["core_status"] in {"ATTEMPTING", "UNKNOWN"}:
        if meta.get("publish_reason") == "BROKER_DISCONNECTED":
            return (
                f"⚠️ Chưa thể gửi sang Core (mã `{cid}`) vì kết nối RabbitMQ đang tắt. "
                "Hãy bật RabbitMQ/Core và kiểm tra `CORE_RPC_MODE=live` nhé."
            )
        return (
            f"⚠️ Kết quả gửi yêu cầu tạo dự án (mã `{cid}`) hiện **chưa rõ**. "
            "Hệ thống sẽ không tự gửi lại để tránh tạo trùng — bạn kiểm tra danh sách dự án bên Core trước nhé."
        )
    return f"ℹ️ Bản nháp (mã `{cid}`) chưa được gửi sang Core."


def offer_text(meta):
    return (
        f"Bạn sắp yêu cầu Core tạo Project thật từ Preview #{meta['core_preview_version']} đã duyệt, không tạo Job. "
        "Đây là bước khác với duyệt bản nháp. Nếu đồng ý, gửi riêng nguyên câu:\n"
        + "TẠO PROJECT THẬT "
        + meta["creation_code"]
    )


class CreationRepository(ProjectDraftReviewRepository):
    def __init__(self, db, user, **kwargs):
        super().__init__(db, user, **kwargs)
        self.user = user

    async def record(self, state):
        return await self._receipt(
            state.draft_id, "core-create:" + str(state.active_preview.version)
        )

    async def latest(self, session_id):
        state = await self.get(session_id)  # owner/version before content read
        row = await self.db.scalar(
            select(ProjectDraftTurnReceipt)
            .where(
                ProjectDraftTurnReceipt.draft_id == state.draft_id,
                ProjectDraftTurnReceipt.request_key.like("core-create:%"),
            )
            .order_by(
                ProjectDraftTurnReceipt.revision_after.desc(),
                ProjectDraftTurnReceipt.created_at.desc(),
                ProjectDraftTurnReceipt.id.desc(),
            )
            .execution_options(populate_existing=True)
        )
        return dict(row.outcome_metadata) if row else None

    def identity(self):
        try:
            identity = str(uuid.UUID(self.user_id))
        except ValueError as exc:
            raise DraftConflict(
                "Tạo Project thật cần định danh UUID người dùng Occupify đã xác thực; tài khoản local mặc định không đủ."
            ) from exc
        if self.user.role not in {"USER", "ROLE_USER"}:
            raise DraftConflict("Tạo Project cần quyền User Occupify")
        return identity

    async def authorize(self, session_id, code):
        self.identity()
        exported = await self.export(session_id)
        state = await self.get(session_id)
        row = await self.record(state)
        if not row:
            raise DraftConflict("Chưa có lời mời xác nhận tạo thật cho Preview hiện tại")
        meta = dict(row.outcome_metadata)
        if (
            meta.get("creation_version") != 1
            or meta.get("owner_id") != self.user_id
            or meta.get("bound_revision") != state.revision
            or meta.get("core_preview_version") != exported.preview_version
            or meta.get("content_hash") != exported.content_hash
            or meta.get("confirmation_receipt_id") != state.active_confirmation.receipt_id
            or not hmac.compare_digest(meta.get("creation_code", ""), code)
        ):
            raise DraftConflict("Xác nhận tạo thật không khớp Preview/revision hiện tại")
        # A displayed offer must be an owned complete ChatMessage with its actual
        # server-rendered text, run and receipt hash. Browser-read is not implied.
        receipts = (
            await self.db.scalars(
                select(ProjectDraftTurnReceipt).where(
                    ProjectDraftTurnReceipt.draft_id == state.draft_id,
                    ProjectDraftTurnReceipt.execution_status == "DELIVERED",
                    ProjectDraftTurnReceipt.revision_after == state.revision,
                )
            )
        ).all()
        for offered in receipts:
            m = offered.outcome_metadata
            if m.get("core_creation_id") != row.id or m.get("core_creation_operation") != "offer":
                continue
            message = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == offered.message_id,
                    ChatMessage.session_id == session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                    ChatMessage.run_id == m.get("run_id"),
                )
            )
            if (
                message
                and message.display_text == offer_text(meta)
                and hashlib.sha256(message.display_text.encode()).hexdigest() == offered.render_hash
            ):
                observe(
                    "core_create.authorization_validated",
                    creation_id=row.id,
                    preview_version=exported.preview_version,
                    content_hash=exported.content_hash,
                    revision=state.revision,
                    offer_receipt_id=offered.id,
                )
                return state, row.id, meta, exported
        raise DraftConflict("Lời mời xác nhận tạo thật chưa có bằng chứng hiển thị hợp lệ")

    async def claim(self, session_id, code, run_id):
        try:
            state, rid, meta, exported = await self.authorize(session_id, code)
            cas = await self.db.execute(
                update(ProjectDraft)
                .where(
                    ProjectDraft.draft_id == state.draft_id,
                    ProjectDraft.owner_id == self.user_id,
                    ProjectDraft.revision == state.revision,
                )
                .values(updated_at=utc_now())
                .execution_options(synchronize_session=False)
            )
            if cas.rowcount != 1:
                raise DraftConflict()
            changed = meta | {
                "core_status": "ATTEMPTING",
                "attempt_run_id": run_id,
                "attempted_at": utc_now().isoformat(),
            }
            result = await self.db.execute(
                update(ProjectDraftTurnReceipt)
                .where(
                    ProjectDraftTurnReceipt.id == rid,
                    ProjectDraftTurnReceipt.draft_id == state.draft_id,
                    ProjectDraftTurnReceipt.outcome_metadata["core_status"].as_string()
                    == "OFFERED",
                )
                .values(outcome_metadata=changed)
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()  # durable at-most-one invocation claim BEFORE side effect
            observe(
                "core_create.claimed" if result.rowcount == 1 else "core_create.claim_not_acquired",
                status="committed",
                creation_id=rid,
                preview_version=exported.preview_version,
            )
            return result.rowcount == 1, rid, changed if result.rowcount == 1 else meta, exported
        except BaseException as exc:
            await self.db.rollback()
            observe("core_create.claim_failed", status="failed", error_type=type(exc).__name__)
            raise

    async def claim_direct(self, session_id, run_id):
        """Durable at-most-one claim for 1-step confirm-and-publish (button or natural consent)."""
        try:
            self.identity()
            exported = await self.export(session_id)
            state = await self.get(session_id)
            row = await self.record(state)
            if not row:
                raise DraftConflict("Chưa có bản ghi yêu cầu tạo cho Preview hiện tại")
            meta = dict(row.outcome_metadata)
            if (
                meta.get("creation_version") != 1
                or meta.get("owner_id") != self.user_id
                or meta.get("bound_revision") != state.revision
                or meta.get("core_preview_version") != exported.preview_version
                or meta.get("content_hash") != exported.content_hash
                or meta.get("confirmation_receipt_id") != state.active_confirmation.receipt_id
            ):
                raise DraftConflict("Yêu cầu tạo không khớp Preview/revision hiện tại")
            cas = await self.db.execute(
                update(ProjectDraft)
                .where(
                    ProjectDraft.draft_id == state.draft_id,
                    ProjectDraft.owner_id == self.user_id,
                    ProjectDraft.revision == state.revision,
                )
                .values(updated_at=utc_now())
                .execution_options(synchronize_session=False)
            )
            if cas.rowcount != 1:
                raise DraftConflict()
            changed = meta | {
                "core_status": "ATTEMPTING",
                "attempt_run_id": run_id,
                "attempted_at": utc_now().isoformat(),
            }
            result = await self.db.execute(
                update(ProjectDraftTurnReceipt)
                .where(
                    ProjectDraftTurnReceipt.id == row.id,
                    ProjectDraftTurnReceipt.draft_id == state.draft_id,
                    ProjectDraftTurnReceipt.outcome_metadata["core_status"].as_string()
                    == "OFFERED",
                )
                .values(outcome_metadata=changed)
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()  # durable at-most-one invocation claim BEFORE side effect
            observe(
                "core_create.claimed" if result.rowcount == 1 else "core_create.claim_not_acquired",
                status="committed",
                creation_id=row.id,
                preview_version=exported.preview_version,
            )
            return result.rowcount == 1, row.id, changed if result.rowcount == 1 else meta, exported
        except BaseException as exc:
            await self.db.rollback()
            observe("core_create.claim_failed", status="failed", error_type=type(exc).__name__)
            raise

    async def outcome(self, session_id, rid, sent, run_id, error_type=None):
        from app.messaging.broker import as_publish_outcome

        publication = as_publish_outcome(sent)
        state = await self.get(session_id)
        row = await self.db.get(ProjectDraftTurnReceipt, rid, populate_existing=True)
        if (
            not row
            or row.draft_id != state.draft_id
            or row.outcome_metadata.get("attempt_run_id") != run_id
        ):
            raise DraftConflict()
        row.outcome_metadata = dict(row.outcome_metadata) | {
            "core_status": publication.status,
            "completed_at": utc_now().isoformat(),
            "publish_returned": publication.status == "SENT",
            "publish_reason": publication.reason_code,
            "broker_reply_code": publication.reply_code,
            "error_type": error_type or publication.error_type,
            "core_result": None,
        }
        await self.db.commit()
        observe(
            "core_create.outcome_committed",
            status="committed",
            creation_id=rid,
            core_status=publication.status,
            reason_code=publication.reason_code,
            reply_code=publication.reply_code,
            core_result=None,
        )

    async def finish_turn(self, session_id, receipt_id, creation_id):
        state = await self.get(session_id)
        creation = await self.db.get(ProjectDraftTurnReceipt, creation_id, populate_existing=True)
        receipt = await self.db.get(ProjectDraftTurnReceipt, receipt_id, populate_existing=True)
        if (
            not creation
            or not receipt
            or creation.draft_id != state.draft_id
            or receipt.draft_id != state.draft_id
        ):
            raise DraftConflict()
        if not receipt.message_id:
            # Chat may already be committed while receipt linking failed. Keep
            # its original pending text/hash for the existing recovery proof;
            # _persist labels that historical reply with the latest send status.
            saved = await self.db.scalar(
                select(ChatMessage.id).where(
                    ChatMessage.session_id == session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                    ChatMessage.run_id == receipt.outcome_metadata.get("run_id"),
                )
            )
            if saved:
                return receipt
            receipt.outcome_metadata = dict(receipt.outcome_metadata) | {
                "pending_reply": status_text(creation.outcome_metadata),
                "core_creation_status": creation.outcome_metadata["core_status"],
            }
            await self.db.commit()
        return receipt


def repository(o):
    return CreationRepository(o.db, o.user, date_policy=o.date_policy)


async def offer(o, receipt, run_id):
    repo = repository(o)
    repo.identity()
    exported = await o.service.export_confirmed_payload(o.session_id)
    state = await repo.get(o.session_id)
    row = await repo.record(state)
    if not row:
        rid = str(uuid.uuid4())
        meta = {
            "creation_version": 1,
            "creation_id": rid,
            "core_status": "OFFERED",
            "owner_id": o.user.user_id,
            "bound_revision": state.revision,
            "core_preview_version": exported.preview_version,
            "content_hash": exported.content_hash,
            "confirmation_receipt_id": state.active_confirmation.receipt_id,
            "creation_code": new_code(),
            "origin_run_id": run_id,
            "core_result": None,
        }
        row = ProjectDraftTurnReceipt(
            id=rid,
            draft_id=state.draft_id,
            request_key="core-create:" + str(exported.preview_version),
            input_digest=exported.content_hash,
            execution_status="COMMITTED",
            revision_before=state.revision,
            revision_after=state.revision,
            outcome_metadata=meta,
        )
        o.db.add(row)
    meta, rid = dict(row.outcome_metadata), row.id
    try:
        result = await repo.finish(
            state,
            state,
            receipt,
            offer_text(meta) if meta["core_status"] == "OFFERED" else status_text(meta),
            operation="core_create_offer",
            metadata={
                "core_creation_id": rid,
                "core_creation_operation": "offer"
                if meta["core_status"] == "OFFERED"
                else "status",
                "core_preview_version": exported.preview_version,
                "core_creation_status": meta["core_status"],
            },
        )
    except IntegrityError as exc:
        await o.db.rollback()
        raise DraftConflict(
            "Lời mời tạo thật được chuẩn bị đồng thời; hãy tải lại/gửi lại cùng yêu cầu để lấy lời mời đã lưu."
        ) from exc
    except BaseException:
        await o.db.rollback()
        raise
    observe(
        "core_create.offered",
        status="committed",
        creation_id=rid,
        preview_version=exported.preview_version,
        core_status=meta["core_status"],
    )
    return result


async def confirm_and_publish(
    o,
    before,
    message,
    client_id,
    digest,
    attachments,
    run_id,
    *,
    code=None,
    natural=False,
    tokens_in=0,
    tokens_out=0,
):
    """One-step confirm preview + durable at-most-one Core draft publication."""
    if attachments or o.confirmation_context_supplied:
        raise DraftConflict("Gửi yêu cầu tạo dự án riêng, không kèm file hoặc context")
    repo = repository(o)
    repo.identity()
    try:
        await repo.preview(before, display=True)
    except ValueError as exc:
        if str(exc) != "DUE_DATE_IN_PAST":
            raise
        from app.db.repositories.project_draft_review import invalidated

        expired_state = invalidated(before)
        receipt = await o.repo.commit_conversation(
            before,
            expired_state,
            [{"operation": "review_expired", "reason": "DUE_DATE_IN_PAST"}],
            str(uuid.uuid4()),
            client_id,
            digest,
            {
                "pending_reply": "Hạn bàn giao đã quá ngày hiện tại ở Việt Nam. Bản nháp trước đã hết hiệu lực; hãy sửa hoặc bỏ qua hạn bàn giao rồi xem lại bản nháp mới.",
                "cleaned_message": message,
                "run_id": run_id,
                "model": "uc5-backend",
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "model_output_completed": True,
                "m4_version": 1,
                "m4_operation": "review_expired",
            },
        )
        return await o._persist(receipt, message, client_id, attachments)

    existing_record = await repo.record(before)
    if code is not None:
        matches_preview = hmac.compare_digest(before.active_preview.confirmation_code or "", code)
        matches_offer = bool(
            existing_record
            and hmac.compare_digest(existing_record.outcome_metadata.get("creation_code", ""), code)
        )
        if not (matches_preview or matches_offer):
            raise DraftConflict("Mã xác nhận tạo dự án không khớp bản nháp hiện tại")

    state = before
    if state.stage == "READY_FOR_REVIEW":
        confirm_rid = str(uuid.uuid4())
        confirmed_state, confirm_changes = await repo.confirm_state(
            state, state.active_preview.confirmation_code, confirm_rid
        )
        confirm_digest = hashlib.sha256(
            f"auto-confirm:{state.draft_id}:{state.active_preview.version}:{state.active_preview.content_hash}".encode()
        ).hexdigest()
        await o.repo.commit_conversation(
            state,
            confirmed_state,
            confirm_changes,
            confirm_rid,
            None,
            confirm_digest,
            {
                "cleaned_message": message,
                "origin_run_id": run_id,
                "model": "uc5-backend",
                "tokens_in": 0,
                "tokens_out": 0,
                "model_output_completed": True,
                "m4_version": 1,
                "m4_operation": "confirmation",
                "confirmed_preview_version": state.active_preview.version,
                "consent_mode": "natural" if natural else "button",
            },
        )
        state = await repo.get(o.session_id)
    elif state.stage != "CONFIRMED_DRAFT":
        raise DraftConflict("Bản nháp chưa sẵn sàng để tạo trên Core")

    exported = await o.service.export_confirmed_payload(o.session_id)
    state = await repo.get(o.session_id)
    row = await repo.record(state)
    if row is None:
        rid = str(uuid.uuid4())
        meta = {
            "creation_version": 1,
            "creation_id": rid,
            "core_status": "OFFERED",
            "owner_id": o.user.user_id,
            "bound_revision": state.revision,
            "core_preview_version": exported.preview_version,
            "content_hash": exported.content_hash,
            "confirmation_receipt_id": state.active_confirmation.receipt_id,
            "creation_code": state.active_preview.confirmation_code,
            "origin_run_id": run_id,
            "consent_mode": "natural" if natural else "button",
            "core_result": None,
        }
        row = ProjectDraftTurnReceipt(
            id=rid,
            draft_id=state.draft_id,
            request_key="core-create:" + str(exported.preview_version),
            input_digest=exported.content_hash,
            execution_status="COMMITTED",
            revision_before=state.revision,
            revision_after=state.revision,
            outcome_metadata=meta,
        )
        o.db.add(row)
        try:
            await o.db.commit()
        except IntegrityError:
            await o.db.rollback()
            row = await repo.record(state)
            if row is None:
                raise DraftConflict("Không thể khởi tạo bản ghi tạo dự án; vui lòng thử lại")
    rid = row.id
    meta = dict(row.outcome_metadata)

    receipt = await o.repo.commit_conversation(
        state,
        state,
        [],
        str(uuid.uuid4()),
        client_id,
        digest,
        {
            "run_id": run_id,
            "cleaned_message": message,
            "model": "uc5-backend",
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "model_output_completed": True,
            "m4_version": 1,
            "core_creation_id": rid,
            "core_creation_operation": "publish",
            "core_preview_version": meta["core_preview_version"],
            "pending_reply": status_text(meta),
        },
    )
    receipt_id = receipt.id
    trace = current_trace()
    if trace:
        trace.receipt_id = receipt_id
    if receipt.outcome_metadata.get("run_id") != run_id:
        return await o._persist(
            await repo.finish_turn(o.session_id, receipt_id, rid), message, client_id, attachments
        )

    claimed, rid, meta, exported = await repo.claim_direct(o.session_id, run_id)
    if claimed:
        from app.messaging.broker import (
            PublishOutcome,
            as_publish_outcome,
            publish_create_project_and_jobs,
        )

        started = time.perf_counter()
        observe(
            "core_create.publish_started", creation_id=rid, preview_version=exported.preview_version
        )
        try:
            sent = await publish_create_project_and_jobs(
                repo.identity(),
                o.user.email,
                json.loads(exported.request_body_json, parse_float=Decimal),
                jobs=[],
                trace_id=run_id,
                event_id=rid,
                project_json=exported.request_body_json,
                return_outcome=True,
            )
        except BaseException as exc:
            observe(
                "core_create.publish_failed",
                status="unknown",
                creation_id=rid,
                error_type=type(exc).__name__,
                duration_ms=(time.perf_counter() - started) * 1000,
            )
            try:
                await repo.outcome(
                    o.session_id,
                    rid,
                    PublishOutcome("UNKNOWN", "PUBLISH_EXCEPTION", error_type=type(exc).__name__),
                    run_id,
                )
            except Exception:
                await o.db.rollback()
            raise
        publication = as_publish_outcome(sent)
        observe(
            "core_create.publish_returned",
            status=publication.status.lower(),
            creation_id=rid,
            duration_ms=(time.perf_counter() - started) * 1000,
            core_created=None,
            returned=publication.status == "SENT",
            reason_code=publication.reason_code,
            reply_code=publication.reply_code,
        )
        try:
            await repo.outcome(o.session_id, rid, sent, run_id)
        except BaseException as exc:
            await o.db.rollback()
            observe(
                "core_create.outcome_persistence_failed",
                status="unknown",
                creation_id=rid,
                error_type=type(exc).__name__,
            )
            raise
    receipt = await repo.finish_turn(o.session_id, receipt_id, rid)
    return await o._persist(receipt, message, client_id, attachments)


async def command(o, before, message, client_id, digest, attachments, run_id, code):
    return await confirm_and_publish(
        o,
        before,
        message,
        client_id,
        digest,
        attachments,
        run_id,
        code=code,
        natural=False,
    )
