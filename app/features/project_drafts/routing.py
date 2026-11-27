"""Owner-first metadata resolver. Never deserialize workflow contents for routing."""

from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, SessionNotFoundError
from app.db.models import ChatSession, ProjectDraft, UC5RequirementSession


class DraftConflict(AppError):
    def __init__(
        self, message: str = "Draft changed or workflow identity conflicts; reload before retrying."
    ):
        super().__init__(409, message, "UC5_V2_CONFLICT")


class DraftUnavailable(AppError):
    def __init__(self):
        super().__init__(
            503,
            "Project Draft V2 is not available yet. No new Draft was saved.",
            "UC5_V2_UNAVAILABLE",
        )


class WorkflowKind(StrEnum):
    UNMARKED = "unmarked"
    ELIGIBLE = "eligible"
    LEGACY = "legacy_v1"
    DRAFT = "project_draft_v2"


class SessionWorkflowResolver:
    def __init__(self, db: AsyncSession, user_id: str):
        self.db = db
        self.user_id = user_id

    async def resolve(self, session_id: str) -> WorkflowKind:
        if not self.user_id:
            raise AppError(401, "Authentication required", "UNAUTHORIZED")
        chat = (
            await self.db.execute(
                select(ChatSession.uc5_generation, ChatSession.uc5_binding).where(
                    ChatSession.id == session_id, ChatSession.user_id == self.user_id
                )
            )
        ).one_or_none()
        if chat is None:
            raise SessionNotFoundError()
        # Only after owned ChatSession lookup may any workflow metadata be read.
        legacy = (
            await self.db.execute(
                select(UC5RequirementSession.user_id).where(
                    UC5RequirementSession.session_id == session_id
                )
            )
        ).one_or_none()
        draft = (
            await self.db.execute(
                select(ProjectDraft.owner_id, ProjectDraft.schema_version).where(
                    ProjectDraft.session_id == session_id
                )
            )
        ).one_or_none()
        generation, binding = chat
        if legacy and draft:
            raise DraftConflict()
        if legacy:
            if generation is not None or binding is not None or legacy.user_id != self.user_id:
                raise DraftConflict()
            return WorkflowKind.LEGACY
        if draft:
            if (
                generation != 2
                or binding != "project_draft_v2"
                or draft.owner_id != self.user_id
                or draft.schema_version != 2
            ):
                raise DraftConflict()
            return WorkflowKind.DRAFT
        if generation is None and binding is None:
            return WorkflowKind.UNMARKED
        if generation == 2 and binding is None:
            return WorkflowKind.ELIGIBLE
        raise DraftConflict()
