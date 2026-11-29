"""Chat-only M4 orchestration, fixed operations, never Core side effects."""

import json
import uuid

from pydantic_ai.usage import UsageLimits

from app.db.models import ProjectDraftPreview, ProjectDraftTurnReceipt
from app.db.repositories.project_draft_review import ProjectDraftReviewRepository, invalidated
from app.features.project_drafts.description import description_agent
from app.features.project_drafts.preview import (
    digest,
    new_code,
    render_preview,
    snapshot_content,
    validate_slots,
)
from app.features.project_drafts.routing import DraftConflict
from app.features.project_drafts.schemas import DescriptionCandidate, DraftState, PreviewRef
from app.features.project_drafts.trace import current_trace, model_hooks, trace_event
from app.llm.glm import get_model_settings


def review_repo(o):
    return ProjectDraftReviewRepository(o.db, o.user, date_policy=o.date_policy)


def export_text(exported):
    return (
        "Payload CreateProject từ đúng Preview được xác nhận. Thao tác xem payload này không gửi yêu cầu tạo Project/Job.\n"
        + f"Preview #{exported.preview_version} · hash {exported.content_hash}\n```json\n{exported.request_body_json}\n```"
    )


async def command(o, before, message, client_id, digest, attachments, run_id, code=None):
    repo = review_repo(o)
    if attachments:
        raise DraftConflict("Gửi lệnh xác nhận/xuất payload riêng, không kèm file hoặc context")
    receipt_id = str(uuid.uuid4())
    try:
        if code:
            state, changes = await repo.confirm_state(before, code, receipt_id)
            reply = "Đã xác nhận đúng Preview bản nháp trên Agent. Thao tác duyệt này không gửi yêu cầu tạo Project/Job. Có thể gửi riêng XUẤT PAYLOAD để xem body."
            operation = "confirmation"
            meta = {"confirmed_preview_version": state.active_preview.version}
            trace_event(
                "preview.confirm_validated",
                status="validated_not_committed",
                preview_version=state.active_preview.version,
            )
        else:
            exported = await repo.export(before.session_id)
            state, changes = before, []
            reply, operation, meta = (
                export_text(exported),
                "export",
                {"export_preview_version": exported.preview_version},
            )
    except ValueError as exc:
        if str(exc) != "DUE_DATE_IN_PAST":
            raise
        state = invalidated(before)
        changes = [{"operation": "review_expired", "reason": "DUE_DATE_IN_PAST"}]
        reply = "Hạn bàn giao đã quá ngày hiện tại ở Việt Nam. Preview/xác nhận cũ hết hiệu lực; dữ kiện vẫn giữ, hãy sửa hoặc chủ động bỏ qua hạn rồi xem và duyệt bản mới. Chưa xuất payload."
        operation, meta = "review_expired", {}
        trace_event("preview.invalidated", reason="DUE_DATE_IN_PAST")
    from app.features.project_drafts.creation import repository, status_text

    creation = await repository(o).latest(o.session_id)
    if creation:
        reply += "\n" + status_text(creation)
        meta["core_creation_status"] = creation["core_status"]
    trace_event("final.prepared", status="prepared_not_committed", text=reply)
    receipt = await o.repo.commit_conversation(
        before,
        state,
        changes,
        receipt_id,
        client_id,
        digest,
        {
            "pending_reply": reply,
            "cleaned_message": message,
            "run_id": run_id,
            "model": "uc5-backend",
            "tokens_in": 0,
            "tokens_out": 0,
            "model_output_completed": True,
            "m4_version": 1,
            "m4_operation": operation,
        }
        | meta,
    )
    trace = current_trace()
    if trace:
        trace.receipt_id = receipt.id
    return await o._persist(receipt, message, client_id, attachments)


