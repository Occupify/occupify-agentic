"""Authoritative UC5 business state; independent of chat and execution status."""

import json
import re
from datetime import datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.db.models import utc_now
from app.skill_schemas.project_requirements import (
    ClarificationQuestion,
    MissingRequirement,
    ProjectSpecification,
    RequirementAmbiguity,
    RequirementConflict,
    RequirementFact,
)


def normalize_field_id(value: str) -> str:
    """Syntactic normalization only; no semantic aliases. Dots delimit namespaces."""
    normalized = re.sub(r"[\s-]+", "_", value.strip().lower())
    if len(normalized) > 100 or not re.fullmatch(
        r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*", normalized
    ):
        raise ValueError("Invalid requirement field identifier")
    return normalized


class UC5Stage(StrEnum):
    COLLECTING = "COLLECTING"
    REVIEW = "REVIEW"
    APPROVED = "APPROVED"


class QuestionStatus(StrEnum):
    PENDING = "PENDING"
    ANSWERED = "ANSWERED"
    SKIPPED = "SKIPPED"
    UNRESOLVED = "UNRESOLVED"


class ClarificationProgress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asked_count: int = Field(default=0, ge=0)
    last_question: ClarificationQuestion | None = None
    status: QuestionStatus = QuestionStatus.UNRESOLVED


class SpecificationReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class UC5State(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: str
    user_id: str
    stage: UC5Stage = UC5Stage.COLLECTING
    requirements: dict[str, RequirementFact] = Field(default_factory=dict)
    missing_fields: dict[str, MissingRequirement] = Field(default_factory=dict)
    ambiguities: dict[str, RequirementAmbiguity] = Field(default_factory=dict)
    conflicts: dict[str, RequirementConflict] = Field(default_factory=dict)
    clarification: dict[str, ClarificationProgress] = Field(default_factory=dict)
    current_specification: SpecificationReference | None = None
    approved_by: str | None = None
    approved_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def next_action(self) -> str:
        if self.stage == UC5Stage.REVIEW:
            return "Request an explicit Employer review decision"
        if self.stage == UC5Stage.APPROVED:
            return "Await future publishing phase"
        return "Continue requirement clarification"

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        for collection in (
            self.requirements,
            self.missing_fields,
            self.ambiguities,
            self.conflicts,
        ):
            for key, item in collection.items():
                if normalize_field_id(key) != key or key != item.field_id:
                    raise ValueError("Field keys must match canonical field identifiers")
        for key, progress in self.clarification.items():
            if normalize_field_id(key) != key or (
                progress.last_question and progress.last_question.field_id != key
            ):
                raise ValueError("Question keys must match canonical field identifiers")
        if (self.stage == UC5Stage.COLLECTING) != (self.current_specification is None):
            raise ValueError("Review and approval require a specification reference")
        if self.stage == UC5Stage.APPROVED:
            if self.approved_by != self.user_id or self.approved_at is None:
                raise ValueError("Approval requires the owning Employer and timestamp")
        elif self.approved_by is not None or self.approved_at is not None:
            raise ValueError("Only APPROVED state may carry active approval")
        return self


class UC5SessionRead(BaseModel):
    revision: int
    state: UC5State


class UC5ChangeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    session_id: str
    revision: int
    operation: str
    field_id: str | None
    actor_type: str
    actor_id: str
    old_value: Any
    new_value: Any
    created_at: datetime


class UC5VersionRead(BaseModel):
    version: int
    content_hash: str
    specification: ProjectSpecification
    created_at: datetime


class UC5Recovery(BaseModel):
    workflow: UC5SessionRead
    specification: UC5VersionRead | None
    context: str


def build_context_snapshot(state: UC5State) -> str:
    """Stable JSON data for future context assembly; never consult user-level memory."""
    data = state.model_dump(mode="json", exclude={"updated_at", "approved_at"})
    data["next_action"] = state.next_action
    # Requirements retain status/provenance; clarification retains counts and pending state.
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
