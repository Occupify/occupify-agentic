"""Pydantic input/output schemas for UC5 Project Draft V2 skills."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.features.project_drafts.schemas import utf16_length
from app.features.project_drafts.understanding import Understanding

DraftTurnUnderstanding = Understanding


class DraftTurnInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    state: dict[str, Any] = Field(description="Authoritative current Project Draft state.")
    current_message: str = Field(min_length=1, description="Cleaned user message for this turn.")
    optional_walk: dict[str, Any] | None = Field(
        default=None,
        description="Current optional-field walk context showing which optional field was last asked.",
    )
    last_asked_fields: list[str] = Field(
        default_factory=list,
        description="Required/optional field IDs most recently asked by the assistant.",
    )
    current_view_offer: dict[str, Any] | None = Field(
        default=None,
        description="Current delivered view-offer context if any.",
    )
    core_creation_status: dict[str, Any] | None = Field(
        default=None,
        description="Latest Core publication status if a publish request already exists.",
    )
    business_date: dict[str, Any] | None = Field(
        default=None,
        description="Current Vietnam business date metadata for date parsing.",
    )


class ProjectDescriptionInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    persisted_slots: dict[str, dict[str, Any]] = Field(
        description="Committed SET slots with their recorded values, raw_text, and provenance."
    )
    omitted_fields: dict[str, str] = Field(
        default_factory=dict,
        description="Non-SET fields and their omission status (UNSET, UNKNOWN, SKIPPED).",
    )
    rewrite_request: str | None = Field(
        default=None,
        description="Optional style/tone rewrite request from the employer.",
    )


class ProjectDescriptionOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(
        min_length=1,
        description="Plain-text Vietnamese project description synthesized strictly from SET slots (<=5000 UTF-16 units).",
    )

    @field_validator("description")
    @classmethod
    def validate_description(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or utf16_length(cleaned) > 5000:
            raise ValueError("Description must be nonblank and <=5000 UTF-16 units")
        return cleaned
