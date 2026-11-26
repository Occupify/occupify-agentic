"""Trusted application operations for UC5; no orchestration or HTTP endpoints.

Pass CurrentUser from the existing authentication boundary, never from an LLM or
request body. Employer decision methods require an explicit authenticated action;
future #71 adapters must call them separately from model-generated proposals.
"""

from collections.abc import Callable
from dataclasses import asdict

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import CurrentUser
from app.db.repositories.project_requirements import UC5ConcurrentUpdate, UC5Repository
from app.features.project_requirements.domain import UC5Workflow, content_hash
from app.features.project_requirements.schemas import (
    UC5ChangeRead,
    UC5Recovery,
    UC5SessionRead,
    UC5VersionRead,
    build_context_snapshot,
)
from app.features.project_requirements.verifier import MutationEvidence
from app.skill_schemas.project_requirements import (
    ClarificationQuestion,
    MissingRequirement,
    ProjectSpecification,
    RequirementAmbiguity,
    RequirementConflict,
)


class UC5Service:
    def __init__(self, db: AsyncSession, user: CurrentUser):
        self.repo = UC5Repository(db, user)
        self.mutation_observer: Callable[[MutationEvidence], None] | None = None

    async def initialize(self, session_id: str) -> UC5SessionRead:
        return await self.repo.initialize(session_id)

    async def get_state(self, session_id: str) -> UC5SessionRead:
        return await self.repo.get(session_id)

    async def _apply(
        self, session_id: str, revision: int, operation: Callable[[UC5Workflow], None]
    ) -> UC5SessionRead:
        current = await self.repo.get(session_id)
        if current.revision != revision:
            raise UC5ConcurrentUpdate("State revision changed; reload before deciding again")
        workflow = UC5Workflow(current.state)
        operation(workflow)
        expected = MutationEvidence(
            revision=revision + 1,
            state=workflow.state.model_copy(deep=True),
            changes=[asdict(change) for change in workflow.changes],
        )
        saved = await self.repo.save(workflow, revision)
        if self.mutation_observer is not None:
            self.mutation_observer(expected)
        return saved

    async def propose_ai(
        self, session_id: str, revision: int, field: str, value: str
    ) -> UC5SessionRead:
        return await self._apply(session_id, revision, lambda w: w.propose_ai(field, value))

    async def confirm_user(
        self, session_id: str, revision: int, field: str, value: str
    ) -> UC5SessionRead:
        """Record a direct Employer fact or an explicit change of mind."""
        return await self._apply(session_id, revision, lambda w: w.confirm_user(field, value))

    async def accept_ai(self, session_id: str, revision: int, field: str) -> UC5SessionRead:
        return await self._apply(session_id, revision, lambda w: w.accept_ai(field))

    async def skip(self, session_id: str, revision: int, field: str) -> UC5SessionRead:
        return await self._apply(session_id, revision, lambda w: w.skip(field))

    async def reopen(self, session_id: str, revision: int, field: str) -> UC5SessionRead:
        return await self._apply(session_id, revision, lambda w: w.reopen(field))

    async def record_question(
        self, session_id: str, revision: int, question: ClarificationQuestion
    ) -> UC5SessionRead:
        return await self._apply(session_id, revision, lambda w: w.record_question(question))

    async def respond(
        self, session_id: str, revision: int, field: str, value: str | None
    ) -> UC5SessionRead:
        """None records an unresolved response; skip is a separate explicit decision."""
        return await self._apply(session_id, revision, lambda w: w.respond(field, value))

    async def record_issues(
        self,
        session_id: str,
        revision: int,
        field: str,
        missing: MissingRequirement | None = None,
        ambiguity: RequirementAmbiguity | None = None,
        conflict: RequirementConflict | None = None,
    ) -> UC5SessionRead:
        return await self._apply(
            session_id, revision, lambda w: w.record_issues(field, missing, ambiguity, conflict)
        )

    async def prepare_review(
        self, session_id: str, revision: int, specification: ProjectSpecification
    ) -> UC5SessionRead:
        version = await self.repo.next_version(session_id)
        return await self._apply(
            session_id, revision, lambda w: w.prepare_review(specification, version)
        )

    async def request_revision(self, session_id: str, revision: int) -> UC5SessionRead:
        return await self._apply(session_id, revision, lambda w: w.request_revision())

    async def approve(
        self, session_id: str, revision: int, version: int, expected_hash: str
    ) -> UC5SessionRead:
        """Domain operation only. #71 must verify a live explicit Employer action."""
        return await self._apply(
            session_id, revision, lambda w: w.approve(version, expected_hash, self.repo.user_id)
        )

    async def history(self, session_id: str) -> list[UC5ChangeRead]:
        return await self.repo.history(session_id)

    async def versions(self, session_id: str) -> list[UC5VersionRead]:
        return await self.repo.versions(session_id)

    async def recover(self, session_id: str) -> UC5Recovery:
        workflow = await self.get_state(session_id)
        reference = workflow.state.current_specification
        specification = (
            await self.repo.version(session_id, reference.version) if reference else None
        )
        if specification and (
            specification.content_hash != reference.content_hash
            or content_hash(specification.specification) != reference.content_hash
        ):
            raise ValueError("Persisted specification reference/hash mismatch")
        return UC5Recovery(
            workflow=workflow,
            specification=specification,
            context=build_context_snapshot(workflow.state),
        )
