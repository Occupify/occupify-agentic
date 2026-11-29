"""M4 owned CAS operations, reusing the M2 tables and conversation receipts."""

import hashlib
import hmac
from datetime import UTC, datetime

from sqlalchemy import func, select, update

from app.db.models import (
    ChatMessage,
    ProjectDraft,
    ProjectDraftChange,
    ProjectDraftPreview,
    ProjectDraftTurnReceipt,
    utc_now,
)
from app.db.repositories.project_drafts import ProjectDraftRepository
from app.features.project_drafts.preview import (
    CreateProjectExport,
    digest,
    render_preview,
    snapshot_content,
)
from app.features.project_drafts.routing import DraftConflict
from app.features.project_drafts.schemas import ConfirmationRef, DraftState
from app.features.project_drafts.trace import trace_event


class ProjectDraftReviewRepository(ProjectDraftRepository):
    async def view_offer_status(self, state):
        return (await self.view_offer_context(state))["status"]

    async def view_offer_context(self, state):
        current = await self.get(state.session_id)  # Owner/version before receipt/message reads.
        if current.revision != state.revision:
            raise DraftConflict()
        rows = await self.db.scalars(
            select(ProjectDraftTurnReceipt)
            .where(ProjectDraftTurnReceipt.draft_id == state.draft_id)
            .order_by(ProjectDraftTurnReceipt.created_at.desc())
        )
        for row in rows:
            meta = row.outcome_metadata
            if (
                meta.get("view_offer_version") != 1
                or meta.get("view_input_hash") != state.input_hash()
            ):
                continue
            if row.execution_status != "DELIVERED":
                return {"status": "pending", "acceptance_eligible": False}
            message = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == row.message_id,
                    ChatMessage.session_id == state.session_id,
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
                raise DraftConflict("View invitation delivery proof is inconsistent")
            latest_message = await self.db.scalar(
                select(ChatMessage)
                .where(
                    ChatMessage.session_id == state.session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
                .order_by(ChatMessage.seq.desc())
                .limit(1)
            )
            deferred = bool(meta.get("view_deferred"))
            return {
                "status": "deferred" if deferred else "delivered",
                "acceptance_eligible": bool(
                    not deferred
                    and latest_message
                    and latest_message.id == row.message_id
                    and row.revision_after == state.revision
                ),
                "receipt_id": row.id,
                "message_id": row.message_id,
            }
        return {"status": "none", "acceptance_eligible": False}

    async def next_version(self, session_id):
        state = await self.get(session_id)
        return (
            await self.db.scalar(
                select(func.max(ProjectDraftPreview.version)).where(
                    ProjectDraftPreview.draft_id == state.draft_id
                )
            )
            or 0
        ) + 1

    async def preview(self, state, *, display=False):
        current = await self.get(state.session_id)
        if current.revision != state.revision:
            raise DraftConflict()
        p = state.active_preview
        if not p or not state.ready or not p.confirmation_code:
            raise DraftConflict("No current Preview is available")
        row = await self.db.scalar(
            select(ProjectDraftPreview)
            .where(
                ProjectDraftPreview.draft_id == state.draft_id,
                ProjectDraftPreview.version == p.version,
            )
            .execution_options(populate_existing=True)
        )
        if (
            not row
            or row.bound_revision != p.bound_revision
            or row.content_hash != p.content_hash
            or row.snapshot.get("confirmation_code") != p.confirmation_code
        ):
            raise DraftConflict("Preview identity is inconsistent")
        content = row.snapshot["content"]
        if (
            digest(content) != row.content_hash
            or digest(
                snapshot_content(
                    state,
                    state.description_candidate,
                    self.date_policy,
                    render_version=content.get("render_version", 1),
                )
            )
            != row.content_hash
        ):
            raise DraftConflict("Preview content/hash no longer matches current facts")
        if display:
            if not p.display_message_id:
                raise DraftConflict("Preview has not been verified as displayed")
            receipts = (
                await self.db.scalars(
                    select(ProjectDraftTurnReceipt).where(
                        ProjectDraftTurnReceipt.draft_id == state.draft_id,
                        ProjectDraftTurnReceipt.message_id == p.display_message_id,
                        ProjectDraftTurnReceipt.execution_status == "DELIVERED",
                    )
                )
            ).all()
            message = await self.db.scalar(
                select(ChatMessage).where(
                    ChatMessage.id == p.display_message_id,
                    ChatMessage.session_id == state.session_id,
                    ChatMessage.user_id == self.user_id,
                    ChatMessage.role == "assistant",
                    ChatMessage.status == "complete",
                )
            )
            expected = render_preview(
                content, row.version, row.bound_revision, row.content_hash, p.confirmation_code
            )
            valid = message is not None and any(
                r.outcome_metadata.get("preview_version") == row.version
                and r.outcome_metadata.get("preview_hash") == row.content_hash
                and r.outcome_metadata.get("run_id") == message.run_id
                and r.render_hash == hashlib.sha256(message.display_text.encode()).hexdigest()
                and message.display_text.endswith(expected)
                for r in receipts
            )
            if not valid:
                raise DraftConflict("Preview display proof is missing or inconsistent")
        return row

    async def claim(self, before, receipt):
        current = await self.get(before.session_id)
        row = await self.db.get(ProjectDraftTurnReceipt, receipt.id, populate_existing=True)
        if (
            current.revision != before.revision
            or not row
            or row.draft_id != before.draft_id
            or row.revision_after != before.revision
            or row.execution_status != "COMMITTED"
            or row.message_id
        ):
            raise DraftConflict()
        if row.outcome_metadata.get("review_phase"):
            return False
        row.outcome_metadata = dict(row.outcome_metadata) | {
            "review_phase": "GENERATING",
            "m4_version": 1,
        }
        await self.db.commit()
        return True

    async def finish(
        self, before, state, receipt, reply, *, operation, preview=None, metadata=None
    ):
        try:
            current = await self.get(before.session_id)
            row = await self.db.get(ProjectDraftTurnReceipt, receipt.id, populate_existing=True)
            if (
                not row
                or row.draft_id != before.draft_id
                or row.revision_after != before.revision
                or row.execution_status != "COMMITTED"
                or row.message_id
                or current.revision != before.revision
            ):
                raise DraftConflict()
            if state.revision not in {before.revision, before.revision + 1}:
                raise DraftConflict()
            state = DraftState.model_validate(state.model_dump(mode="json"))
            if (state.draft_id, state.session_id, state.owner_id) != (
                current.draft_id,
                current.session_id,
                self.user_id,
            ) or state.input_hash() != before.input_hash():
                raise DraftConflict("Review operations cannot alter facts or workflow identity")
            if preview and (
                not state.active_preview
                or preview.draft_id != state.draft_id
                or preview.source_revision != before.revision
                or preview.bound_revision != state.revision
                or preview.version != state.active_preview.version
                or digest(preview.snapshot["content"]) != preview.content_hash
                or preview.content_hash != state.active_preview.content_hash
            ):
                raise DraftConflict("Preview commit identity/hash mismatch")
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
            if state.revision != before.revision:
                self.db.add(
                    ProjectDraftChange(
                        draft_id=state.draft_id,
                        revision=state.revision,
                        operation=operation,
                        actor_id=self.user_id,
                        receipt_id=row.id,
                        changes=[
                            {
                                "operation": operation,
                                "revision_before": before.revision,
                                "revision_after": state.revision,
                                "preview_version": state.active_preview.version
                                if state.active_preview
                                else None,
                            }
                        ],
                    )
                )
                await self._checkpoint(state)
            if preview:
                self.db.add(preview)
            row.revision_after = state.revision
            row.outcome_metadata = (
                dict(row.outcome_metadata)
                | {"pending_reply": reply, "review_phase": "COMPLETE", "m4_version": 1}
                | (metadata or {})
            )
            await self.db.commit()
            trace_event(
                operation + ".committed",
                status="committed",
                receipt_id=row.id,
                revision_before=before.revision,
                revision_after=state.revision,
                preview_version=preview.version if preview else None,
            )
            return row
        except BaseException as exc:
            await self.db.rollback()
            trace_event(operation + ".failed", status="failed", error_type=type(exc).__name__)
            raise

    async def confirm_state(self, before, code, receipt_id):
        row = await self.preview(before, display=True)
        if not hmac.compare_digest(code, before.active_preview.confirmation_code):
            raise DraftConflict("Confirmation code is stale or does not match")
        if before.stage == "CONFIRMED_DRAFT":
            return before, []
        if before.revision != row.bound_revision:
            raise DraftConflict()
        data = before.model_dump(mode="json")
        confirmation = ConfirmationRef(
            preview_version=row.version,
            content_hash=row.content_hash,
            confirmed_from_revision=before.revision,
            confirmed_at_revision=before.revision + 1,
            actor_id=self.user_id,
            receipt_id=receipt_id,
            confirmed_at=datetime.now(UTC).isoformat(),
        )
        data.update(
            revision=before.revision + 1,
            stage="CONFIRMED_DRAFT",
            active_confirmation=confirmation.model_dump(mode="json"),
        )
        return DraftState.model_validate(data), [
            {
                "operation": "confirm_draft",
                "preview_version": row.version,
                "content_hash": row.content_hash,
                "confirmation": confirmation.model_dump(mode="json"),
            }
        ]

    async def export(self, session_id):
        state = await self.get(session_id)
        if (
            state.stage != "CONFIRMED_DRAFT"
            or not state.active_confirmation
            or state.active_confirmation.confirmed_at_revision != state.revision
        ):
            raise DraftConflict("Only the current confirmed Preview can be exported")
        row = await self.preview(state, display=True)
        a = state.active_confirmation
        if a.preview_version != row.version or a.content_hash != row.content_hash:
            raise DraftConflict()
        decision = await self.db.get(ProjectDraftTurnReceipt, a.receipt_id, populate_existing=True)
        if (
            not decision
            or decision.draft_id != state.draft_id
            or decision.execution_status not in {"COMMITTED", "DELIVERED"}
            or decision.revision_before != a.confirmed_from_revision
            or decision.revision_after != a.confirmed_at_revision
            or decision.outcome_metadata.get("m4_operation") != "confirmation"
            or decision.outcome_metadata.get("confirmed_preview_version") != row.version
            or not a.confirmed_at
        ):
            raise DraftConflict("Confirmation commit proof is missing or inconsistent")
        trace_event(
            "payload.exported",
            preview_version=row.version,
            content_hash=row.content_hash,
            body_ref="persisted.preview.snapshot.content.body_json",
            core_called=False,
        )
        return CreateProjectExport(
            row.snapshot["content"]["body_json"], state.draft_id, row.version, row.content_hash
        )


def invalidated(state):
    data = state.model_dump(mode="json")
    data.update(
        revision=state.revision + 1,
        stage="COLLECTING",
        description_candidate=None,
        active_preview=None,
        active_confirmation=None,
    )
    return DraftState.model_validate(data)
