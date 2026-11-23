"""Typed contracts for project requirement analysis skills."""

from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RequirementProvenance(StrEnum):
    """Origin of a requirement value."""

    USER_PROVIDED = "USER_PROVIDED"
    AI_SUGGESTED = "AI_SUGGESTED"


class RequirementStatus(StrEnum):
    """Lifecycle status of a requirement value."""

    PROPOSED = "PROPOSED"
    CONFIRMED = "CONFIRMED"
    SKIPPED = "SKIPPED"


class RequirementFact(BaseModel):
    """A single project requirement with separate origin and lifecycle status."""

    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[a-z][a-z0-9_.-]*$",
        description="Stable lowercase identifier for the requirement field.",
    )
    value: str | None = Field(
        description="Requirement text; must be null when the field is explicitly skipped."
    )
    provenance: RequirementProvenance = Field(description="Who supplied this value.")
    status: RequirementStatus = Field(
        description="Whether this value is proposed, confirmed, or skipped."
    )

    @model_validator(mode="after")
    def validate_skipped_value(self) -> Self:
        if self.status == RequirementStatus.SKIPPED and self.value is not None:
            raise ValueError("Skipped requirements must not contain a fabricated value")
        if (
            self.status == RequirementStatus.SKIPPED
            and self.provenance != RequirementProvenance.USER_PROVIDED
        ):
            raise ValueError("A skipped status must represent an explicit user decision")
        if self.status != RequirementStatus.SKIPPED and (
            self.value is None or not self.value.strip()
        ):
            raise ValueError("Non-skipped requirements must contain a non-empty value")
        return self


class MissingRequirement(BaseModel):
    """A field that still needs information, without inventing a value."""

    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_.-]*$")
    reason: str = Field(min_length=1, description="Why this field is considered missing.")


class RequirementAmbiguity(BaseModel):
    """A requirement whose meaning admits more than one plausible interpretation."""

    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_.-]*$")
    description: str = Field(min_length=1)
    interpretations: list[str] = Field(
        min_length=2, description="Plausible meanings requiring clarification."
    )


class RequirementConflict(BaseModel):
    """Two or more statements that cannot all be true at once."""

    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_.-]*$")
    description: str = Field(min_length=1)
    statements: list[str] = Field(
        min_length=2, description="Conflicting statements from the supplied context."
    )


class RequirementAnalysisInput(BaseModel):
    """Employer idea and any requirement observations already held by the caller."""

    model_config = ConfigDict(extra="forbid")

    project_idea: str = Field(
        min_length=1, description="The employer's current project description."
    )
    existing_requirements: list[RequirementFact] = Field(
        default_factory=list,
        description="Previously collected facts; preserve confirmed values and skipped markers.",
    )
    skipped_fields: list[str] = Field(
        default_factory=list,
        description="Fields the employer explicitly chose to skip.",
    )


class RequirementAnalysisResult(BaseModel):
    """Observations and proposals from one analysis pass, not authoritative state changes."""

    model_config = ConfigDict(extra="forbid")

    extracted_requirements: list[RequirementFact] = Field(
        description="Requirements observed in the input or existing state."
    )
    suggested_requirements: list[RequirementFact] = Field(
        description="Optional AI proposals, always AI_SUGGESTED and PROPOSED."
    )
    missing_fields: list[MissingRequirement]
    ambiguities: list[RequirementAmbiguity]
    conflicts: list[RequirementConflict]
    reasons_for_suggestions: dict[str, str] = Field(
        description="Explanation keyed by suggested requirement field identifier."
    )
    skipped_fields: list[str] = Field(
        description="Explicitly skipped fields retained from the input."
    )

    @model_validator(mode="after")
    def validate_proposals_and_skips(self) -> Self:
        for suggestion in self.suggested_requirements:
            if suggestion.provenance != RequirementProvenance.AI_SUGGESTED:
                raise ValueError("Suggested requirements must have AI_SUGGESTED provenance")
            if suggestion.status != RequirementStatus.PROPOSED:
                raise ValueError("AI suggestions must remain PROPOSED until accepted by the user")
            if suggestion.field_id not in self.reasons_for_suggestions:
                raise ValueError("Every suggested requirement must include a reason")
            if not self.reasons_for_suggestions[suggestion.field_id].strip():
                raise ValueError("Suggestion reasons must not be empty")
            if any(
                fact.field_id == suggestion.field_id and fact.status == RequirementStatus.CONFIRMED
                for fact in self.extracted_requirements
            ):
                raise ValueError("Confirmed requirements cannot be replaced with new suggestions")
        if set(self.reasons_for_suggestions) != {
            suggestion.field_id for suggestion in self.suggested_requirements
        }:
            raise ValueError("Suggestion reasons must match the suggested requirement fields")
        skipped = set(self.skipped_fields)
        if any(
            fact.field_id in skipped and fact.status != RequirementStatus.SKIPPED
            for fact in self.extracted_requirements
        ):
            raise ValueError("Skipped fields must not contain a requirement value")
        if any(fact.field_id in skipped for fact in self.suggested_requirements):
            raise ValueError("Skipped fields cannot receive fabricated suggestions")
        return self


