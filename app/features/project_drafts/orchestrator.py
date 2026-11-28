"""One understanding call, backend commit, then verified chat persistence.

M3 only: no description/preview/confirmation/export or Core operations.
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
    employer_decision,
    plan_turn,
    render_reply,
)
from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.guidance import optional_offer_fields
from app.features.project_drafts.history import prepare_history
from app.features.project_drafts.routing import DraftConflict, WorkflowKind
from app.features.project_drafts.service import ProjectDraftService
from app.features.project_drafts.understanding import Understanding, folded
from app.features.project_requirements.diagnostics import (
    current_evidence,
    model_message_evidence,
    record_evidence,
)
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
            try:
                if response is None:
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
                await self.repo.deliver_conversation(self.session_id, receipt_id, response.id)
            except Exception as exc:
                await self.db.rollback()
                log_step(
                    "uc5_v2.chat_message.persistence_failed",
                    error_type=type(exc).__name__,
                    committed_revision=committed_revision,
                )
                raise AppError(
                    500,
                    "Lượt đã được xử lý trong bản nháp, nhưng phản hồi chưa lưu/liên kết xong. Hãy tải lại; không cần gửi lại dữ kiện.",
                    "UC5_V2_DELIVERY_FAILED",
                    details={"committed_revision": committed_revision},
                ) from exc
        state = await self.service.get_state(self.session_id)
        return DraftChatResult(
            response.display_text,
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
    ) -> DraftChatResult:
        started = time.perf_counter()
        run_id = str(uuid.uuid4())
        evidence = current_evidence()
        with log_context(
            run_id=run_id,
            correlation_id=run_id,
            trace_id=run_id,
            use_case="uc5_v2",
            case_id=evidence.case_id if evidence else None,
            case_run_id=evidence.case_run_id if evidence else None,
            parent_run_id=None,
            user_id=None,
            session_id=None,
        ):
            log_step("uc5_v2.turn.started")
            try:
                return await self._handle(
                    message, client_message_id, input_digest, attachments, run_id
                )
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
        previous = await self.repo.conversation_receipt(self.session_id, client_id, digest)
        if previous:
            log_step("uc5_v2.turn.replayed", committed_revision=previous.revision_after)
            return await self._persist(previous, message, client_id, attachments)
        cleaned, _ = clean(
            message, source="project draft message", is_file=False, known_email=self.user.email
        )
        cleaned = unicodedata.normalize("NFC", cleaned).strip()
        decision = employer_decision(cleaned)
        tail = cleaned[decision.tail_start :] if decision.kind != "none" else cleaned
        display_ok = await self.repo.choice_display_verified(
            self.session_id, active_choices(before)
        )
        offer_status = await self.repo.optional_offer_status(self.session_id)
        # Release the read transaction before provider I/O; CAS revalidates the
        # authoritative revision on commit. No unrelated writes belong here.
        await self.db.rollback()
        tokens_in = tokens_out = 0
        model_error = False
        context_full = False
        optional_deferred = False
        history_metadata = {
            "history_policy_version": 1,
            "history_used": False,
            "history_messages": 0,
            "history_status": [],
        }
        if folded(cleaned) in {"tien do", "xem tien do", "progress", "xem ban nhap", "xem preview"}:
            output = Understanding(
                mode="preview"
                if "preview" in folded(cleaned) or "ban nhap" in folded(cleaned)
                else "progress"
            )
        elif (
            offer_status == "delivered"
            and not active_choices(before)
            and folded(cleaned)
            in {"de sau", "bo qua phan bo sung", "chua can bo sung", "khong can bo sung them"}
        ):
            output = Understanding(
                mode="advice",
                advice="Bạn có thể bổ sung sau; các mục chưa trả lời được giữ nguyên.",
            )
            optional_deferred = True
        elif not tail.strip() and decision.kind != "none":
            output = Understanding()
        else:
            history = prepare_history(
                await self.repo.conversation_history(self.session_id), self.user.email
            )
            history_metadata |= {
                "history_used": True,
                "history_messages": len(history.messages),
                "history_status": history.status,
            }
            # All history reads are owner/version-bound; release before provider I/O.
            await self.db.rollback()
            payload = {
                "state": {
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
                        {"field": o.field_id, "label": o.label, "value": str(o.value)}
                        for o in active_choices(before)
                    ],
                },
                "selection_handled_by_backend": decision.kind != "none",
                "optional_offer_status": offer_status,
                "business_date": {
                    "today": self.date_policy.today().isoformat(),
                    "zone": "Asia/Ho_Chi_Minh",
                },
                "history_status": history.status,
                "current_message": tail,
            }
            log_step("uc5_v2.model.started", model=get_settings().GLM_MODEL, request_limit=2)
            with capture_run_messages() as captured:
                try:
                    result = await draft_agent.run(
                        json.dumps(payload, ensure_ascii=False),
                        message_history=history.messages,
                        model_settings=get_model_settings(),
                        usage_limits=UsageLimits(request_limit=2),
                    )
                    output = Understanding.model_validate(result.output.model_dump(mode="json"))
                    usage = result.usage
                    tokens_in, tokens_out = usage.input_tokens or 0, usage.output_tokens or 0
                    log_step(
                        "uc5_v2.model.completed",
                        requests=usage.requests,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                    )
                except Exception as exc:
                    output, model_error = Understanding(), True
                    context_full = isinstance(exc, ModelContextWindowExceededError)
                    log_step(
                        "uc5_v2.model.failed", error_type=type(exc).__name__, usage_known=False
                    )
                finally:
                    if current_evidence():
                        record_evidence(
                            "uc5_v2.model.messages", messages=model_message_evidence(captured)
                        )
            record_evidence("uc5_v2.understanding", output=output, valid=not model_error)
        receipt_id = str(uuid.uuid4())
        state, changes, presentation = plan_turn(
            before, cleaned, output, decision, receipt_id, display_ok, date_policy=self.date_policy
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
        offered_fields = optional_offer_fields(state, changes, presentation, offer_status)
        if offered_fields:
            presentation |= {"optional_offer_version": 1, "optional_offer_fields": offered_fields}
        if optional_deferred:
            presentation["optional_deferred"] = True
        reply, questions = render_reply(
            state, changes, presentation, await self.repo.asked_fields(self.session_id)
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
                "source_text_digest": hashlib.sha256(cleaned.encode()).hexdigest(),
                "cleaned_message": cleaned,
            },
        )
        authoritative = await self.service.get_state(self.session_id)
        if authoritative.revision != receipt.revision_after:
            raise DraftConflict(
                "Turn committed; current Draft changed before reply delivery. Reload before proceeding."
            )
        log_step(
            "uc5_v2.output.completed",
            model_output_completed=not model_error,
            committed_revision=receipt.revision_after,
        )
        return await self._persist(receipt, message, client_id, attachments)
