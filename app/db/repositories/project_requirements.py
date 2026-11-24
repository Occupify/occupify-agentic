"""UC5 persistence. All access requires an authenticated Employer principal.

Writes own their transaction, matching existing repositories. Use a request-scoped
AsyncSession without unrelated pending writes. Optimistic CAS serializes accepted
business changes, version allocation, history, and checkpoints in one transaction.
"""

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import CurrentUser
from app.db.models import (
    ChatSession,
    UC5RequirementChange,
    UC5RequirementSession,
    UC5SpecificationVersion,
    utc_now,
)
from app.db.repositories.chat import ChatRepository
from app.features.project_requirements.domain import UC5Workflow, content_hash
from app.features.project_requirements.schemas import (
    UC5ChangeRead,
    UC5SessionRead,
    UC5Stage,
    UC5State,
    UC5VersionRead,
)
from app.skill_schemas.project_requirements import ProjectSpecification
from app.state.schemas import TaskStateUpdate
from app.state.task_progress import TaskProgressManager


class UC5AccessDenied(PermissionError):
    pass


class UC5ConcurrentUpdate(RuntimeError):
    """Reload authoritative state and re-evaluate the action; never blindly retry."""


class UC5Repository:
    def __init__(self, db: AsyncSession, user: CurrentUser):
        if not user.user_id or user.role not in {"EMPLOYER", "ROLE_EMPLOYER"}:
            raise UC5AccessDenied("An authenticated Employer is required")
        self.db = db
        # Do not retain a mutable caller-owned identity object.
        self.user_id = user.user_id

    async def _check_chat(self, session_id: str) -> None:
        if not await ChatRepository(self.db).get_session(session_id, self.user_id):
            raise UC5AccessDenied("UC5 session unavailable")

    async def _row(self, session_id: str) -> UC5RequirementSession | None:
        await self._check_chat(session_id)
        result = await self.db.execute(
            select(UC5RequirementSession)
            .join(ChatSession, ChatSession.id == UC5RequirementSession.session_id)
            .where(
                UC5RequirementSession.session_id == session_id,
                UC5RequirementSession.user_id == self.user_id,
                ChatSession.user_id == self.user_id,
            )
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    def _read(self, row: UC5RequirementSession) -> UC5SessionRead:
        state = UC5State.model_validate(row.state)
        if state.user_id != self.user_id or state.session_id != row.session_id:
            raise UC5AccessDenied("UC5 state ownership mismatch")
        return UC5SessionRead(revision=row.revision, state=state)

    async def get(self, session_id: str) -> UC5SessionRead:
        row = await self._row(session_id)
        if not row:
            raise UC5AccessDenied("UC5 session unavailable")
        return self._read(row)

    async def initialize(self, session_id: str) -> UC5SessionRead:
        try:
            row = await self._row(session_id)
            if row:
                return self._read(row)
            state = UC5State(session_id=session_id, user_id=self.user_id)
            row = UC5RequirementSession(
                session_id=session_id,
                user_id=self.user_id,
                state=state.model_dump(mode="json"),
                revision=1,
            )
            self.db.add(row)
            await self.db.flush()
            self.db.add(
                UC5RequirementChange(
                    session_id=session_id,
                    revision=1,
                    operation="initialize",
                    actor_type="EMPLOYER",
                    actor_id=self.user_id,
                    old_value=None,
                    new_value={"stage": state.stage.value},
                )
            )
            await self._checkpoint(state)
            await self.db.commit()
            return UC5SessionRead(revision=1, state=state)
        except IntegrityError as exc:
            await self.db.rollback()
            raise UC5ConcurrentUpdate("Workflow initialized concurrently; reload") from exc
        except BaseException:
            await self.db.rollback()
            raise

    async def save(self, workflow: UC5Workflow, expected_revision: int) -> UC5SessionRead:
        """Internal trusted-domain boundary, never expose as a patch API/tool."""
        try:
            state = UC5State.model_validate(workflow.state.model_dump(mode="json"))
            await self.get(state.session_id)
            if state.user_id != self.user_id or not workflow.changes:
                raise UC5AccessDenied("Invalid UC5 business operation")
            revision = expected_revision + 1
            result = await self.db.execute(
                update(UC5RequirementSession)
                .where(
                    UC5RequirementSession.session_id == state.session_id,
                    UC5RequirementSession.user_id == self.user_id,
                    UC5RequirementSession.revision == expected_revision,
                )
                .values(
                    state=state.model_dump(mode="json"), revision=revision, updated_at=utc_now()
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise UC5ConcurrentUpdate("State revision changed; reload before deciding again")
            if workflow.specification is not None:
                # CAS owns the workflow row before allocating the next version.
                next_version = await self.next_version(state.session_id)
                reference = state.current_specification
                if (
                    not reference
                    or reference.version != next_version
                    or reference.content_hash != content_hash(workflow.specification)
                ):
                    raise ValueError("Specification reference mismatch")
                self.db.add(
                    UC5SpecificationVersion(
                        session_id=state.session_id,
                        version=next_version,
                        specification=workflow.specification.model_dump(mode="json"),
                        content_hash=reference.content_hash,
                    )
                )
            for change in workflow.changes:
                self.db.add(
                    UC5RequirementChange(
                        session_id=state.session_id,
                        revision=revision,
                        operation=change.operation,
                        field_id=change.field_id,
                        actor_type=change.actor_type,
                        actor_id=self.user_id if change.actor_type == "EMPLOYER" else "uc5_agent",
                        old_value=change.old_value,
                        new_value=change.new_value,
                    )
                )
            await self._checkpoint(state)
            await self.db.commit()
            return UC5SessionRead(revision=revision, state=state)
        except IntegrityError as exc:
            await self.db.rollback()
            raise UC5ConcurrentUpdate("Conflicting UC5 write; reload") from exc
        except BaseException:
            await self.db.rollback()
            raise

    async def _checkpoint(self, state: UC5State) -> None:
        await TaskProgressManager(self.db).update_and_checkpoint(
            session_id=state.session_id,
            user_id=self.user_id,
            task_type="project_requirements",
            initial_goal=f"UC5 consultation: {state.session_id}",
            update=TaskStateUpdate(
                stage=state.stage.value,
                next_action=state.next_action,
                pending_steps=(
                    ["Requirement clarification"]
                    if state.stage == UC5Stage.COLLECTING
                    else ["Employer review"]
                    if state.stage == UC5Stage.REVIEW
                    else []
                ),
            ),
            commit=False,
        )

    async def next_version(self, session_id: str) -> int:
        await self.get(session_id)
        result = await self.db.execute(
            select(func.max(UC5SpecificationVersion.version)).where(
                UC5SpecificationVersion.session_id == session_id
            )
        )
        return (result.scalar_one() or 0) + 1

    async def history(self, session_id: str) -> list[UC5ChangeRead]:
        await self.get(session_id)
        result = await self.db.execute(
            select(UC5RequirementChange)
            .where(UC5RequirementChange.session_id == session_id)
            .order_by(
                UC5RequirementChange.revision,
                UC5RequirementChange.created_at,
                UC5RequirementChange.id,
            )
        )
        return [UC5ChangeRead.model_validate(row) for row in result.scalars()]

    async def versions(self, session_id: str) -> list[UC5VersionRead]:
        await self.get(session_id)
        result = await self.db.execute(
            select(UC5SpecificationVersion)
            .where(UC5SpecificationVersion.session_id == session_id)
            .order_by(UC5SpecificationVersion.version)
        )
        return [
            UC5VersionRead(
                version=r.version,
                content_hash=r.content_hash,
                specification=ProjectSpecification.model_validate(r.specification),
                created_at=r.created_at,
            )
            for r in result.scalars()
        ]

    async def version(self, session_id: str, version: int) -> UC5VersionRead:
        versions = await self.versions(session_id)
        for item in versions:
            if item.version == version:
                return item
        raise ValueError("Specification version unavailable")