class ClarificationInput(BaseModel):
    """Known requirement states and questions still needed for the next turn."""

    model_config = ConfigDict(extra="forbid")

    requirements: list[RequirementFact] = Field(default_factory=list)
    missing_fields: list[MissingRequirement] = Field(default_factory=list)
    ambiguities: list[RequirementAmbiguity] = Field(default_factory=list)
    conflicts: list[RequirementConflict] = Field(default_factory=list)


class ClarificationQuestion(BaseModel):
    """One concise question tied to a stable requirement field."""

    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_.-]*$")
    question: str = Field(
        min_length=1, max_length=500, description="Concise employer-facing question."
    )
    priority: int = Field(ge=1, le=5, description="1 is highest priority; 5 is lowest.")
    suggested_answers: list[str] | None = Field(
        default=None,
        description="Optional choices that help the employer answer without forcing a choice.",
    )
    can_skip: bool = Field(description="Whether the employer may explicitly skip this field.")


class ClarificationResult(BaseModel):
    """At most three candidate questions, filtered against known confirmed and skipped fields."""

    model_config = ConfigDict(extra="forbid")

    questions: list[ClarificationQuestion] = Field(max_length=3)


class JobPositionSuggestion(BaseModel):
    """A proposed marketplace role relevant to the described project."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    provenance: RequirementProvenance = RequirementProvenance.AI_SUGGESTED
    status: RequirementStatus = RequirementStatus.PROPOSED

    @model_validator(mode="after")
    def remain_an_unconfirmed_suggestion(self) -> Self:
        if (
            self.provenance != RequirementProvenance.AI_SUGGESTED
            or self.status != RequirementStatus.PROPOSED
        ):
            raise ValueError("Job positions generated by this skill must remain AI suggestions")
        return self


class SpecificationBuilderInput(BaseModel):
    """Collected requirement observations to organize into a reviewable specification."""

    model_config = ConfigDict(extra="forbid")

    requirements: list[RequirementFact] = Field(default_factory=list)
    missing_fields: list[MissingRequirement] = Field(default_factory=list)
    skipped_fields: list[str] = Field(default_factory=list)


class ProjectSpecification(BaseModel):
    """Structured project proposal with requirement facts retaining provenance and status."""

    model_config = ConfigDict(extra="forbid")

    title: RequirementFact | None = None
    description: RequirementFact | None = None
    functional_requirements: list[RequirementFact] = Field(default_factory=list)
    nonfunctional_requirements: list[RequirementFact] = Field(default_factory=list)
    scope_inclusions: list[RequirementFact] = Field(default_factory=list)
    scope_exclusions: list[RequirementFact] = Field(default_factory=list)
    technical_requirements: list[RequirementFact] = Field(default_factory=list)
    required_skills: list[RequirementFact] = Field(default_factory=list)
    deliverables: list[RequirementFact] = Field(default_factory=list)
    acceptance_criteria: list[RequirementFact] = Field(default_factory=list)
    budget: RequirementFact | None = None
    timeline: RequirementFact | None = None
    proposed_job_positions: list[JobPositionSuggestion] = Field(default_factory=list)
    unresolved_information: list[MissingRequirement] = Field(default_factory=list)
    skipped_fields: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_skipped_fields(self) -> Self:
        facts = [
            fact
            for fact in (self.title, self.description, self.budget, self.timeline)
            if fact is not None
        ]
        for collection in (
            self.functional_requirements,
            self.nonfunctional_requirements,
            self.scope_inclusions,
            self.scope_exclusions,
            self.technical_requirements,
            self.required_skills,
            self.deliverables,
            self.acceptance_criteria,
        ):
            facts.extend(collection)
        skipped = set(self.skipped_fields)
        if any(
            fact.field_id in skipped and fact.status != RequirementStatus.SKIPPED for fact in facts
        ):
            raise ValueError("Skipped fields must not contain a fabricated specification value")
        return self


class SpecificationBuilderResult(BaseModel):
    """A proposed specification for review, with no approval or publishing state."""

    model_config = ConfigDict(extra="forbid")

    specification: ProjectSpecification


def validate_requirement_analysis_result(
    input_data: RequirementAnalysisInput,
    result: RequirementAnalysisResult,
) -> None:
    """Enforce preservation rules that depend on both analysis input and output."""
    skipped = set(input_data.skipped_fields) | {
        fact.field_id
        for fact in input_data.existing_requirements
        if fact.status == RequirementStatus.SKIPPED
    }
    if not skipped.issubset(result.skipped_fields):
        raise ValueError("Analysis must preserve every explicitly skipped field")

    for existing in input_data.existing_requirements:
        if existing.status != RequirementStatus.CONFIRMED:
            continue
        if existing not in result.extracted_requirements:
            raise ValueError(
                "Analysis must preserve confirmed requirements without changing their provenance or value"
            )


def validate_clarification_result(
    input_data: ClarificationInput, result: ClarificationResult
) -> None:
    """Reject questions for fields already confirmed or explicitly skipped."""
    excluded_fields = {
        fact.field_id
        for fact in input_data.requirements
        if fact.status in (RequirementStatus.CONFIRMED, RequirementStatus.SKIPPED)
    }
    asked_fields = [question.field_id for question in result.questions]
    if len(asked_fields) != len(set(asked_fields)):
        raise ValueError("Clarification questions must not repeat a field")
    if excluded_fields.intersection(asked_fields):
        raise ValueError("Clarification questions cannot target confirmed or skipped fields")


def validate_specification_builder_result(
    input_data: SpecificationBuilderInput,
    result: SpecificationBuilderResult,
) -> None:
    """Enforce preservation of confirmed, skipped, and unresolved input facts."""
    specification = result.specification
    skipped = set(input_data.skipped_fields) | {
        fact.field_id
        for fact in input_data.requirements
        if fact.status == RequirementStatus.SKIPPED
    }
    if not skipped.issubset(specification.skipped_fields):
        raise ValueError("Specification must preserve every explicitly skipped field")

    facts = [
        fact
        for fact in (
            specification.title,
            specification.description,
            specification.budget,
            specification.timeline,
        )
        if fact is not None
    ]
    for collection in (
        specification.functional_requirements,
        specification.nonfunctional_requirements,
        specification.scope_inclusions,
        specification.scope_exclusions,
        specification.technical_requirements,
        specification.required_skills,
        specification.deliverables,
        specification.acceptance_criteria,
    ):
        facts.extend(collection)

    for existing in input_data.requirements:
        if existing.status == RequirementStatus.CONFIRMED and existing not in facts:
            raise ValueError(
                "Specification must preserve confirmed requirements without changing them"
            )

    unresolved_by_id = {field.field_id: field for field in specification.unresolved_information}
    for missing in input_data.missing_fields:
        if unresolved_by_id.get(missing.field_id) != missing:
            raise ValueError("Specification must preserve unresolved input information")
