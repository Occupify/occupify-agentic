"""Owned, request-scoped transactions for UC5 V2; no LLM or Core side effects.

The repository owns commit/rollback, like legacy UC5. Do not pass a session with
unrelated pending writes. Parent CAS serializes bootstrap; child CAS serializes
facts/history/checkpoint/receipt. Never rebase a stale business decision.
"""

import hashlib
import re
import uuid
from dataclasses import dataclass

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import log_step
from app.core.security import CurrentUser
from app.db.models import (
    ChatMessage,
    ChatSession,
    ProjectDraft,
    ProjectDraftChange,
    ProjectDraftTurnReceipt,
    utc_now,
)
from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.domain import DraftWorkflow
from app.features.project_drafts.legacy import legacy_session_owner
from app.features.project_drafts.routing import (
    DraftConflict,
    DraftUnavailable,
    SessionWorkflowResolver,
    WorkflowKind,
)
from app.features.project_drafts.schemas import DraftState, FactCandidate
from app.features.project_drafts.trace import trace_event
from app.state.schemas import TaskStateUpdate
from app.state.task_progress import TaskProgressManager


@dataclass(frozen=True)
class DraftOutcome:
    state: DraftState
    receipt_id: str
    committed_revision: int
    replayed: bool = False


def _request_key(client_id: str | None, digest: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise AppError(400, "A SHA256 input digest is required", "UC5_V2_INPUT_DIGEST")
    if client_id is not None and (not client_id or len(client_id) > 64):
        raise AppError(400, "Invalid client message identity", "UC5_V2_REQUEST_ID")
    return "client:" + client_id if client_id is not None else "internal:" + str(uuid.uuid4())


def _contention(exc: OperationalError) -> bool:
    code = getattr(exc.orig, "sqlite_errorcode", 0)
    return (isinstance(code, int) and code & 255 in {5, 6}) or getattr(
        exc.orig, "sqlstate", None
    ) in {"40001", "40P01", "55P03"}


class ProjectDraftRepository:
    def __init__(self, db: AsyncSession, user: CurrentUser, date_policy: DatePolicy | None = None):
        if not user.user_id or user.role not in {"USER", "ROLE_USER"}:
            raise AppError(403, "An authenticated Occupify user is required", "USER_REQUIRED")
        self.db = db
        self.user_id = user.user_id
        self.resolver = SessionWorkflowResolver(db, self.user_id)
        self.date_policy = date_policy or DatePolicy()

    async def get(self, session_id: str) -> DraftState:
        if await self.resolver.resolve(session_id) != WorkflowKind.DRAFT:
            raise DraftConflict("This session has no bound Project Draft")
        row = (
            await self.db.execute(
                select(ProjectDraft)
                .where(ProjectDraft.session_id == session_id, ProjectDraft.owner_id == self.user_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        try:
            state = DraftState.model_validate(row.state)
        except ValidationError as exc:
            raise DraftConflict(
                "Persisted Draft schema is inconsistent; reload before proceeding"
            ) from exc
        if (
            state.owner_id != self.user_id
            or state.session_id != session_id
            or state.draft_id != row.draft_id
            or state.revision != row.revision
        ):
            raise DraftConflict("Draft state identity/revision mismatch")
        return state

    async def conversation_history(self, session_id: str) -> list[dict]:
        """Full owned display transcript, never internal model/tool/retry payloads.

        V2 persists the pair before it releases a reply. A COMMITTED receipt is
        therefore not an assistant utterance yet. Keep its user input nonetheless.
        No pagination or inference from prose, client IDs, timestamps or history.
        """
        state = await self.get(session_id)  # Owner/version/row consistency before transcript reads.
        receipts = list(
            (
                await self.db.scalars(
                    select(ProjectDraftTurnReceipt).where(
                        ProjectDraftTurnReceipt.draft_id == state.draft_id
                    )
                )
            ).all()
        )
        by_run, by_message = {}, {}
        for receipt in receipts:
            run_id = receipt.outcome_metadata.get("run_id")
            if run_id:
                if run_id in by_run:
                    raise DraftConflict("Conversation delivery identity is inconsistent")
                by_run[run_id] = receipt
            if receipt.message_id:
                if receipt.message_id in by_message:
                    raise DraftConflict("Conversation message identity is inconsistent")
                by_message[receipt.message_id] = receipt
        rows = (
            await self.db.scalars(
                select(ChatMessage)
                .where(ChatMessage.session_id == session_id, ChatMessage.user_id == self.user_id)
                .order_by(ChatMessage.seq)
            )
        ).all()
        entries = []
        for row in rows:
            status = row.status
            receipt = by_message.get(row.id) or by_run.get(row.run_id)
            if row.role == "assistant" and receipt:
                if receipt.execution_status != "DELIVERED":
                    status = "unreleased"
                elif (
                    receipt.message_id != row.id
                    or receipt.outcome_metadata.get("run_id") != row.run_id
                    or row.status != "complete"
                    or receipt.render_hash != hashlib.sha256(row.display_text.encode()).hexdigest()
                ):
                    raise DraftConflict("Conversation delivery proof is inconsistent")
            entries.append(
                {
                    "seq": row.seq,
                    "role": row.role,
                    "status": status,
                    "text": row.display_text,
                    "created_at": row.created_at,
                }
            )
        return entries

    async def _receipt(self, draft_id: str, key: str) -> ProjectDraftTurnReceipt | None:
        return (
            await self.db.execute(
                select(ProjectDraftTurnReceipt)
                .where(
                    ProjectDraftTurnReceipt.draft_id == draft_id,
                    ProjectDraftTurnReceipt.request_key == key,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    @staticmethod
    def _replay(state: DraftState, receipt: ProjectDraftTurnReceipt, digest: str) -> DraftOutcome:
        if receipt.input_digest != digest:
            raise DraftConflict("Request identity was already used for different input")
        if receipt.execution_status == "IN_PROGRESS":
            raise DraftConflict("Request is in progress; reload before retrying")
        return DraftOutcome(state, receipt.id, receipt.revision_after, replayed=True)

    async def receipt(self, session_id: str, client_id: str) -> ProjectDraftTurnReceipt | None:
        state = await self.get(session_id)
        return await self._receipt(state.draft_id, "client:" + client_id)

    async def _checkpoint(self, state: DraftState) -> None:
        await TaskProgressManager(self.db).update_and_checkpoint(
            session_id=state.session_id,
            user_id=self.user_id,
            task_type="project_draft_v2",
            initial_goal="Project Draft",
            update=TaskStateUpdate(
                stage=state.stage,
                pending_steps=["Export confirmed payload"]
                if state.stage == "CONFIRMED_DRAFT"
                else ["Review Preview"]
                if state.stage == "READY_FOR_REVIEW"
                else ["Complete required facts"]
                if state.missing_required
                else ["Prepare description"],
                next_action="Export payload"
                if state.stage == "CONFIRMED_DRAFT"
                else "Review Preview"
                if state.stage == "READY_FOR_REVIEW"
                else "Collect facts"
                if state.missing_required
                else "Prepare description",
            ),
            commit=False,
        )

    def _add_receipt(
        self,
        state: DraftState,
        key: str,
        digest: str,
        receipt_id: str,
        before: int,
        changes: list[dict],
    ) -> ProjectDraftTurnReceipt:
        receipt = ProjectDraftTurnReceipt(
            id=receipt_id,
            draft_id=state.draft_id,
            request_key=key,
            input_digest=digest,
            execution_status="COMMITTED",
            revision_before=before,
            revision_after=state.revision,
            outcome_metadata={
                "changed_fields": [c["field_id"] for c in changes if "after" in c],
                "issue_codes": [c["issue"]["code"] for c in changes if "issue" in c],
            },
        )
        self.db.add(receipt)
        return receipt

    async def _recover_race(self, session_id: str, key: str, digest: str) -> DraftOutcome:
        # Fresh transaction after rollback; metadata/ownership always revalidated.
        state = await self.get(session_id)
        receipt = await self._receipt(state.draft_id, key)
        if receipt:
            return self._replay(state, receipt, digest)
        raise DraftConflict()

    async def bootstrap(
        self, session_id: str, *, client_message_id: str | None, input_digest: str
    ) -> DraftOutcome:
        key = _request_key(client_message_id, input_digest)
        try:
            kind = await self.resolver.resolve(session_id)
            if kind == WorkflowKind.DRAFT:
                return await self._recover_race(session_id, key, input_digest)
            if kind != WorkflowKind.ELIGIBLE:
                raise DraftConflict("Only a persisted server-enrolled session can start V2")
            if not get_settings().UC5_V2_ENROLLMENT_ENABLED:
                raise DraftUnavailable()
            cas = await self.db.execute(
                update(ChatSession)
                .where(
                    ChatSession.id == session_id,
                    ChatSession.user_id == self.user_id,
                    ChatSession.uc5_generation == 2,
                    ChatSession.uc5_binding.is_(None),
                )
                .values(uc5_binding="project_draft_v2")
                .execution_options(synchronize_session=False)
            )
            if cas.rowcount != 1:
                raise DraftConflict()
            legacy_owner = await legacy_session_owner(self.db, session_id)
            draft = await self.db.scalar(
                select(ProjectDraft.draft_id).where(ProjectDraft.session_id == session_id)
            )
            if legacy_owner is not None or draft:
                raise DraftConflict()
            state = DraftState.new(str(uuid.uuid4()), session_id, self.user_id)
            receipt_id = str(uuid.uuid4())
            self.db.add(
                ProjectDraft(
                    draft_id=state.draft_id,
                    session_id=session_id,
                    owner_id=self.user_id,
                    schema_version=2,
                    revision=1,
                    state=state.model_dump(mode="json"),
                )
            )
            await self.db.flush()
            self.db.add(
                ProjectDraftChange(
                    draft_id=state.draft_id,
                    revision=1,
                    operation="initialize",
                    actor_id=self.user_id,
                    receipt_id=receipt_id,
                    changes=[],
                )
            )
            self._add_receipt(state, key, input_digest, receipt_id, 0, [])
            await self._checkpoint(state)
            await self.db.commit()
            log_step(
                "uc5_v2.mutation_committed",
                operation="initialize",
                revision_before=0,
                revision_after=1,
            )
            return DraftOutcome(state, receipt_id, 1)
        except (IntegrityError, OperationalError) as exc:
            await self.db.rollback()
            if isinstance(exc, OperationalError) and not _contention(exc):
                raise
            return await self._recover_race(session_id, key, input_digest)
        except DraftConflict:
            await self.db.rollback()
            # A CAS loser may replay only its exact committed request. An unbound,
            # orphan or conflicting session is never initialized as "recovery".
            if await self.resolver.resolve(session_id) == WorkflowKind.DRAFT:
                return await self._recover_race(session_id, key, input_digest)
            raise
        except BaseException:
            await self.db.rollback()
            raise

    async def apply(
        self,
        session_id: str,
        expected_revision: int,
        candidates: list[FactCandidate],
        *,
        client_message_id: str | None,
        input_digest: str,
    ) -> DraftOutcome:
        key = _request_key(client_message_id, input_digest)
        try:
            current = await self.get(session_id)
            old_receipt = await self._receipt(current.draft_id, key)
            if old_receipt:
                return self._replay(current, old_receipt, input_digest)
            if current.revision != expected_revision:
                raise DraftConflict()
            receipt_id = str(uuid.uuid4())
            workflow = DraftWorkflow(current, date_policy=self.date_policy)
            workflow.apply(candidates, receipt_id=receipt_id, actor_id=self.user_id)
            state = workflow.state
            # Even no-op requests participate in CAS to avoid stale receipt claims.
            cas = await self.db.execute(
                update(ProjectDraft)
                .where(
                    ProjectDraft.draft_id == current.draft_id,
                    ProjectDraft.owner_id == self.user_id,
                    ProjectDraft.revision == expected_revision,
                    ProjectDraft.schema_version == 2,
                )
                .values(
                    state=state.model_dump(mode="json"),
                    revision=state.revision,
                    updated_at=utc_now(),
                )
                .execution_options(synchronize_session=False)
            )
            if cas.rowcount != 1:
                raise DraftConflict()
            if workflow.changes:
                self.db.add(
                    ProjectDraftChange(
                        draft_id=state.draft_id,
                        revision=state.revision,
                        operation="fact_batch",
                        actor_id=self.user_id,
                        receipt_id=receipt_id,
                        changes=workflow.changes,
                    )
                )
                await self._checkpoint(state)
            self._add_receipt(
                state, key, input_digest, receipt_id, current.revision, workflow.changes
            )
            await self.db.commit()
            log_step(
                "uc5_v2.mutation_committed",
                operation="fact_batch",
                revision_before=current.revision,
                revision_after=state.revision,
                change_count=len(workflow.changes),
            )
            return DraftOutcome(state, receipt_id, state.revision)
        except (IntegrityError, OperationalError) as exc:
            await self.db.rollback()
            if isinstance(exc, OperationalError) and not _contention(exc):
                raise
            return await self._recover_race(session_id, key, input_digest)
        except BaseException:
            await self.db.rollback()
            raise

    async def history(self, session_id: str) -> list[ProjectDraftChange]:
        state = await self.get(session_id)
        return list(
            (
                await self.db.scalars(
                    select(ProjectDraftChange)
                    .where(ProjectDraftChange.draft_id == state.draft_id)
                    .order_by(ProjectDraftChange.revision)
                )
            ).all()
        )

    async def conversation_receipt(
        self, session_id: str, client_id: str | None, digest: str
    ) -> ProjectDraftTurnReceipt | None:
        state = await self.get(session_id)
        if client_id is None:
            return None
        receipt = await self._receipt(state.draft_id, _request_key(client_id, digest))
        if receipt and receipt.input_digest != digest:
            raise DraftConflict("Request identity was already used for different input")
        if receipt is None and await self.db.scalar(
            select(ChatMessage.id)
            .where(
                ChatMessage.session_id == session_id,
                ChatMessage.user_id == self.user_id,
                ChatMessage.role == "user",
                ChatMessage.client_message_id == client_id,
            )
            .limit(1)
        ):
            raise DraftConflict("Existing chat identity has no authoritative Draft receipt")
        return receipt

    async def optional_walk_context(self, session_id: str) -> dict:
        """Only owned verified delivered questions advance the optional walk."""
        state = await self.get(session_id)
        rows = (
            await self.db.scalars(
                select(ProjectDraftTurnReceipt)
                .where(ProjectDraftTurnReceipt.draft_id == state.draft_id)
                .order_by(ProjectDraftTurnReceipt.created_at, ProjectDraftTurnReceipt.id)
            )
        ).all()
        context = {"status": "none", "completed": [], "question": None, "deferred": False}
        delivered = []
        pending = False
        for row in rows:
            meta = row.outcome_metadata
            walk = meta.get("optional_walk")
            legacy = (
                meta.get("optional_offer_fields")
                if meta.get("optional_offer_version") == 1
                else None
            )
            if not walk and not legacy:
                continue
            if row.execution_status != "DELIVERED":
                pending |= bool((walk or {}).get("question") or legacy)
                continue
            message = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == row.message_id,
                    ChatMessage.session_id == session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
            )
            if (
                not message
                or message.run_id != meta.get("run_id")
                or hashlib.sha256(message.display_text.encode()).hexdigest() != row.render_hash
            ):
                raise DraftConflict("Optional question delivery proof is inconsistent")
            delivered.append((message.seq, row, walk, legacy))
        # Recovery can link an old receipt to a later message: transcript order wins.
        for _, row, walk, legacy in sorted(delivered, key=lambda item: item[0]):
            if walk:
                if walk.get("version") != 2:
                    raise DraftConflict("Unknown optional walk receipt version")
                context = {
                    "status": "delivered",
                    "completed": walk["completed"],
                    "question": walk.get("question") or walk.get("retained_question"),
                    "deferred": walk["deferred"],
                    "receipt_id": row.id,
                }
            else:
                context = {
                    "status": "delivered",
                    "completed": [],
                    "question": legacy[0],
                    "deferred": False,
                    "receipt_id": row.id,
                }
        if pending:
            context["status"] = "pending"
        return context

    async def optional_offer_status(self, session_id: str) -> str:
        """Delivery proof across revisions, or a pending reservation; never a read ack."""
        import hashlib

        state = await self.get(session_id)  # Owner/version checks before receipt/message reads.
        rows = await self.db.scalars(
            select(ProjectDraftTurnReceipt).where(
                ProjectDraftTurnReceipt.draft_id == state.draft_id
            )
        )
        status = "none"
        for row in rows:
            if row.outcome_metadata.get("optional_offer_version") != 1:
                continue
            if row.execution_status != "DELIVERED":
                status = "pending"
                continue
            message = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == row.message_id,
                    ChatMessage.session_id == session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
            )
            if (
                not message
                or hashlib.sha256(message.display_text.encode()).hexdigest() != row.render_hash
            ):
                raise DraftConflict("Optional invitation delivery proof is inconsistent")
            return "delivered"
        return status

    async def asked_fields(self, session_id: str) -> set[str]:
        state = await self.get(session_id)
        rows = await self.db.scalars(
            select(ProjectDraftTurnReceipt)
            .where(
                ProjectDraftTurnReceipt.draft_id == state.draft_id,
                ProjectDraftTurnReceipt.revision_after == state.revision,
            )
            .order_by(ProjectDraftTurnReceipt.created_at.desc())
            .limit(8)
        )
        return {f for row in rows for f in row.outcome_metadata.get("asked_fields", [])}

    async def choice_display_verified(self, session_id: str, choices: list) -> bool:
        import hashlib

        state = await self.get(session_id)
        if not choices:
            return False
        rows = await self.db.scalars(
            select(ProjectDraftTurnReceipt).where(
                ProjectDraftTurnReceipt.draft_id == state.draft_id,
                ProjectDraftTurnReceipt.message_id == choices[0].display_message_id,
                ProjectDraftTurnReceipt.execution_status == "DELIVERED",
            )
        )
        for row in rows:
            if row.outcome_metadata.get("batch_id") != choices[0].choice_batch_id:
                continue
            message = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == row.message_id,
                    ChatMessage.session_id == session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
            )
            if (
                message
                and hashlib.sha256(message.display_text.encode()).hexdigest() == row.render_hash
            ):
                return True
        return False

    async def commit_conversation(
        self,
        before: DraftState,
        state: DraftState,
        changes: list[dict],
        receipt_id: str,
        client_id: str | None,
        digest: str,
        metadata: dict,
    ) -> ProjectDraftTurnReceipt:
        key = _request_key(client_id, digest)
        try:
            current = await self.get(before.session_id)
            old = await self._receipt(current.draft_id, key)
            if old:
                self._replay(current, old, digest)
                trace_event(
                    "draft.commit_replayed",
                    receipt_id=old.id,
                    original_run_id=old.outcome_metadata.get("run_id"),
                )
                return old
            if current.revision != before.revision or state.revision != before.revision + bool(
                changes
            ):
                raise DraftConflict()
            if (state.draft_id, state.session_id, state.owner_id) != (
                current.draft_id,
                current.session_id,
                self.user_id,
            ):
                raise DraftConflict()
            state = DraftState.model_validate(state.model_dump(mode="json"))
            cas = await self.db.execute(
                update(ProjectDraft)
                .where(
                    ProjectDraft.draft_id == state.draft_id,
                    ProjectDraft.owner_id == self.user_id,
                    ProjectDraft.revision == before.revision,
                )
                .values(
                    state=state.model_dump(mode="json"),
                    revision=state.revision,
                    updated_at=utc_now(),
                )
                .execution_options(synchronize_session=False)
            )
            if cas.rowcount != 1:
                raise DraftConflict()
            if changes:
                self.db.add(
                    ProjectDraftChange(
                        draft_id=state.draft_id,
                        revision=state.revision,
                        operation="conversation",
                        actor_id=self.user_id,
                        receipt_id=receipt_id,
                        changes=changes,
                    )
                )
                await self._checkpoint(state)
            row = ProjectDraftTurnReceipt(
                id=receipt_id,
                draft_id=state.draft_id,
                request_key=key,
                input_digest=digest,
                execution_status="COMMITTED",
                revision_before=before.revision,
                revision_after=state.revision,
                outcome_metadata=metadata,
            )
            self.db.add(row)
            await self.db.commit()
            trace_event(
                "draft.committed",
                status="committed",
                receipt_id=receipt_id,
                revision_before=before.revision,
                revision_after=state.revision,
                change_count=len(changes),
                state_changed=bool(changes),
            )
            log_step(
                "uc5_v2.mutation_committed",
                operation="conversation",
                revision_before=before.revision,
                revision_after=state.revision,
                change_count=len(changes),
            )
            return row
        except BaseException as exc:
            await self.db.rollback()
            trace_event("draft.commit_failed", status="failed", error_type=type(exc).__name__)
            raise

    async def deliver_conversation(self, session_id: str, receipt_id: str, message_id: str) -> None:
        import hashlib

        linked_preview = None
        try:
            state = await self.get(session_id)
            receipt = await self.db.get(ProjectDraftTurnReceipt, receipt_id, populate_existing=True)
            if not receipt or receipt.draft_id != state.draft_id:
                raise DraftConflict()
            message = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == message_id,
                    ChatMessage.session_id == session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
            )
            if not message or message.run_id != receipt.outcome_metadata.get("run_id"):
                raise DraftConflict()
            expected = receipt.outcome_metadata.get("pending_reply")
            actual_hash = hashlib.sha256(message.display_text.encode()).hexdigest()
            if expected is not None and expected != message.display_text:
                raise DraftConflict()
            if expected is None and receipt.render_hash != actual_hash:
                raise DraftConflict()
            batch = receipt.outcome_metadata.get("batch_id")
            preview_version = receipt.outcome_metadata.get("preview_version")
            data = state.model_dump(mode="json")
            bind = False
            if batch and state.revision == receipt.revision_after:
                for option in data["suggestions"]:
                    if option.get("choice_batch_id") == batch:
                        option["display_message_id"] = message.id
                bind = True
            if preview_version and state.revision == receipt.revision_after:
                from app.db.models import ProjectDraftPreview
                from app.features.project_drafts.preview import digest, render_preview

                preview = await self.db.get(
                    ProjectDraftPreview, (state.draft_id, preview_version), populate_existing=True
                )
                active = state.active_preview
                if (
                    not preview
                    or not active
                    or active.version != preview_version
                    or preview.content_hash != active.content_hash
                    or digest(preview.snapshot["content"]) != active.content_hash
                ):
                    raise DraftConflict("Preview delivery identity mismatch")
                text = render_preview(
                    preview.snapshot["content"],
                    preview.version,
                    preview.bound_revision,
                    preview.content_hash,
                    active.confirmation_code,
                )
                if receipt.outcome_metadata.get(
                    "preview_hash"
                ) != active.content_hash or not message.display_text.endswith(text):
                    raise DraftConflict("Preview delivery content mismatch")
                data["active_preview"]["display_message_id"] = message.id
                bind = True
                linked_preview = preview_version
            if bind:
                updated = DraftState.model_validate(data)
                cas = await self.db.execute(
                    update(ProjectDraft)
                    .where(
                        ProjectDraft.draft_id == state.draft_id,
                        ProjectDraft.owner_id == self.user_id,
                        ProjectDraft.revision == state.revision,
                    )
                    .values(state=updated.model_dump(mode="json"))
                    .execution_options(synchronize_session=False)
                )
                if cas.rowcount != 1:
                    raise DraftConflict()
            receipt.message_id = message.id
            receipt.render_hash = actual_hash
            receipt.execution_status = "DELIVERED"
            receipt.outcome_metadata = {
                k: v
                for k, v in receipt.outcome_metadata.items()
                if k not in {"pending_reply", "cleaned_message"}
            }
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
        if linked_preview is not None:
            trace_event(
                "preview.display_linked",
                status="committed",
                preview_version=linked_preview,
                message_id=message_id,
                browser_read_ack=False,
            )
