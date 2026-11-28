"""Trusted owned Draft operations; export is data only, never a Core call."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import CurrentUser
from app.db.models import ProjectDraftChange, ProjectDraftTurnReceipt
from app.db.repositories.project_drafts import DraftOutcome, ProjectDraftRepository
from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.schemas import DraftState, FactCandidate


class ProjectDraftService:
    def __init__(self, db: AsyncSession, user: CurrentUser, date_policy: DatePolicy | None = None):
        self.repo = ProjectDraftRepository(db, user, date_policy=date_policy)
        self.user = user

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

    async def export_confirmed_payload(self, session_id: str):
        import uuid

        from app.db.repositories.project_draft_review import (
            ProjectDraftReviewRepository,
            invalidated,
        )
        from app.features.project_drafts.routing import DraftConflict

        repo = ProjectDraftReviewRepository(
            self.repo.db, self.user, date_policy=self.repo.date_policy
        )
        try:
            return await repo.export(session_id)
        except ValueError as exc:
            if str(exc) != "DUE_DATE_IN_PAST":
                raise
            before = await repo.get(session_id)
            await self.repo.commit_conversation(
                before,
                invalidated(before),
                [{"operation": "review_expired", "reason": "DUE_DATE_IN_PAST"}],
                str(uuid.uuid4()),
                None,
                "0" * 64,
                {"m4_operation": "review_expired", "m4_version": 1},
            )
            raise DraftConflict(
                "Hạn bàn giao đã quá ngày hiện tại; Preview/xác nhận đã hết hiệu lực, chưa xuất payload"
            ) from exc
