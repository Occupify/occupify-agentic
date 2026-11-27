"""Trusted Draft operations. No public API/model/preview/confirm/export."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import CurrentUser
from app.db.models import ProjectDraftChange, ProjectDraftTurnReceipt
from app.db.repositories.project_drafts import DraftOutcome, ProjectDraftRepository
from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.schemas import DraftState, FactCandidate


class ProjectDraftService:
    def __init__(self, db: AsyncSession, user: CurrentUser, date_policy: DatePolicy | None = None):
        self.repo = ProjectDraftRepository(db, user, date_policy=date_policy)

    async def get_state(self, session_id: str) -> DraftState:
        return await self.repo.get(session_id)

    async def bootstrap(
        self, session_id: str, *, client_message_id: str | None, input_digest: str
    ) -> DraftOutcome:
        return await self.repo.bootstrap(
            session_id, client_message_id=client_message_id, input_digest=input_digest
        )

    async def apply(
        self,
        session_id: str,
        expected_revision: int,
        candidates: list[FactCandidate],
        *,
        client_message_id: str | None,
        input_digest: str,
    ) -> DraftOutcome:
        return await self.repo.apply(
            session_id,
            expected_revision,
            candidates,
            client_message_id=client_message_id,
            input_digest=input_digest,
        )

    async def history(self, session_id: str) -> list[ProjectDraftChange]:
        return await self.repo.history(session_id)

    async def receipt(self, session_id: str, client_id: str) -> ProjectDraftTurnReceipt | None:
        return await self.repo.receipt(session_id, client_id)
