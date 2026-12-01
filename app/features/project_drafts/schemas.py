"""Versioned Draft data contracts, separate from legacy UC5 Specification JSON."""

import hashlib
import json
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.features.project_drafts.dates import canonical_date


class FieldId(StrEnum):
    TITLE = "title"
    PERIOD = "period"
    START_PRICE = "start_price"
    EXPERIENCE = "experience_level"
    DUE_DATE = "due_date"
    START_DATE = "start_date"
    END_DATE = "end_date"
    OVERVIEW = "overview"
    GOAL = "goal"
    DELIVERABLES = "deliverables"
    AUDIENCE = "audience"
    EXCLUSIONS = "exclusions"


REQUIRED = (FieldId.TITLE, FieldId.PERIOD, FieldId.OVERVIEW, FieldId.GOAL, FieldId.DELIVERABLES)
DATE_FIELDS = frozenset((FieldId.DUE_DATE, FieldId.START_DATE, FieldId.END_DATE))
PERIODS = frozenset(("DAY", "FIXED", "HOURLY", "WEEKLY", "MONTHLY"))
EXPERIENCES = frozenset(("ENTRY", "INTERMEDIATE", "EXPERT"))


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def typed_value(field: FieldId, value: Any) -> str | Decimal:
    """UC5 export guards, not additional Core-required fields or semantic parsing."""
    if field in DATE_FIELDS:
        return canonical_date(field, value)
    if field == FieldId.START_PRICE:
        if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
            raise ValueError("INVALID_PRICE")
        try:
            amount = Decimal(value)
            if not amount.is_finite() or not 0 < amount <= Decimal("9999999999.99"):
                raise ValueError("INVALID_PRICE")
            if amount.as_tuple().exponent < -2:
                raise ValueError("INVALID_PRICE")
            return amount
        except (InvalidOperation, TypeError):
            raise ValueError("INVALID_PRICE") from None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("INVALID_TEXT")
    try:
        if field == FieldId.TITLE and utf16_length(value) > 255:
            raise ValueError("INVALID_TEXT")
        # Reject unpaired surrogates even on unbounded internal text groups.
        value.encode("utf-16-le")
    except UnicodeError:
        raise ValueError("INVALID_TEXT") from None
    if (field == FieldId.PERIOD and value not in PERIODS) or (
        field == FieldId.EXPERIENCE and value not in EXPERIENCES
    ):
        raise ValueError("INVALID_ENUM")
    return value


class SourceRef(Contract):
    receipt_id: str = Field(min_length=1)
    actor_id: str = Field(min_length=1)
    recorded_revision: int = Field(ge=1)


class AcceptanceReceipt(Contract):
    suggestion_id: str
    display_message_id: str
    input_receipt_id: str
    owner_id: str
    session_id: str
    input_revision: int = Field(ge=1)
    selected_suggestion_ids: tuple[str, ...] | None = Field(
        default=None, min_length=1, max_length=3, exclude_if=lambda value: value is None
    )

    @field_validator("selected_suggestion_ids")
    @classmethod
    def unique_members(cls, value):
        if value is not None and len(set(value)) != len(value):
            raise ValueError("Accepted member IDs must be unique")
        return value


def compose_deliverables(values: list[str]) -> str:
    """Canonical multi-choice value, in label order; no model composition."""
    return "\n".join("• " + value for value in values)


class PendingDate(Contract):
    day: str | None = None
    reason: Literal["DATE_TIME_REQUIRED", "DATE_ANCHOR_REQUIRED", "DATE_ANCHOR_CHANGED"]

    @field_validator("day")
    @classmethod
    def valid_day(cls, value):
        return canonical_date("due_date", value) if value is not None else None

    @model_validator(mode="after")
    def precision(self):
        if self.reason == "DATE_TIME_REQUIRED" and self.day is None:
            raise ValueError("Missing time requires a verified day")
        return self


class DateRelation(Contract):
    anchor: Literal["end_date"] = "end_date"
    days_after: int = Field(ge=0, le=3650)
    anchor_day: str | None = None

    @field_validator("anchor_day")
    @classmethod
    def valid_day(cls, value):
        return canonical_date("due_date", value) if value is not None else None


