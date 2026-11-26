"""Thin chat adapter for the UC5 agent; no internal regex/action interpreter."""

import json

from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.usage import UsageLimits
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps
from app.core.config import get_settings
from app.core.logging import log_step
from app.core.security import CurrentUser
from app.db.repositories.chat import ChatRepository
from app.features.project_requirements.agent import ConsultationReply, uc5_agent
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
        await self.service.initialize(self.session_id)  # Ownership-checked, idempotent.
        recovered = await self.service.recover(self.session_id)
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
        try:
            result = await uc5_agent.run(
                json.dumps(context, ensure_ascii=False),
                deps=turn,
                usage=turn.usage,
                usage_limits=turn.limits,
                model_settings=get_model_settings(),
            )
            reply = result.output
            completed = True
        except UsageLimitExceeded:
            reply = ConsultationReply(
                message="Đã đạt giới hạn xử lý lượt này. Các thay đổi đã lưu được giữ lại; hãy tải lại cuộc trò chuyện và tiếp tục. / Turn limit reached. Saved changes remain; reload and continue."
            )
        except Exception as exc:
            cause = exc.__cause__
            error_message, _ = clean(
                str(exc)[:1000], source="UC5 error", is_file=False, known_email=self.user.email
            )
            cause_message, _ = clean(
                str(cause)[:1000] if cause else "",
                source="UC5 error cause",
                is_file=False,
                known_email=self.user.email,
            )
            log_step(
                "uc5.turn_failed",
                session_id=self.session_id,
                error_type=type(exc).__name__,
                error_message=error_message,
                cause_type=type(cause).__name__ if cause else None,
                cause_message=cause_message,
            )
            reply = ConsultationReply(
                message="Chưa hoàn tất lượt tư vấn. Các thay đổi đã lưu được giữ lại; hãy tải lại và kiểm tra trước khi gửi tiếp. / This turn could not finish. Reload and review saved changes before continuing."
            )
        finally:
            self.deps.pipeline_tokens_in += turn.usage.input_tokens or 0
            self.deps.pipeline_tokens_out += turn.usage.output_tokens or 0
            log_step(
                "uc5.turn_usage",
                session_id=self.session_id,
                requests=turn.usage.requests,
                tool_calls=turn.usage.tool_calls,
                tokens_in=turn.usage.input_tokens,
                tokens_out=turn.usage.output_tokens,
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
        return "\n\n".join(parts)
