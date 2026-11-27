"""Pure non-date fact updates. No model decisions, parsing prose or M4 producers."""

from collections import defaultdict
from collections.abc import Callable
from typing import Protocol

from app.features.project_drafts.schemas import (
    DATE_FIELDS,
    REQUIRED,
    CandidateIssue,
    DraftState,
    FactCandidate,
    FieldId,
    Slot,
    SourceRef,
    typed_value,
)


class DatePolicy(Protocol):
    """Future D1 adapter; no implementation/zone is enabled in M2."""

    def validate(self, field_id: FieldId, value: str, clock: Callable) -> str: ...


class DraftWorkflow:
    def __init__(self, state: DraftState):
        self.state = DraftState.model_validate(state.model_dump(mode="json"))
        self.changes: list[dict] = []

    def apply(self, candidates: list[FactCandidate], *, receipt_id: str, actor_id: str) -> None:
        if actor_id != self.state.owner_id:
            raise PermissionError("Draft owner required")
        data = self.state.model_dump(mode="json")
        grouped = defaultdict(list)
        for candidate in candidates:
            grouped[candidate.field_id].append(candidate)
        revision = self.state.revision + 1
        changes = []
        for field, items in grouped.items():
            unique = [items[0]]
            for item in items[1:]:
                if item not in unique:
                    unique.append(item)
            item = unique[0]
            code = None
            before = data["slots"][field]
            if len(unique) > 1:
                code = "CONFLICTING_CANDIDATES"
            elif field in REQUIRED and item.status == "SKIPPED":
                code = "REQUIRED_CANNOT_SKIP"
            elif field in DATE_FIELDS and item.status == "SET":
                code = "DATE_POLICY_UNAVAILABLE"
            else:
                try:
                    value = typed_value(field, item.value) if item.status == "SET" else None
                    slot = Slot(
                        status=item.status,
                        raw_text=item.raw_text,
                        value=value,
                        provenance="USER_PROVIDED" if item.status == "SET" else None,
                        source=SourceRef(
                            receipt_id=receipt_id, actor_id=actor_id, recorded_revision=revision
                        ),
                    )
                    # Repeated identical decisions do not invalidate a preview.
                    old = self.state.slots[field]
                    if (old.status, old.value, old.raw_text, old.provenance) == (
                        slot.status,
                        slot.value,
                        slot.raw_text,
                        slot.provenance,
                    ):
                        continue
                    data["slots"][field] = slot.model_dump(mode="json")
                    changes.append(
                        {"field_id": field, "before": before, "after": data["slots"][field]}
                    )
                except ValueError as exc:
                    code = str(exc)
            if code:
                issue = CandidateIssue(
                    field_id=field,
                    code=code,
                    raw_text=item.raw_text,
                    candidates=[i.value for i in unique],
                    receipt_id=receipt_id,
                )
                data["issues"].append(issue.model_dump(mode="json"))
                changes.append({"field_id": field, "issue": issue.model_dump(mode="json")})
        if changes:
            data.update(
                revision=revision,
                stage="COLLECTING",
                description_candidate=None,
                active_preview=None,
                active_confirmation=None,
            )
        self.state = DraftState.model_validate(data)
        self.changes = changes
