"""One understanding call, backend commit, then verified chat persistence.

M4 review/export remains data-only; Core publication requires separate explicit
backend-validated creation consent. No provider evaluation or automatic publishing.
"""

import hashlib
import json
import time
import unicodedata
import uuid
from dataclasses import dataclass

from pydantic_ai import capture_run_messages
from pydantic_ai.exceptions import ModelContextWindowExceededError
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.usage import UsageLimits
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import log_context, log_step
from app.core.security import CurrentUser
from app.db.models import ChatMessage, ProjectDraftTurnReceipt
from app.db.repositories.chat import ChatRepository
from app.features.project_drafts.agent import draft_agent
from app.features.project_drafts.conversation import (
    active_choices,
    plan_turn,
    render_reply,
)
from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.diagnostics import (
    current_evidence,
    model_message_evidence,
    record_evidence,
)
from app.features.project_drafts.history import prepare_history
from app.features.project_drafts.routing import DraftConflict, WorkflowKind
from app.features.project_drafts.schemas import FieldId
from app.features.project_drafts.service import ProjectDraftService
from app.features.project_drafts.trace import (
    compact_persisted,
    current_trace,
    model_hooks,
    new_trace,
    observe_validation,
    trace_event,
    trace_scope,
)
from app.features.project_drafts.turn_policy import plan_optional_walk, resolve_view
from app.features.project_drafts.understanding import ExtractedFact, Understanding
from app.llm.glm import get_model_settings
from app.privacy.gate import clean


@dataclass(frozen=True)
class DraftChatResult:
    reply: str
    message_id: str
    state: dict
    model: str
    tokens_in: int = 0
    tokens_out: int = 0


