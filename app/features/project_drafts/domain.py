"""Owned fact batches with date policy; no model decisions or M4 producers."""

from collections import defaultdict

from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.schemas import (
    DATE_FIELDS,
    REQUIRED,
    CandidateIssue,
    DateRelation,
    DraftState,
    FactCandidate,
    PendingDate,
    Slot,
    SourceRef,
    typed_value,
)


class DraftWorkflow:
    def __init__(self, state: DraftState, date_policy: DatePolicy | None = None):
        self.state = DraftState.model_validate(state.model_dump(mode="json"))
        self.changes: list[dict] = []
        self.date_policy = date_policy or DatePolicy()

    def apply(self, candidates: list[FactCandidate], *, receipt_id: str, actor_id: str) -> None:
        if actor_id != self.state.owner_id:
            raise PermissionError("Draft owner required")
        data = self.state.model_dump(mode="json")
        grouped = defaultdict(list)
        for candidate in candidates:
            grouped[candidate.field_id].append(candidate)
        revision = self.state.revision + 1
        changes = []

        def issue(field, code, items):
            item = items[0]
            problem = CandidateIssue(
                field_id=field,
                code=code,
                raw_text=item.raw_text,
                candidates=[i.value for i in items],
                receipt_id=receipt_id,
            )
            data["issues"].append(problem.model_dump(mode="json"))
            changes.append({"field_id": field, "issue": problem.model_dump(mode="json")})

        def day_of(slot):
            return (
                str(slot["value"])[:10]
                if slot["status"] == "SET"
                else (slot["pending_date"]["day"] if slot.get("pending_date") else None)
            )

        def process(field, items):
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
            else:
                try:
                    if (
                        item.pending_date or item.date_relation or item.status == "PENDING"
                    ) and field not in DATE_FIELDS:
                        raise ValueError("INVALID_DATE_METADATA")
                    value = typed_value(field, item.value) if item.status == "SET" else None
                    pending, relation = item.pending_date, item.date_relation
                    status = "UNSET" if item.status == "PENDING" else item.status
                    if relation:
                        if field != "due_date":
                            raise ValueError("DATE_RELATION_UNSUPPORTED")
                        anchor = day_of(data["slots"]["end_date"])
                        if (
                            item.pending_date and item.pending_date.reason == "DATE_ANCHOR_REQUIRED"
                        ) or any(c.get("field_id") == "end_date" and "issue" in c for c in changes):
                            anchor = None
                        if anchor:
                            value = self.date_policy.due_after_end(anchor, relation.days_after)
                            if item.value is not None and item.value != value:
                                raise ValueError("DATE_NORMALIZATION_MISMATCH")
                            status, pending = "SET", None
                            relation = DateRelation(
                                days_after=relation.days_after, anchor_day=anchor
                            )
                        else:
                            value, status = None, "UNSET"
                            pending = PendingDate(reason="DATE_ANCHOR_REQUIRED")
                    elif field in DATE_FIELDS and status == "SET":
                        value = self.date_policy.validate(field, value)
                    if item.status == "PENDING" and not pending and not relation:
                        raise ValueError("INVALID_DATE_METADATA")
                    slot = Slot(
                        status=status,
                        raw_text=item.raw_text,
                        value=value,
                        provenance="USER_PROVIDED" if status == "SET" else None,
                        pending_date=pending,
                        date_relation=relation,
                        source=SourceRef(
                            receipt_id=receipt_id, actor_id=actor_id, recorded_revision=revision
                        ),
                    )
                    # Repeated identical decisions do not invalidate a preview.
                    old = self.state.slots[field]
                    if (
                        old.status,
                        old.value,
                        old.raw_text,
                        old.provenance,
                        old.pending_date,
                        old.date_relation,
                    ) == (
                        slot.status,
                        slot.value,
                        slot.raw_text,
                        slot.provenance,
                        slot.pending_date,
                        slot.date_relation,
                    ):
                        return
                    data["slots"][field] = slot.model_dump(mode="json")
                    changes.append(
                        {"field_id": field, "before": before, "after": data["slots"][field]}
                    )
                except ValueError as exc:
                    code = str(exc)
            if code:
                issue(field, code, unique)

        # Resolve both direct endpoints before order/relation checks; a coherent
        # pair update must not be compared against an obsolete endpoint mid-batch.
        for field, items in grouped.items():
            if field != "due_date":
                process(field, items)
        start, end = data["slots"]["start_date"], data["slots"]["end_date"]
        start_day, end_day = day_of(start), day_of(end)
        bad_order = (
            start_day
            and end_day
            and (
                end_day < start_day
                or (start["status"] == end["status"] == "SET" and end["value"] < start["value"])
            )
        )
        if bad_order:
            for field in ("start_date", "end_date"):
                if any(c.get("field_id") == field and "after" in c for c in changes):
                    data["slots"][field] = self.state.slots[field].model_dump(mode="json")
                    changes[:] = [
                        c for c in changes if not (c.get("field_id") == field and "after" in c)
                    ]
                    issue(field, "END_BEFORE_START", grouped[field])
        if "due_date" in grouped:
            process("due_date", grouped["due_date"])
        due = data["slots"]["due_date"]
        if (
            due.get("date_relation")
            and due["status"] == "SET"
            and day_of(data["slots"]["end_date"]) != due["date_relation"]["anchor_day"]
        ):
            # Keep the original relation/source, but never silently keep a stale
            # derived deadline or auto-promote it on a later endpoint edit.
            pending_slot = Slot.model_validate(due).model_copy(
                update={
                    "status": "UNSET",
                    "value": None,
                    "provenance": None,
                    "pending_date": PendingDate(reason="DATE_ANCHOR_CHANGED"),
                }
            )
            data["slots"]["due_date"] = pending_slot.model_dump(mode="json")
            changes.append(
                {
                    "field_id": "due_date",
                    "before": due,
                    "after": data["slots"]["due_date"],
                    "operation": "invalidate_date_relation",
                }
            )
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