class Slot(Contract):
    status: Literal["UNSET", "UNKNOWN", "SET", "SKIPPED"] = "UNSET"
    raw_text: str | None = None
    value: str | Decimal | None = None
    provenance: Literal["USER_PROVIDED", "AI_SUGGESTED"] | None = None
    source: SourceRef | None = None
    acceptance: AcceptanceReceipt | None = None
    pending_date: PendingDate | None = None
    date_relation: DateRelation | None = None

    @field_validator("value", mode="before")
    @classmethod
    def reject_float_coercion(cls, value: Any) -> Any:
        if isinstance(value, float | bool):
            raise ValueError("Draft values cannot coerce floats/bools into exact decisions")
        return value

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.status == "SET":
            if self.pending_date is not None:
                raise ValueError("A pending date is not a valid SET slot")
            if self.value is None or self.source is None or self.raw_text is None:
                raise ValueError("SET requires value and source")
            if self.provenance not in {"USER_PROVIDED", "AI_SUGGESTED"}:
                raise ValueError("SET requires provenance")
            if (self.provenance == "AI_SUGGESTED") != (self.acceptance is not None):
                raise ValueError("AI suggestion requires explicit acceptance receipt")
        elif self.value is not None or self.provenance is not None or self.acceptance is not None:
            raise ValueError("Non-SET slots cannot carry decisions")
        if self.pending_date and (self.status != "UNSET" or not self.raw_text or not self.source):
            raise ValueError("Pending date requires raw source and UNSET status")
        return self


class FactCandidate(Contract):
    field_id: FieldId
    status: Literal["SET", "UNKNOWN", "SKIPPED", "PENDING"] = "SET"
    raw_text: str
    value: Any = None
    pending_date: PendingDate | None = None
    date_relation: DateRelation | None = None


class CandidateIssue(Contract):
    field_id: FieldId
    code: str
    raw_text: str
    candidates: list[Any] = Field(default_factory=list)
    receipt_id: str


class Suggestion(Contract):
    suggestion_id: str
    field_id: FieldId
    value: str | Decimal
    raw_text: str
    status: Literal["PROPOSED", "ACCEPTED", "REJECTED", "SUPERSEDED"] = "PROPOSED"
    input_revision: int = Field(ge=1)
    display_message_id: str | None = None
    choice_batch_id: str | None = None
    label: Literal["A", "B", "C"] | None = None
    rationale: str = ""


class DescriptionCandidate(Contract):
    version: int = Field(ge=1)
    text: str
    input_revision: int = Field(ge=1)
    input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_id: str
    included_fields: tuple[FieldId, ...] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @field_validator("text")
    @classmethod
    def valid_text(cls, value: str) -> str:
        if not value.strip() or utf16_length(value) > 5000:
            raise ValueError("Description must be nonblank and <=5000 UTF-16 units")
        return value


class PreviewRef(Contract):
    version: int = Field(ge=1)
    bound_revision: int = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    display_message_id: str | None = None
    confirmation_code: str | None = Field(
        default=None, pattern=r"^[A-Z2-7]{16}$", exclude_if=lambda v: v is None
    )


class ConfirmationRef(Contract):
    preview_version: int = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed_from_revision: int = Field(ge=1)
    confirmed_at_revision: int = Field(ge=2)
    actor_id: str
    receipt_id: str
    confirmed_at: str | None = Field(default=None, exclude_if=lambda v: v is None)