class ProjectDraftOrchestrator:
    def __init__(
        self, db, user: CurrentUser, session_id: str, date_policy: DatePolicy | None = None
    ):
        self.db, self.user, self.session_id = db, user, session_id
        self.date_policy = date_policy or DatePolicy()
        self.service = ProjectDraftService(db, user, date_policy=self.date_policy)
        self.repo = self.service.repo

    async def _persist(
        self,
        receipt: ProjectDraftTurnReceipt,
        message: str,
        client_id: str | None,
        attachments: list | None,
    ) -> DraftChatResult:
        metadata = dict(receipt.outcome_metadata)
        receipt_id, committed_revision = receipt.id, receipt.revision_after
        message_id, render_hash = receipt.message_id, receipt.render_hash
        # DELIVERED means a verified persisted response ready for delivery, not
        # proof of physical client rendering/read acknowledgment.
        if message_id:
            trace_event("receipt.response_lookup", receipt_id=receipt_id, message_id=message_id)
            response = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == message_id,
                    ChatMessage.session_id == self.session_id,
                    ChatMessage.user_id == self.user.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
            )
            if (
                not response
                or hashlib.sha256(response.display_text.encode()).hexdigest() != render_hash
            ):
                raise DraftConflict("Persisted response receipt is inconsistent")
        else:
            reply = metadata.get("pending_reply")
            if not isinstance(reply, str):
                raise DraftConflict("Conversation receipt is incomplete; no automatic model retry")
            # Reconcile a crash after ChatMessage commit but before receipt linking.
            response = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.session_id == self.session_id,
                    ChatMessage.user_id == self.user.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.run_id == metadata.get("run_id"),
                    ChatMessage.status == "complete",
                )
            )
            if response is not None and response.display_text != reply:
                raise DraftConflict()
            if response is not None:
                trace_event(
                    "chat.recovered", message_id=response.id, original_run_id=metadata.get("run_id")
                )
            try:
                if response is None:
                    trace_event(
                        "chat.save_started",
                        receipt_id=receipt_id,
                        original_run_id=metadata.get("run_id"),
                    )
                    _, response = await ChatRepository(self.db).save_turn(
                        session_id=self.session_id,
                        user_id=self.user.user_id,
                        user_display_text=message,
                        assistant_display_text=reply,
                        user_model_messages=ModelMessagesTypeAdapter.dump_python(
                            [ModelRequest(parts=[UserPromptPart(metadata["cleaned_message"])])],
                            mode="json",
                        ),
                        assistant_model_messages=ModelMessagesTypeAdapter.dump_python(
                            [ModelResponse(parts=[TextPart(reply)])], mode="json"
                        ),
                        attachments=attachments,
                        client_message_id=client_id,
                        run_id=metadata["run_id"],
                        tokens_in=metadata.get("tokens_in", 0),
                        tokens_out=metadata.get("tokens_out", 0),
                    )
                    log_step(
                        "uc5_v2.chat_message.persisted",
                        messages=2,
                        committed_revision=committed_revision,
                    )
                    trace_event(
                        "chat.saved",
                        status="committed",
                        message_id=response.id,
                        receipt_id=receipt_id,
                    )
                trace_event("receipt.link_started", receipt_id=receipt_id, message_id=response.id)
                await self.repo.deliver_conversation(self.session_id, receipt_id, response.id)
                trace_event(
                    "receipt.linked",
                    status="persisted_ready_for_delivery",
                    receipt_id=receipt_id,
                    message_id=response.id,
                    browser_read_ack=False,
                )
            except Exception as exc:
                await self.db.rollback()
                log_step(
                    "uc5_v2.chat_message.persistence_failed",
                    error_type=type(exc).__name__,
                    committed_revision=committed_revision,
                )
                trace_event(
                    "chat.delivery_failed",
                    status="failed",
                    error_type=type(exc).__name__,
                    committed_revision=committed_revision,
                    receipt_id=receipt_id,
                )
                raise AppError(
                    500,
                    "Lượt đã được xử lý trong bản nháp, nhưng phản hồi chưa lưu/liên kết xong. Hãy tải lại; không cần gửi lại dữ kiện.",
                    "UC5_V2_DELIVERY_FAILED",
                    details={"committed_revision": committed_revision},
                ) from exc
        state = await self.service.get_state(self.session_id)
        reply = response.display_text
        from app.features.project_drafts.creation import repository, status_text

        creation = await repository(self).latest(self.session_id)
        publication_changed = bool(
            creation
            and creation["core_status"] != "OFFERED"
            and metadata.get("core_creation_status") != creation["core_status"]
        )
        if (
            metadata.get("m4_version") == 1 and committed_revision != state.revision
        ) or publication_changed:
            reply = (
                "Kết quả lịch sử của lượt trước, không phải xác nhận trạng thái hiện tại:\n"
                + reply
                + "\nTrạng thái hiện tại: "
                + state.stage
                + ". Nếu dữ kiện đã sửa, hãy xem và duyệt Preview mới."
                + ("\n" + status_text(creation) if creation else "")
            )
            trace_event(
                "final.historical_view",
                text=reply,
                original_message_id=response.id,
                current_revision=state.revision,
            )
        return DraftChatResult(
            reply,
            response.id,
            state.model_dump(mode="json"),
            metadata.get("model", get_settings().GLM_MODEL),
            metadata.get("tokens_in", 0),
            metadata.get("tokens_out", 0),
        )

    async def handle(
        self,
        message: str,
        *,
        client_message_id: str | None,
        input_digest: str | None,
        attachments: list | None = None,
        trace=None,
        confirmation_context_supplied=False,
    ) -> DraftChatResult:
        started = time.perf_counter()
        self.confirmation_context_supplied = confirmation_context_supplied
        if get_settings().APP_ENV not in {"local", "test"}:
            trace = None
        if trace and (trace.owner_id != self.user.user_id or trace.session_id != self.session_id):
            trace = None
        run_id = trace.run_id if trace else str(uuid.uuid4())
        evidence = current_evidence()
        dev_session_id = None
        if get_settings().APP_ENV in {"local", "test"}:
            # Direct/internal callers also pass the owner/version resolver before
            # adding this opaque ID to dev-only session-filtered metadata.
            await self.repo.resolver.resolve(self.session_id)
            dev_session_id = self.session_id
            if trace is None:
                trace = new_trace(self.user.user_id, self.session_id)
                trace.run_id = run_id
                trace.emit("input.received", received=message)
                trace.emit(
                    "routing.resolved", source="server_resolver", workflow="project_draft_v2"
                )
                trace.publish()
        with (
            trace_scope(trace),
            log_context(
                run_id=run_id,
                correlation_id=run_id,
                trace_id=run_id,
                use_case="uc5_v2",
                case_id=evidence.case_id if evidence else None,
                case_run_id=evidence.case_run_id if evidence else None,
                parent_run_id=None,
                user_id=None,
                session_id=dev_session_id,
            ),
        ):
            log_step("uc5_v2.turn.started")
            try:
                result = await self._handle(
                    message, client_message_id, input_digest, attachments, run_id
                )
                compact_persisted(delivered=True, final_text=result.reply)
                trace_event(
                    "final.returned",
                    status="response_ready",
                    message_id=result.message_id,
                    text_ref="persisted.message",
                    browser_read_ack=False,
                )
                if trace:
                    trace.finish(
                        "replayed"
                        if trace.original_run_id
                        else "composition_failed_partial_commit"
                        if getattr(trace, "composition_failed", False)
                        else "model_failed_safe_response"
                        if getattr(trace, "model_failed", False)
                        else "completed"
                    )
                return result
            except BaseException as exc:
                if trace:
                    phase = trace.phase
                    trace.emit(
                        "final.failed",
                        status="failed",
                        phase=phase,
                        error_type=type(exc).__name__,
                        error_code=getattr(exc, "error_code", None),
                        response_message=exc.message if isinstance(exc, AppError) else None,
                        response_status=exc.status_code if isinstance(exc, AppError) else None,
                    )
                    trace.finish(
                        "failed",
                        phase=phase,
                        error_type=type(exc).__name__,
                        error_code=getattr(exc, "error_code", None),
                    )
                raise
            finally:
                log_step(
                    "uc5_v2.turn.ended", latency_ms=int((time.perf_counter() - started) * 1000)
                )

    async def _handle(self, message, client_id, digest, attachments, run_id) -> DraftChatResult:
        digest = (
            digest or hashlib.sha256(message.encode()).hexdigest()
        )  # no-ID turns have no retry dedup promise
        kind = await self.repo.resolver.resolve(self.session_id)
        if kind == WorkflowKind.ELIGIBLE:
            await self.service.bootstrap(
                self.session_id,
                client_message_id=None,
                input_digest=hashlib.sha256(("bootstrap:" + digest).encode()).hexdigest(),
            )
        before = await self.service.get_state(self.session_id)
        trace = current_trace()
        if trace:
            trace.draft_id = before.draft_id
        trace_event("draft.bound", draft_id=before.draft_id, revision=before.revision)
        previous = await self.repo.conversation_receipt(self.session_id, client_id, digest)
        if previous:
            if (
                previous.outcome_metadata.get("core_creation_operation") == "prepare_offer"
                and not previous.message_id
            ):
                from app.features.project_drafts.creation import offer

                previous = await offer(self, previous, run_id)
            if previous.outcome_metadata.get("core_creation_operation") == "publish":
                from app.features.project_drafts.creation import repository

                previous = await repository(self).finish_turn(
                    self.session_id, previous.id, previous.outcome_metadata["core_creation_id"]
                )
            if previous.outcome_metadata.get("m4_operation") == "export":
                await self.service.export_confirmed_payload(self.session_id)
            if (
                previous.outcome_metadata.get("review_phase") == "GENERATING"
                and not previous.message_id
            ):
                from app.features.project_drafts.review import review_repo

                previous = await review_repo(self).finish(
                    before,
                    before,
                    previous,
                    previous.outcome_metadata["pending_reply"]
                    + "\nDữ kiện của lượt trước đã commit nhưng phần mô tả chưa hoàn tất. Không tự gọi model lại; bạn có thể yêu cầu viết lại.",
                    operation="review_interrupted",
                )
            if trace:
                trace.receipt_id = previous.id
                trace.original_run_id = previous.outcome_metadata.get("run_id")
            trace_event(
                "receipt.replayed",
                receipt_id=previous.id,
                original_run_id=previous.outcome_metadata.get("run_id"),
                execution_status=previous.execution_status,
            )
            log_step("uc5_v2.turn.replayed", committed_revision=previous.revision_after)
            return await self._persist(previous, message, client_id, attachments)
        from app.features.project_drafts.creation import creation_command, offer_command
        from app.features.project_drafts.preview import confirmation_command

        offer_code = offer_command(message)
        if offer_code:
            from app.features.project_drafts.creation import request_offer

            return await request_offer(
                self, before, message, client_id, digest, attachments, run_id, offer_code
            )
        create_code = creation_command(message)
        if create_code:
            from app.features.project_drafts.creation import command

            return await command(
                self, before, message, client_id, digest, attachments, run_id, create_code
            )

        code = confirmation_command(message)
        if code or unicodedata.normalize("NFC", message).strip() == "XUẤT PAYLOAD":
            from app.features.project_drafts.review import command

            if self.confirmation_context_supplied:
                raise DraftConflict("Gửi lệnh xác nhận/xuất payload riêng, không kèm context")
            return await command(
                self, before, message, client_id, digest, attachments, run_id, code
            )
        cleaned, _ = clean(
            message, source="project draft message", is_file=False, known_email=self.user.email
        )
        cleaned = unicodedata.normalize("NFC", cleaned).strip()
        trace_event("input.cleaned", cleaned=cleaned, differs_from_received=message != cleaned)
        display_ok = await self.repo.choice_display_verified(
            self.session_id, active_choices(before)
        )
        offer_status = await self.repo.optional_offer_status(self.session_id)
        walk_context = await self.repo.optional_walk_context(self.session_id)
        previously_asked = await self.repo.asked_fields(self.session_id)
        from app.features.project_drafts.review import review_repo

        view_offer = await review_repo(self).view_offer_context(before)
        view_offer_status = view_offer["status"]
        from app.features.project_drafts.creation import repository as creation_repo

        creation_status = await creation_repo(self).latest(self.session_id)
        # Release the read transaction before provider I/O; CAS revalidates the
        # authoritative revision on commit. No unrelated writes belong here.
        await self.db.rollback()
        tokens_in = tokens_out = 0
        model_error = False
        context_full = False
        history_metadata = {
            "history_policy_version": 1,
            "history_used": False,
            "history_messages": 0,
            "history_status": [],
        }
        history = prepare_history(
            await self.repo.conversation_history(self.session_id), self.user.email
        )
        history_metadata |= {
            "history_used": True,
            "history_messages": len(history.messages),
            "history_status": history.status,
        }
        trace_event("history.prepared", **history_metadata)
        # All history reads are owner/version-bound; release before provider I/O.
        await self.db.rollback()
        payload = {
            "state": {
                "stage": before.stage,
                "description_version": before.description_candidate.version
                if before.description_candidate
                else None,
                "preview_version": before.active_preview.version if before.active_preview else None,
                "revision": before.revision,
                "slots": {
                    key: {
                        "status": slot.status,
                        "value": str(slot.value) if slot.value is not None else None,
                        "raw_text": slot.raw_text,
                        "pending_date": slot.pending_date.model_dump(mode="json")
                        if slot.pending_date
                        else None,
                        "date_relation": slot.date_relation.model_dump(mode="json")
                        if slot.date_relation
                        else None,
                    }
                    for key, slot in before.slots.items()
                },
                "missing_required": before.missing_required,
                "choices": [
                    {
                        "field": o.field_id,
                        "label": o.label,
                        "value": str(o.value),
                        "batch_id": o.choice_batch_id,
                        "display_message_id": o.display_message_id,
                    }
                    for o in active_choices(before)
                ],
            },
            "optional_offer_status": offer_status,
            "review_offer_status": view_offer_status,
            "current_view_offer": view_offer,
            "optional_walk": walk_context,
            "last_asked_fields": sorted(previously_asked),
            "core_creation_status": {
                k: creation_status[k]
                for k in ("core_status", "core_preview_version", "creation_id")
            }
            if creation_status
            else None,
            "business_date": {
                "today": self.date_policy.today().isoformat(),
                "zone": "Asia/Ho_Chi_Minh",
            },
            "history_status": history.status,
            "current_message": cleaned,
        }
        log_step("uc5_v2.model.started", model=get_settings().GLM_MODEL, request_limit=2)
        with capture_run_messages() as captured:
            try:
                result = await draft_agent.run(
                    json.dumps(payload, ensure_ascii=False),
                    message_history=history.messages,
                    model_settings=get_model_settings(),
                    usage_limits=UsageLimits(request_limit=2),
                    capabilities=model_hooks(trace),
                )
                output = Understanding.model_validate(result.output.model_dump(mode="json"))
                usage = result.usage
                tokens_in, tokens_out = usage.input_tokens or 0, usage.output_tokens or 0
                log_step(
                    "uc5_v2.model.completed",
                    requests=usage.requests,
                    tokens_in=usage.input_tokens or None,
                    tokens_out=usage.output_tokens or None,
                )
            except Exception as exc:
                output, model_error = Understanding(), True
                if trace:
                    trace.model_failed = True
                trace_event("understanding.failed", status="failed", error_type=type(exc).__name__)
                context_full = isinstance(exc, ModelContextWindowExceededError)
                log_step("uc5_v2.model.failed", error_type=type(exc).__name__, usage_known=False)
            finally:
                if current_evidence():
                    record_evidence(
                        "uc5_v2.model.messages", messages=model_message_evidence(captured)
                    )
        record_evidence("uc5_v2.understanding", output=output, valid=not model_error)
        if not model_error:
            trace_event("understanding.completed", output=output)
            trace_event(
                "human_decision.interpreted",
                selection=output.selection,
                skip_fields=[f.field_id for f in output.facts if f.status == "SKIPPED"],
                authority="model_interpretation_only",
            )
        output, view_decision = resolve_view(output, view_offer)
        trace_event("view.intent_resolved", **view_decision)
        # Natural-language Core creation consent once preview is ready (Cách A).
        if not model_error and output.mode == "create_project":
            if before.stage in {"READY_FOR_REVIEW", "CONFIRMED_DRAFT"} and before.active_preview:
                from app.features.project_drafts.creation import confirm_and_publish

                return await confirm_and_publish(
                    self,
                    before,
                    message,
                    client_id,
                    digest,
                    attachments,
                    run_id,
                    code=before.active_preview.confirmation_code,
                    natural=True,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                )
            output = output.model_copy(update={"mode": "collect"})
        # Never mass-defer all remaining optional fields: treat a plain deferral while
        # an optional field is being asked as skipping ONLY that specific optional field.
        if not model_error and not before.missing_required and output.optional_deferred:
            prev_opt = walk_context.get("question")
            if (
                prev_opt
                and prev_opt in before.slots
                and before.slots[prev_opt].status == "UNSET"
                and not any(f.field_id == prev_opt for f in output.facts)
            ):
                output = output.model_copy(
                    update={
                        "facts": [
                            *output.facts,
                            ExtractedFact(
                                field_id=FieldId(prev_opt), status="SKIPPED", kind="update"
                            ),
                        ],
                        "optional_deferred": False,
                    }
                )
            else:
                output = output.model_copy(update={"optional_deferred": False})
        receipt_id = str(uuid.uuid4())
        state, changes, presentation = plan_turn(
            before, cleaned, output, receipt_id, display_ok, date_policy=self.date_policy
        )
        if model_error:
            # Incomplete model output cannot authorize acceptance or any mutation.
            state, changes = before, []
            presentation = {
                "mode": "advice",
                "warning": "Chưa nhận được kết quả hợp lệ để cập nhật; các dữ kiện trước được giữ nguyên.",
            }
            if context_full:
                presentation["warning"] = (
                    "Lịch sử hội thoại vượt giới hạn ngữ cảnh của model. Không cắt hay tóm tắt lịch sử; "
                    "các dữ kiện trước vẫn được giữ. Bạn có thể mở phiên mới để tiếp tục."
                )
        if view_decision["reason"] == "offer_not_current_or_delivered":
            presentation["warning"] = (
                "Lời mời xem chưa khớp bản hiện tại; bạn có thể yêu cầu xem bản tổng hợp ngay."
            )
        walk = plan_optional_walk(
            state, output, walk_context, changes, presentation, cleaned, model_error
        )
        presentation |= {"optional_walk": walk, "view_decision": view_decision}
        offered_fields = [walk["question"]] if walk["question"] else []
        if not state.missing_required and not output.optional_requested:
            presentation["question_focus"] = []

        if creation_status:
            from app.features.project_drafts.creation import status_text

            presentation["core_status_text"] = status_text(creation_status)
            presentation["core_creation_status"] = creation_status["core_status"]
        if offered_fields:
            presentation |= {"optional_offer_fields": offered_fields}
        if output.optional_deferred:
            presentation["optional_deferred"] = True
        observe_validation(before, state, output, changes, presentation)
        log_step(
            "uc5_v2.validation.completed",
            mode=output.mode,
            issue_count=sum("issue" in c for c in changes),
            change_count=len(changes),
            revision_before=before.revision,
            revision_after=state.revision,
        )
        record_evidence(
            "uc5_v2.validation",
            changes=changes,
            revision_before=before.revision,
            revision_after=state.revision,
            mode=output.mode,
        )
        reply, questions = render_reply(
            state,
            changes,
            presentation
            | {
                "mode": "preview" if state.missing_required else "collect",
                "question_focus": [],
            }
            if output.view_requested and not model_error
            else presentation,
            await self.repo.asked_fields(self.session_id),
        )
        trace_event("final.prepared", status="prepared_not_committed", text=reply)
        trace_event(
            "draft.commit_started",
            receipt_id=receipt_id,
            revision_before=before.revision,
            revision_after=state.revision,
        )
        receipt = await self.repo.commit_conversation(
            before,
            state,
            changes,
            receipt_id,
            client_id,
            digest,
            presentation
            | history_metadata
            | {
                "pending_reply": reply,
                "asked_fields": questions,
                "run_id": run_id,
                "model": get_settings().GLM_MODEL,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "model_output_completed": not model_error,
                "understanding_contract_version": 3,
                "evidence_policy": "llm_intent_not_exact_quote",
                "source_text_digest": hashlib.sha256(cleaned.encode()).hexdigest(),
                "cleaned_message": cleaned,
                "has_issues": any("issue" in c for c in changes),
                **({"m4_operation": "export", "m4_version": 1} if output.mode == "export" else {}),
            },
        )
        if trace:
            trace.receipt_id = receipt.id
            if receipt.outcome_metadata.get("run_id") != run_id:
                trace.original_run_id = receipt.outcome_metadata.get("run_id")
        compact_persisted()
        trace_event(
            "state.committed"
            if receipt.revision_before != receipt.revision_after
            else "receipt.committed",
            status="committed",
            receipt_id=receipt.id,
            revision_before=receipt.revision_before,
            revision_after=receipt.revision_after,
            changes_ref="persisted.changes",
            new_state_revision=receipt.revision_before != receipt.revision_after,
        )
        if not model_error and receipt.outcome_metadata.get("run_id") == run_id:
            from app.features.project_drafts.review import complete

            receipt = await complete(self, receipt, output, cleaned, reply, run_id)
        authoritative = await self.service.get_state(self.session_id)
        if authoritative.revision != receipt.revision_after:
            raise DraftConflict(
                "Turn committed; current Draft changed before reply delivery. Reload before proceeding."
            )
        record_evidence("uc5_v2.committed", state=authoritative, receipt_id=receipt.id)
        log_step(
            "uc5_v2.output.completed",
            model_output_completed=not model_error,
            committed_revision=receipt.revision_after,
        )
        return await self._persist(receipt, message, client_id, attachments)