async def complete(o, receipt, output, message, base_reply, run_id):
    """Facts already committed; no provider calls are retried by receipt replay."""
    repo = review_repo(o)
    rid = receipt.id
    source = await o.service.get_state(o.session_id)
    from app.features.project_drafts.creation import repository

    creation = await repository(o).latest(o.session_id)
    if source.revision != receipt.revision_after:
        raise DraftConflict("Facts changed after this turn committed; reload before review")
    if output.view_deferred:
        return await repo.finish(
            source,
            source,
            receipt,
            base_reply,
            operation="view_deferred",
            metadata={
                "view_offer_version": 1,
                "view_input_hash": source.input_hash(),
                "view_deferred": True,
            },
        )
    if output.mode == "rewrite":
        base_reply = "Tiến độ bản nháp\n• Các dữ kiện đã ghi được giữ nguyên; cần duyệt mô tả/Preview mới trước khi xác nhận."
    if output.mode == "reject_preview":
        state = (
            invalidated(source) if source.active_preview or source.active_confirmation else source
        )
        trace_event("preview.rejected", status="validated_not_committed")
        return await repo.finish(
            source,
            state,
            receipt,
            "Chưa xác nhận bản nháp. Bạn có thể sửa dữ kiện hoặc yêu cầu viết lại; các snapshots cũ được giữ làm lịch sử.",
            operation="preview_rejected",
        )
    if output.mode == "export":
        try:
            exported = await repo.export(o.session_id)
            return await repo.finish(
                source,
                source,
                receipt,
                export_text(exported),
                operation="export",
                metadata={
                    "m4_operation": "export",
                    "export_preview_version": exported.preview_version,
                },
            )
        except ValueError as exc:
            if str(exc) != "DUE_DATE_IN_PAST":
                raise
            return await repo.finish(
                source,
                invalidated(source),
                receipt,
                "Hạn bàn giao đã quá ngày hiện tại ở Việt Nam; xác nhận/Preview đã hết hiệu lực. Chưa xuất payload, hãy sửa hoặc bỏ qua hạn rồi duyệt bản mới.",
                operation="review_expired",
            )
    if source.missing_required:
        if output.mode in {"preview", "rewrite"} or output.view_requested:
            return await repo.finish(
                source,
                source,
                receipt,
                base_reply
                + "\nChưa có bản mô tả tổng hợp vì còn thiếu các nhóm thông tin bắt buộc.",
                operation="review_missing",
            )
        return receipt
    wants_view = (
        output.view_requested
        or output.mode in {"preview", "rewrite"}
        or (output.mode == "progress" and source.active_preview is not None)
    )
    if creation and output.mode == "progress" and not output.view_requested:
        return receipt  # Progress already contains current facts and actual send status.
    if not wants_view:
        walk = receipt.outcome_metadata.get("optional_walk")
        if walk and not walk.get("done"):
            return receipt
        if (
            not source.active_preview
            and not output.proposal
            and output.mode != "clarify"
            and await repo.view_offer_status(source) == "none"
        ):
            invitation = "Đã đủ thông tin chính. Bạn có muốn xem bản nháp tổng hợp không?"
            reply = (
                base_reply
                + (
                    "\n"
                    if "Bước tiếp theo\n" in base_reply
                    else "\n\n────────────────────\n\nBước tiếp theo\n"
                )
                + invitation
            )
            trace_event(
                "preview.view_offered",
                status="prepared_not_delivered",
                input_hash=source.input_hash(),
            )
            return await repo.finish(
                source,
                source,
                receipt,
                reply,
                operation="view_offered",
                metadata={"view_offer_version": 1, "view_input_hash": source.input_hash()},
            )
        return receipt
    if source.ready and source.active_preview and output.mode != "rewrite":
        try:
            row = await repo.preview(source)
        except ValueError as exc:
            if str(exc) != "DUE_DATE_IN_PAST":
                raise
            return await repo.finish(
                source,
                invalidated(source),
                receipt,
                "Hạn bàn giao đã quá ngày hiện tại ở Việt Nam. Preview/xác nhận trước hết hiệu lực; hãy sửa hoặc bỏ qua hạn rồi xem và duyệt bản mới.",
                operation="review_expired",
            )
        text = render_preview(
            row.snapshot["content"],
            row.version,
            row.bound_revision,
            row.content_hash,
            source.active_preview.confirmation_code,
        )
        if creation and creation["core_status"] != "OFFERED":
            # Preserve the immutable review-time rendering used by display proof.
            # Its old no-Core footer is explicitly historical, not current status.
            text = (
                "Bản Preview lưu tại thời điểm duyệt, trước yêu cầu tạo thật. "
                "Dòng ‘chưa tạo’ dưới đây thuộc bản lưu đó; trạng thái gửi hiện tại ở phần Tiến độ phía trên.\n\n"
                + text
            )
        return await repo.finish(
            source,
            source,
            receipt,
            base_reply + "\n\n────────────────────\n\n" + text,
            operation="preview_reused",
            metadata={"preview_version": row.version, "preview_hash": row.content_hash},
        )
    try:
        validate_slots(source, o.date_policy)
    except ValueError as exc:
        trace_event("description.not_ready", status="rejected", code=str(exc))
        return await repo.finish(
            source,
            invalidated(source) if source.active_preview or source.active_confirmation else source,
            receipt,
            "Dữ kiện đã có được giữ nguyên. Chưa có Preview hợp lệ: hãy làm rõ ngày/giá trị đã cung cấp trước khi xem và duyệt bản mới.",
            operation="review_invalid",
        )
    if not await repo.claim(source, receipt):
        return receipt
    if output.mode == "rewrite" and (source.description_candidate or source.active_confirmation):
        receipt = await repo.finish(
            source,
            invalidated(source),
            receipt,
            "Đã bỏ hiệu lực Preview/xác nhận trước; đang chuẩn bị mô tả mới.",
            operation="rewrite_invalidated",
            metadata={"review_phase": "GENERATING"},
        )
        source = await o.service.get_state(o.session_id)
    version = await repo.next_version(o.session_id)
    current_batch = receipt.outcome_metadata.get("batch_id")
    slots = {
        k: {
            "status": v.status,
            "value": str(v.value),
            "raw_text": v.raw_text,
            "provenance": v.provenance,
        }
        for k, v in source.slots.items()
        if v.status == "SET"
    }
    await o.db.rollback()  # Never hold a DB transaction across the model request.
    trace = current_trace()
    try:
        result = None
        candidate = (
            source.description_candidate if source.ready and output.mode != "rewrite" else None
        )
        if candidate is None:
            result = await description_agent.run(
                json.dumps(
                    {
                        "persisted_slots": slots,
                        "omitted_fields": {
                            k: v.status for k, v in source.slots.items() if v.status != "SET"
                        },
                        "rewrite_request": message if output.mode == "rewrite" else None,
                    },
                    ensure_ascii=False,
                ),
                model_settings=get_model_settings(),
                usage_limits=UsageLimits(request_limit=2),
                capabilities=model_hooks(trace, "composition"),
            )
            candidate = DescriptionCandidate(
                version=version,
                text=result.output,
                input_revision=source.revision,
                input_hash=source.input_hash(),
                run_id=run_id,
                included_fields=tuple(slots),
            )
        content = snapshot_content(source, candidate, o.date_policy)
        content_hash, code = digest(content), new_code()
        data = source.model_dump(mode="json")
        if current_batch:
            for suggestion in data["suggestions"]:
                if (
                    suggestion["choice_batch_id"] == current_batch
                    and suggestion["status"] == "PROPOSED"
                    and suggestion["input_revision"] == source.revision
                ):
                    suggestion["input_revision"] = source.revision + 1
        data.update(
            revision=source.revision + 1,
            description_candidate=candidate.model_dump(mode="json"),
            active_preview=PreviewRef(
                version=version,
                bound_revision=source.revision + 1,
                content_hash=content_hash,
                confirmation_code=code,
            ).model_dump(mode="json"),
            active_confirmation=None,
            stage="READY_FOR_REVIEW",
        )
        state = DraftState.model_validate(data)
        preview = ProjectDraftPreview(
            draft_id=state.draft_id,
            version=version,
            source_revision=source.revision,
            bound_revision=state.revision,
            content_hash=content_hash,
            snapshot={"content": content, "confirmation_code": code},
        )
        reply = (
            base_reply
            + "\n\n────────────────────\n\n"
            + render_preview(content, version, state.revision, content_hash, code)
        )
        trace_event(
            "description.validated",
            version=candidate.version,
            input_revision=candidate.input_revision,
            input_hash=source.input_hash(),
        )
        trace_event("review.response.prepared", status="prepared_not_committed", text=reply)
        receipt = await o.db.get(ProjectDraftTurnReceipt, rid, populate_existing=True)
        usage = result.usage if result else None
        return await repo.finish(
            source,
            state,
            receipt,
            reply,
            operation="preview_created",
            preview=preview,
            metadata={
                "preview_version": version,
                "preview_hash": content_hash,
                "description_version": candidate.version,
                "tokens_in": receipt.outcome_metadata.get("tokens_in", 0)
                + ((usage.input_tokens or 0) if usage else 0),
                "tokens_out": receipt.outcome_metadata.get("tokens_out", 0)
                + ((usage.output_tokens or 0) if usage else 0),
            },
        )
    except DraftConflict:
        raise
    except Exception as exc:
        await o.db.rollback()
        if trace:
            trace.composition_failed = True
        trace_event(
            "description.failed",
            status="failed",
            error_type=type(exc).__name__,
            facts_committed=True,
        )
        current = await o.service.get_state(o.session_id)
        if current.revision != source.revision:
            raise DraftConflict(
                "Facts changed during composition; no stale description was attached"
            ) from exc
        receipt = await o.db.get(ProjectDraftTurnReceipt, rid, populate_existing=True)
        return await repo.finish(
            current,
            current,
            receipt,
            base_reply
            + "\nCác dữ kiện đã ghi được giữ nguyên; chưa có mô tả/Preview hợp lệ. Bạn có thể yêu cầu viết lại.",
            operation="description_failed",
            metadata={"description_error_type": type(exc).__name__},
        )
