"""Deterministic business operations. No LLM output can patch this state.

Employer operations are called only by a trusted application service after an
explicit user action. This module is deliberately not registered as agent tools.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from app.db.models import utc_now
from app.features.project_requirements.schemas import (
    ClarificationProgress,
    QuestionStatus,
    SpecificationReference,
    UC5Stage,
    UC5State,
    normalize_field_id,
)
from app.skill_schemas.project_requirements import (
    ClarificationQuestion,
    MissingRequirement,
    ProjectSpecification,
    RequirementAmbiguity,
    RequirementConflict,
    RequirementFact,
    RequirementProvenance,
    RequirementStatus,
    SpecificationBuilderInput,
    SpecificationBuilderResult,
    validate_specification_builder_result,
)


@dataclass(frozen=True)
class Change:
    operation: str
    field_id: str | None
    actor_type: str
    old_value: Any
    new_value: Any


def content_hash(specification: ProjectSpecification) -> str:
    canonical = json.dumps(
        specification.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class UC5Workflow:
    def __init__(self, state: UC5State):
        # Failed operations cannot mutate a caller's authoritative state.
        self.state = state.model_copy(deep=True)
        self.changes: list[Change] = []
        self.specification: ProjectSpecification | None = None

    def _change(self, operation: str, field: str | None, actor: str, old: Any, new: Any) -> None:
        if old == new:
            raise ValueError("Operation makes no business change")
        self.changes.append(Change(operation, field, actor, old, new))
        self.state.updated_at = utc_now()

    def _invalidate_review(self, actor: str) -> None:
        if self.state.stage != UC5Stage.COLLECTING:
            old = self._review_metadata()
            self.state.stage = UC5Stage.COLLECTING
            self.state.current_specification = None
            self.state.approved_by = None
            self.state.approved_at = None
            self._change("invalidate_review", None, actor, old, self._review_metadata())

    def _review_metadata(self) -> dict[str, Any]:
        return self.state.model_dump(
            mode="json", include={"stage", "current_specification", "approved_by", "approved_at"}
        )

    def _put_fact(self, operation: str, fact: RequirementFact, actor: str) -> None:
        field = fact.field_id
        old = self.state.requirements.get(field)
        resolves = fact.status in (RequirementStatus.CONFIRMED, RequirementStatus.SKIPPED)
        progress = self.state.clarification.get(field)
        target_status = (
            QuestionStatus.SKIPPED
            if fact.status == RequirementStatus.SKIPPED
            else QuestionStatus.ANSWERED
        )
        issues = (
            {
                name: collection[field].model_dump(mode="json")
                for name, collection in (
                    ("missing", self.state.missing_fields),
                    ("ambiguity", self.state.ambiguities),
                    ("conflict", self.state.conflicts),
                )
                if field in collection
            }
            if resolves
            else {}
        )
        # Reaffirming an unchanged fact can still answer a newly asked question.
        progress_changes = resolves and progress is not None and progress.status != target_status
        if old == fact and not issues and not progress_changes:
            raise ValueError("Operation makes no business change")
        if old != fact:
            self._change(
                operation,
                field,
                actor,
                old.model_dump(mode="json") if old else None,
                fact.model_dump(mode="json"),
            )
        self._invalidate_review(actor)
        self.state.requirements[field] = fact
        if resolves:
            if issues:
                self._change("resolve_issues", field, actor, issues, None)
            self.state.missing_fields.pop(field, None)
            self.state.ambiguities.pop(field, None)
            self.state.conflicts.pop(field, None)
            if progress_changes:
                before = progress.model_dump(mode="json")
                progress.status = target_status
                self._change(
                    "resolve_question", field, actor, before, progress.model_dump(mode="json")
                )

    def propose_ai(self, field: str, value: str) -> None:
        field = normalize_field_id(field)
        existing = self.state.requirements.get(field)
        if existing and existing.status != RequirementStatus.PROPOSED:
            raise ValueError("AI proposals cannot replace confirmed or skipped requirements")
        self._put_fact(
            "propose_ai",
            RequirementFact(
                field_id=field,
                value=value,
                provenance=RequirementProvenance.AI_SUGGESTED,
                status=RequirementStatus.PROPOSED,
            ),
            "AI",
        )

    def confirm_user(self, field: str, value: str) -> None:
        field = normalize_field_id(field)
        existing = self.state.requirements.get(field)
        if existing and existing.status == RequirementStatus.SKIPPED:
            raise ValueError("Explicitly reopen a skipped field before confirming it")
        self._put_fact(
            "confirm_user",
            RequirementFact(
                field_id=field,
                value=value,
                provenance=RequirementProvenance.USER_PROVIDED,
                status=RequirementStatus.CONFIRMED,
            ),
            "EMPLOYER",
        )

    def accept_ai(self, field: str) -> None:
        field = normalize_field_id(field)
        fact = self.state.requirements.get(field)
        if (
            not fact
            or fact.status != RequirementStatus.PROPOSED
            or fact.provenance != RequirementProvenance.AI_SUGGESTED
        ):
            raise ValueError("Only a proposed AI suggestion can be accepted")
        self._put_fact(
            "accept_ai",
            RequirementFact(
                field_id=field,
                value=fact.value,
                provenance=fact.provenance,
                status=RequirementStatus.CONFIRMED,
            ),
            "EMPLOYER",
        )

    def skip(self, field: str) -> None:
        field = normalize_field_id(field)
        progress = self.state.clarification.get(field)
        if (
            progress
            and progress.status == QuestionStatus.PENDING
            and progress.last_question
            and not progress.last_question.can_skip
        ):
            raise ValueError("This pending clarification cannot be skipped")
        self._put_fact(
            "skip",
            RequirementFact(
                field_id=field,
                value=None,
                provenance=RequirementProvenance.USER_PROVIDED,
                status=RequirementStatus.SKIPPED,
            ),
            "EMPLOYER",
        )

    def reopen(self, field: str) -> None:
        field = normalize_field_id(field)
        fact = self.state.requirements.get(field)
        if not fact or fact.status != RequirementStatus.SKIPPED:
            raise ValueError("Only a skipped field can be reopened")
        self._change("reopen", field, "EMPLOYER", fact.model_dump(mode="json"), None)
        self._invalidate_review("EMPLOYER")
        del self.state.requirements[field]
        self.state.missing_fields[field] = MissingRequirement(
            field_id=field, reason="Employer reopened this field"
        )
        if field in self.state.clarification:
            progress = self.state.clarification[field]
            before = progress.model_dump(mode="json")
            progress.status = QuestionStatus.UNRESOLVED
            self._change(
                "reopen_question", field, "EMPLOYER", before, progress.model_dump(mode="json")
            )

    def record_question(self, question: ClarificationQuestion) -> None:
        field = normalize_field_id(question.field_id)
        question = ClarificationQuestion.model_validate(
            question.model_dump(mode="json") | {"field_id": field}
        )
        fact = self.state.requirements.get(field)
        if fact and fact.status == RequirementStatus.SKIPPED:
            raise ValueError("Questions cannot automatically reopen skipped fields")
        previous = self.state.clarification.get(field)
        if previous and previous.status == QuestionStatus.PENDING:
            raise ValueError("Resolve the pending question before asking again")
        progress = ClarificationProgress(
            asked_count=(previous.asked_count if previous else 0) + 1,
            last_question=question,
            status=QuestionStatus.PENDING,
        )
        self._change(
            "ask_question",
            field,
            "AI",
            previous.model_dump(mode="json") if previous else None,
            progress.model_dump(mode="json"),
        )
        self._invalidate_review("AI")
        self.state.clarification[field] = progress

    def respond(self, field: str, value: str | None) -> None:
        field = normalize_field_id(field)
        progress = self.state.clarification.get(field)
        if not progress or progress.status != QuestionStatus.PENDING:
            raise ValueError("No pending question for this field")
        if value is not None:
            self.confirm_user(field, value)
        else:
            before = progress.model_dump(mode="json")
            progress.status = QuestionStatus.UNRESOLVED
            self._change(
                "unresolved_response", field, "EMPLOYER", before, progress.model_dump(mode="json")
            )
            self._invalidate_review("EMPLOYER")

    def record_issues(
        self,
        field: str,
        missing: MissingRequirement | None = None,
        ambiguity: RequirementAmbiguity | None = None,
        conflict: RequirementConflict | None = None,
    ) -> None:
        """Accept field-level observations; cannot promote or change a fact."""
        field = normalize_field_id(field)
        fact = self.state.requirements.get(field)
        if fact and fact.status == RequirementStatus.SKIPPED:
            raise ValueError("Skipped fields cannot be automatically reopened")
        if missing and fact:
            raise ValueError("A field with a fact is not missing")
        collections = (self.state.missing_fields, self.state.ambiguities, self.state.conflicts)
        items = (missing, ambiguity, conflict)
        if any(item and item.field_id != field for item in items):
            raise ValueError("Observation field identity mismatch")
        before = [c[field].model_dump(mode="json") if field in c else None for c in collections]
        after = [item.model_dump(mode="json") if item else None for item in items]
        self._change("record_issues", field, "AI", before, after)
        self._invalidate_review("AI")
        for collection, item in zip(collections, items, strict=True):
            if item:
                collection[field] = item.model_copy(deep=True)
            else:
                collection.pop(field, None)

    def prepare_review(self, specification: ProjectSpecification, version: int) -> None:
        if self.state.stage != UC5Stage.COLLECTING:
            raise ValueError("Only COLLECTING can submit a review proposal")
        # Revalidate mutable Pydantic inputs at the boundary.
        specification = ProjectSpecification.model_validate(specification.model_dump(mode="json"))
        if (
            not specification.title
            or not specification.description
            or any(
                fact.status == RequirementStatus.SKIPPED
                for fact in (specification.title, specification.description)
            )
        ):
            raise ValueError("A review proposal requires title and description")
        validate_specification_builder_result(
            SpecificationBuilderInput(
                requirements=list(self.state.requirements.values()),
                missing_fields=list(self.state.missing_fields.values()),
                skipped_fields=[
                    f.field_id
                    for f in self.state.requirements.values()
                    if f.status == RequirementStatus.SKIPPED
                ],
            ),
            SpecificationBuilderResult(specification=specification),
        )
        facts = []
        for key, value in specification:
            if isinstance(value, RequirementFact):
                if key in {"title", "description", "budget", "timeline"} and value.field_id != key:
                    raise ValueError("Specification field identity mismatch")
                facts.append(value)
            elif isinstance(value, list):
                facts.extend(item for item in value if isinstance(item, RequirementFact))
        if len({f.field_id for f in facts}) != len(facts):
            raise ValueError("Duplicate specification field")
        for fact in facts:
            if self.state.requirements.get(fact.field_id) != fact:
                raise ValueError(
                    "Store specification facts through explicit requirement operations first"
                )
        skipped = {
            f.field_id
            for f in self.state.requirements.values()
            if f.status == RequirementStatus.SKIPPED
        }
        if set(specification.skipped_fields) != skipped:
            raise ValueError("Specification skipped fields must match authoritative state")
        before = self._review_metadata()
        reference = SpecificationReference(
            version=version, content_hash=content_hash(specification)
        )
        self.state.stage = UC5Stage.REVIEW
        self.state.current_specification = reference
        self.specification = specification
        self._change("prepare_review", None, "AI", before, self._review_metadata())

    def request_revision(self) -> None:
        if self.state.stage != UC5Stage.REVIEW:
            raise ValueError("Only REVIEW can request revision")
        self._invalidate_review("EMPLOYER")

    def approve(self, version: int, expected_hash: str, employer_id: str) -> None:
        if self.state.stage != UC5Stage.REVIEW or employer_id != self.state.user_id:
            raise ValueError("Only the owning Employer can approve a reviewed proposal")
        reference = self.state.current_specification
        if not reference or reference.version != version or reference.content_hash != expected_hash:
            raise ValueError("Approval does not match the exact reviewed version/hash")
        before = self._review_metadata()
        self.state.stage = UC5Stage.APPROVED
        self.state.approved_by = employer_id
        self.state.approved_at = utc_now()
        self._change("approve", None, "EMPLOYER", before, self._review_metadata())
