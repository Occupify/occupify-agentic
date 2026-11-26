"""Thin chat adapter for the UC5 agent; no internal regex/action interpreter."""

import json
import time
import uuid

from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.usage import UsageLimits
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps
from app.core.config import get_settings
from app.core.logging import log_context, log_step
from app.core.security import CurrentUser
from app.db.repositories.chat import ChatRepository
from app.features.project_requirements.agent import ConsultationReply, uc5_agent
from app.features.project_requirements.diagnostics import current_evidence, record_evidence
from app.features.project_requirements.service import UC5Service
from app.features.project_requirements.tools import UC5Turn
from app.llm.glm import get_model_settings
from app.privacy.gate import clean


class UC5Orchestrator:
    """Keep the ChatService integration point for straightforward rollback."""

    def __init__(self, db: AsyncSession, user: CurrentUser, session_id: str):
        self.db, self.user, self.session_id = db, user, session_id
        self.deps = AgentDeps(user=user, session_id=session_id, db=db)
        self.service = UC5Service(db, user)

    async def handle(self, message: str) -> str:
        turn_started = time.perf_counter()
        evidence = current_evidence()
        self.deps.case_id = evidence.case_id if evidence else None
        self.deps.case_run_id = evidence.case_run_id if evidence else None
        self.deps.run_id = self.deps.run_id or str(uuid.uuid4())
        correlation_id = self.deps.run_id
        with log_context(
            trace_id=correlation_id,
            correlation_id=correlation_id,
            case_id=self.deps.case_id,
            case_run_id=self.deps.case_run_id,
            run_id=correlation_id,
            parent_run_id=None,
            agent_role="primary",
            use_case="uc5",
            session_id=None,
            user_id=None,
        ):
            log_step("uc5.turn.started")
            try:
                return await self._handle(message, turn_started)
            except Exception as exc:
                log_step(
                    "uc5.turn.failed",
                    latency_ms=int((time.perf_counter() - turn_started) * 1000),
                    error_type=type(exc).__name__,
                    status_code=getattr(exc, "status_code", None)
                    if isinstance(getattr(exc, "status_code", None), int)
                    else None,
                )
                raise

    async def _handle(self, message: str, turn_started: float) -> str:
        await self.service.initialize(self.session_id)  # Ownership-checked, idempotent.
        recovered = await self.service.recover(self.session_id)
        log_step(
            "uc5.turn.state_loaded",
            correlation_id=self.deps.run_id,
            revision=recovered.workflow.revision,
        )
        latest, _ = clean(message, source="UC5 message", is_file=False, known_email=self.user.email)
        recent = await ChatRepository(self.db).get_recent_messages(
            self.session_id, self.user.user_id
        )
        history = []
        for row in recent:
            text, _ = clean(
                row.display_text, source="UC5 history", is_file=False, known_email=self.user.email
            )
            history.append({"role": row.role, "text": text[-1500:]})
        last_assistant = next((row for row in reversed(recent) if row.role == "assistant"), None)
        displayed, _ = clean(
            last_assistant.display_text if last_assistant else "",
            source="UC5 displayed questions",
            is_file=False,
            known_email=self.user.email,
        )
        pending = [
            (field, p.last_question)
            for field, p in recovered.workflow.state.clarification.items()
            if p.status.value == "PENDING" and p.last_question
        ]
        question_source = next(
            (
                row.display_text
                for row in reversed(recent)
                if row.role == "assistant"
                and any(q.question in row.display_text for _, q in pending)
            ),
            "",
        )
        question_display, _ = clean(
            question_source,
            source="UC5 pending question display",
            is_file=False,
            known_email=self.user.email,
        )
        pending.sort(
            key=lambda pair: (
                question_display.find(pair[1].question)
                if pair[1].question in question_display
                else len(question_display),
                pair[1].priority,
                pair[0],
            )
        )
        settings = get_settings()
        turn = UC5Turn(
            self.deps,
            self.service,
            latest,
            recovered.workflow.revision,
            UsageLimits(
                request_limit=settings.UC5_MAX_REQUESTS_PER_TURN,
                tool_calls_limit=settings.UC5_MAX_TOOL_CALLS_PER_TURN,
            ),
            displayed=displayed,
            run_id=self.deps.run_id or "",
            correlation_id=self.deps.run_id or "",
        )
        context = {
            "latest_user_message": latest,
            "authoritative_workflow": recovered.workflow.model_dump(mode="json"),
            "active_specification": recovered.specification.model_dump(mode="json")
            if recovered.specification
            else None,
            "pending_questions_in_display_order": [
                {"field_id": f, "question": q.question} for f, q in pending
            ],
            "last_assistant_display": displayed[:8000],
            "pending_question_display": question_display[:8000],
            "display_order_known": all(q.question in question_display for _, q in pending),
            "recent_conversation": history,
        }
        completed = False
        model_call_started = time.perf_counter()
        log_step(
            "uc5.model_call.started",
            correlation_id=turn.correlation_id,
            run_id=turn.run_id,
            agent_role="primary",
            model=get_settings().GLM_MODEL,
            revision_before=turn.revision,
        )
        try:
            result = await uc5_agent.run(
                json.dumps(context, ensure_ascii=False),
                deps=turn,
                usage=turn.usage,
                usage_limits=turn.limits,
                model_settings=get_model_settings(),
                run_id=turn.run_id,
                conversation_id=turn.correlation_id,
                metadata={
                    "correlation_id": turn.correlation_id,
                    "agent_role": "primary",
                    **(
                        {"case_id": self.deps.case_id, "case_run_id": self.deps.case_run_id}
                        if self.deps.case_id
                        else {}
                    ),
                },
            )
            reply = result.output
            record_evidence("uc5.agent_output", result=reply)
            completed = True
            log_step(
                "uc5.model_call.completed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                agent_role="primary",
                model=get_settings().GLM_MODEL,
                usage_scope="turn_total_including_nested",
                requests=turn.usage.requests,
                tokens_in=turn.usage.input_tokens,
                tokens_out=turn.usage.output_tokens,
                latency_ms=int((time.perf_counter() - model_call_started) * 1000),
            )
            log_step(
                "uc5.agent_output.completed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                revision=turn.revision,
                output_type="ConsultationReply",
            )
        except UsageLimitExceeded:
            log_step(
                "uc5.model_call.failed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                agent_role="primary",
                model=get_settings().GLM_MODEL,
                error_type="UsageLimitExceeded",
                requests=turn.usage.requests,
                tokens_in=turn.usage.input_tokens,
                tokens_out=turn.usage.output_tokens,
                latency_ms=int((time.perf_counter() - model_call_started) * 1000),
            )
            log_step(
                "uc5.model_output.failed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                failure_type="usage_limit",
                error_type="UsageLimitExceeded",
                latency_ms=int((time.perf_counter() - model_call_started) * 1000),
            )
            log_step(
                "uc5.finish_consultation.failed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                failure_type="no_valid_output",
            )
            reply = ConsultationReply(
                message="Đã đạt giới hạn xử lý lượt này. Các thay đổi đã lưu được giữ lại; hãy tải lại cuộc trò chuyện và tiếp tục. / Turn limit reached. Saved changes remain; reload and continue."
            )
        except Exception as exc:
            cause = exc.__cause__
            log_step(
                "uc5.model_call.failed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                agent_role="primary",
                model=get_settings().GLM_MODEL,
                error_type=type(exc).__name__,
                status_code=getattr(exc, "status_code", None)
                if isinstance(getattr(exc, "status_code", None), int)
                else None,
                requests=turn.usage.requests,
                tokens_in=turn.usage.input_tokens,
                tokens_out=turn.usage.output_tokens,
                latency_ms=int((time.perf_counter() - model_call_started) * 1000),
            )
            log_step(
                "uc5.model_output.failed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                error_type=type(exc).__name__,
                cause_type=type(cause).__name__ if cause else None,
                status_code=getattr(exc, "status_code", None)
                if isinstance(getattr(exc, "status_code", None), int)
                else None,
                latency_ms=int((time.perf_counter() - model_call_started) * 1000),
            )
            log_step(
                "uc5.turn_failed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                error_type=type(exc).__name__,
                cause_type=type(cause).__name__ if cause else None,
            )
            log_step(
                "uc5.finish_consultation.failed",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                failure_type="no_valid_output",
                error_type=type(exc).__name__,
            )
            reply = ConsultationReply(
                message="Chưa hoàn tất lượt tư vấn. Các thay đổi đã lưu được giữ lại; hãy tải lại và kiểm tra trước khi gửi tiếp. / This turn could not finish. Reload and review saved changes before continuing."
            )
        finally:
            self.deps.pipeline_tokens_in += turn.usage.input_tokens or 0
            self.deps.pipeline_tokens_out += turn.usage.output_tokens or 0
            log_step(
                "uc5.turn_usage",
                correlation_id=turn.correlation_id,
                run_id=turn.run_id,
                requests=turn.usage.requests,
                tool_calls=turn.usage.tool_calls,
                tokens_in=turn.usage.input_tokens,
                tokens_out=turn.usage.output_tokens,
                latency_ms=int((time.perf_counter() - turn_started) * 1000),
            )
        current = await self.service.recover(self.session_id)
        state = current.workflow.state
        parts = [reply.message] if reply.message else []
        if turn.stale:
            parts = [
                "Requirements changed concurrently. Reload this session and restate your decision; no stale action was retried."
            ]
        questions = [
            state.clarification[f].last_question.question
            for f in turn.asked_fields
            if state.clarification[f].status.value == "PENDING"
        ]
        if completed and not questions and not reply.clarification:
            questions = [
                q.question
                for f, q in pending
                if state.clarification.get(f) and state.clarification[f].status.value == "PENDING"
            ][:3]
        if reply.clarification and len(questions) < 3:
            questions.append(reply.clarification)
        if questions:
            parts.append(
                "\n".join(f"{i}. {question}" for i, question in enumerate(questions[:3], 1))
            )
        if turn.review_requested and current.specification:
            snapshot = current.specification
            parts.append(
                f"Specification v{snapshot.version} · revision {current.workflow.revision}\nContent hash: {snapshot.content_hash}\n"
                + snapshot.specification.model_dump_json(indent=2)
            )
        if state.stage.value == "REVIEW":
            parts.append(
                "Approval requires the authenticated POST /ai/chat/specifications/approve action for the exact revision, version and hash."
            )
        elif state.stage.value == "APPROVED":
            parts.append(
                "Specification approved. No Core Project/Job has been created or published."
            )
        final_reply = "\n\n".join(parts)
        log_step(
            "uc5.turn.completed",
            correlation_id=turn.correlation_id,
            run_id=turn.run_id,
            outcome="success" if completed else "partial_failure",
            revision_before=recovered.workflow.revision,
            revision_after=current.workflow.revision,
            requests=turn.usage.requests,
            tokens_in=turn.usage.input_tokens,
            tokens_out=turn.usage.output_tokens,
            latency_ms=int((time.perf_counter() - turn_started) * 1000),
        )
        return final_reply