class DraftState(Contract):
    kind: Literal["project_draft"] = "project_draft"
    schema_version: Literal[2] = 2
    draft_id: str
    session_id: str
    owner_id: str
    revision: int = Field(default=1, ge=1)
    stage: Literal["COLLECTING", "READY_FOR_REVIEW", "CONFIRMED_DRAFT"] = "COLLECTING"
    slots: dict[FieldId, Slot]
    issues: list[CandidateIssue] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    description_candidate: DescriptionCandidate | None = None
    active_preview: PreviewRef | None = None
    active_confirmation: ConfirmationRef | None = None

    @classmethod
    def new(cls, draft_id: str, session_id: str, owner_id: str) -> Self:
        return cls(
            draft_id=draft_id,
            session_id=session_id,
            owner_id=owner_id,
            slots={key: Slot() for key in FieldId},
        )

    @property
    def missing_required(self) -> list[FieldId]:
        return [key for key in REQUIRED if self.slots[key].status != "SET"]

    def input_hash(self) -> str:
        body = {k: v.model_dump(mode="json") for k, v in self.slots.items()}
        return hashlib.sha256(
            json.dumps(body, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    @property
    def ready(self) -> bool:
        candidate = self.description_candidate
        return (
            not self.missing_required
            and candidate is not None
            and (
                candidate.input_hash == self.input_hash()
                and candidate.input_revision <= self.revision
            )
        )

    @model_validator(mode="after")
    def invariant(self) -> Self:
        if set(self.slots) != set(FieldId):
            raise ValueError("Draft catalogue mismatch")
        for key, slot in self.slots.items():
            if (slot.pending_date or slot.date_relation) and key not in DATE_FIELDS:
                raise ValueError("Date metadata belongs only to date slots")
            if slot.date_relation and key != FieldId.DUE_DATE:
                raise ValueError("Only due_date can depend on end_date")
            if slot.source and (
                slot.source.actor_id != self.owner_id
                or slot.source.recorded_revision > self.revision
            ):
                raise ValueError("Source ownership/revision mismatch")
            if key in REQUIRED and slot.status == "SKIPPED":
                raise ValueError("Required field cannot be skipped")
            if slot.status == "SET":
                self.slots[key] = slot.model_copy(update={"value": typed_value(key, slot.value)})
                if (
                    slot.source.actor_id != self.owner_id
                    or slot.source.recorded_revision > self.revision
                ):
                    raise ValueError("Source ownership/revision mismatch")
                if slot.acceptance:
                    a = slot.acceptance
                    if a.selected_suggestion_ids is not None:
                        ids = a.selected_suggestion_ids
                        members = [
                            s for sid in ids for s in self.suggestions if s.suggestion_id == sid
                        ]
                        if (
                            key != FieldId.DELIVERABLES
                            or len(ids) < 2
                            or len(members) != len(ids)
                            or a.suggestion_id != ids[0]
                            or a.owner_id != self.owner_id
                            or a.session_id != self.session_id
                            or a.input_receipt_id != slot.source.receipt_id
                            or a.input_revision + 1 != slot.source.recorded_revision
                            or not a.display_message_id
                            or any(
                                s.status != "ACCEPTED"
                                or s.field_id != key
                                or s.input_revision != a.input_revision
                                or s.display_message_id != a.display_message_id
                                or not s.choice_batch_id
                                or not s.label
                                for s in members
                            )
                            or len({s.choice_batch_id for s in members}) != 1
                            or len({s.label for s in members}) != len(members)
                            or [s.label for s in members] != sorted(s.label for s in members)
                            or self.slots[key].value
                            != compose_deliverables([str(s.value) for s in members])
                            or any(
                                (s.status == "ACCEPTED") != (s.suggestion_id in ids)
                                or (s.suggestion_id not in ids and s.status != "REJECTED")
                                for s in self.suggestions
                                if s.choice_batch_id == members[0].choice_batch_id
                            )
                        ):
                            raise ValueError(
                                "Multi acceptance must bind all displayed selected members and composed value"
                            )
                        continue
                    match = next(
                        (s for s in self.suggestions if s.suggestion_id == a.suggestion_id), None
                    )
                    if (
                        a.owner_id != self.owner_id
                        or a.session_id != self.session_id
                        or a.input_receipt_id != slot.source.receipt_id
                        or a.input_revision >= slot.source.recorded_revision
                        or not match
                        or match.status != "ACCEPTED"
                        or match.field_id != key
                        or typed_value(key, match.value) != self.slots[key].value
                        or not a.display_message_id
                        or match.display_message_id != a.display_message_id
                        or match.input_revision != a.input_revision
                    ):
                        raise ValueError("Acceptance does not bind a displayed accepted suggestion")
        start, end = self.slots[FieldId.START_DATE], self.slots[FieldId.END_DATE]
        if start.status == end.status == "SET" and end.value < start.value:
            raise ValueError("END_BEFORE_START")
        due = self.slots[FieldId.DUE_DATE]
        if due.status == "SET" and due.date_relation:
            from datetime import date, timedelta

            anchor_day = (
                str(end.value)[:10]
                if end.status == "SET"
                else (end.pending_date.day if end.pending_date else None)
            )
            relation = due.date_relation
            if (
                not anchor_day
                or relation.anchor_day != anchor_day
                or due.value
                != (
                    date.fromisoformat(anchor_day) + timedelta(days=relation.days_after)
                ).isoformat()
            ):
                raise ValueError("Date relation is stale or inconsistent")
        if self.stage != "COLLECTING" and not self.ready:
            raise ValueError("READY requires current description and required fields")
        if self.stage == "CONFIRMED_DRAFT":
            a, p = self.active_confirmation, self.active_preview
            if (
                not a
                or not p
                or not p.display_message_id
                or a.actor_id != self.owner_id
                or a.preview_version != p.version
                or a.content_hash != p.content_hash
                or a.confirmed_from_revision != p.bound_revision
                or a.confirmed_at_revision != self.revision
            ):
                raise ValueError("Confirmation requires bound preview/delivery evidence")
        elif self.active_confirmation is not None:
            raise ValueError("Confirmation inconsistent with stage")
        return self
