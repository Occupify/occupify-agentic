import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.skill_schemas.project_requirements import (
    ClarificationInput,
    ClarificationResult,
    RequirementAnalysisInput,
    RequirementAnalysisResult,
    RequirementFact,
    RequirementProvenance,
    RequirementStatus,
    SpecificationBuilderInput,
    SpecificationBuilderResult,
    validate_clarification_result,
    validate_requirement_analysis_result,
    validate_specification_builder_result,
)


def _fact(
    field_id: str,
    value: str | None,
    provenance: RequirementProvenance = RequirementProvenance.USER_PROVIDED,
    status: RequirementStatus = RequirementStatus.CONFIRMED,
) -> RequirementFact:
    return RequirementFact(
        field_id=field_id,
        value=value,
        provenance=provenance,
        status=status,
    )


def test_requirement_provenance_and_status_are_independent():
    accepted_suggestion = _fact(
        "platform",
        "Responsive web application",
        RequirementProvenance.AI_SUGGESTED,
        RequirementStatus.CONFIRMED,
    )
    assert accepted_suggestion.provenance == RequirementProvenance.AI_SUGGESTED
    assert accepted_suggestion.status == RequirementStatus.CONFIRMED

    user_replacement = _fact(
        "platform",
        "Native mobile app",
        RequirementProvenance.USER_PROVIDED,
        RequirementStatus.CONFIRMED,
    )
    assert user_replacement.provenance == RequirementProvenance.USER_PROVIDED


def test_skipped_requirement_has_no_fabricated_value():
    skipped = _fact("timeline", None, status=RequirementStatus.SKIPPED)
    assert skipped.value is None
    with pytest.raises(ValidationError, match="fabricated value"):
        _fact("timeline", "Next month", status=RequirementStatus.SKIPPED)
    with pytest.raises(ValidationError, match="explicit user decision"):
        _fact("timeline", None, RequirementProvenance.AI_SUGGESTED, RequirementStatus.SKIPPED)


def test_ai_suggestions_must_remain_proposed_and_explain_themselves():
    with pytest.raises(ValidationError, match="remain PROPOSED"):
        RequirementAnalysisResult.model_validate(
            {
                "extracted_requirements": [],
                "suggested_requirements": [
                    {
                        "field_id": "notifications",
                        "value": "Send order notifications",
                        "provenance": "AI_SUGGESTED",
                        "status": "CONFIRMED",
                    }
                ],
                "missing_fields": [],
                "ambiguities": [],
                "conflicts": [],
                "reasons_for_suggestions": {"notifications": "Useful"},
                "skipped_fields": [],
            }
        )

    with pytest.raises(ValidationError, match="include a reason"):
        RequirementAnalysisResult.model_validate(
            {
                "extracted_requirements": [],
                "suggested_requirements": [
                    {
                        "field_id": "notifications",
                        "value": "Send order notifications",
                        "provenance": "AI_SUGGESTED",
                        "status": "PROPOSED",
                    }
                ],
                "missing_fields": [],
                "ambiguities": [],
                "conflicts": [],
                "reasons_for_suggestions": {},
                "skipped_fields": [],
            }
        )


def test_analysis_result_must_preserve_confirmed_facts_and_skips():
    input_data = RequirementAnalysisInput(
        project_idea="Build a booking site",
        existing_requirements=[
            _fact("platform", "Web", RequirementProvenance.AI_SUGGESTED),
            _fact("timeline", None, status=RequirementStatus.SKIPPED),
        ],
        skipped_fields=["budget"],
    )
    complete_result = RequirementAnalysisResult(
        extracted_requirements=[
            input_data.existing_requirements[0],
            input_data.existing_requirements[1],
        ],
        suggested_requirements=[],
        missing_fields=[],
        ambiguities=[],
        conflicts=[],
        reasons_for_suggestions={},
        skipped_fields=["timeline", "budget"],
    )
    validate_requirement_analysis_result(input_data, complete_result)

    missing_confirmed = RequirementAnalysisInput(
        project_idea="Build a booking site",
        existing_requirements=[_fact("platform", "Web")],
    )
    result_without_confirmed = complete_result.model_copy(
        update={"extracted_requirements": [], "skipped_fields": []}
    )
    with pytest.raises(ValueError, match="preserve confirmed"):
        validate_requirement_analysis_result(missing_confirmed, result_without_confirmed)


def test_clarification_is_limited_to_three_and_filters_confirmed_or_skipped():
    questions = [
        {
            "field_id": f"missing_{index}",
            "question": "What do you need?",
            "priority": 3,
            "can_skip": True,
        }
        for index in range(3)
    ]
    result = ClarificationResult(questions=questions)
    assert len(result.questions) == 3
    with pytest.raises(ValidationError):
        ClarificationResult(questions=questions + [questions[0]])

    input_data = ClarificationInput(
        requirements=[
            _fact("platform", "Web"),
            _fact("timeline", None, status=RequirementStatus.SKIPPED),
        ]
    )
    validate_clarification_result(input_data, result)
    with pytest.raises(ValueError, match="confirmed or skipped"):
        validate_clarification_result(
            input_data,
            ClarificationResult(
                questions=[
                    {
                        "field_id": "platform",
                        "question": "Which platform?",
                        "priority": 1,
                        "can_skip": False,
                    }
                ]
            ),
        )


def test_clarification_rejects_duplicate_field_questions():
    result = ClarificationResult(
        questions=[
            {"field_id": "budget", "question": "What budget?", "priority": 1, "can_skip": True},
            {
                "field_id": "budget",
                "question": "How much can you spend?",
                "priority": 2,
                "can_skip": True,
            },
        ]
    )
    with pytest.raises(ValueError, match="must not repeat"):
        validate_clarification_result(ClarificationInput(), result)


def test_clarification_input_supports_conflicts_and_legacy_inputs():
    legacy_input = ClarificationInput.model_validate(
        {
            "requirements": [],
            "missing_fields": [],
            "ambiguities": [],
        }
    )
    assert legacy_input.conflicts == []

    conflict_input = ClarificationInput.model_validate(
        {
            "requirements": [],
            "missing_fields": [],
            "ambiguities": [],
            "conflicts": [
                {
                    "field_id": "platform",
                    "description": "The platform requirements conflict.",
                    "statements": ["Web only", "Native phone apps required"],
                }
            ],
        }
    )
    result = ClarificationResult(
        questions=[
            {
                "field_id": "platform",
                "question": "Should the project support a website, native phone apps, or both?",
                "priority": 1,
                "suggested_answers": ["Website only", "Phone apps only", "Both"],
                "can_skip": False,
            }
        ]
    )
    validate_clarification_result(conflict_input, result)
    assert result.questions[0].field_id == conflict_input.conflicts[0].field_id


def test_ambiguities_and_conflicts_require_multiple_explicit_options():
    ambiguous = RequirementAnalysisResult(
        extracted_requirements=[],
        suggested_requirements=[],
        missing_fields=[],
        ambiguities=[
            {
                "field_id": "platform",
                "description": "Platform is unclear",
                "interpretations": ["Web", "Mobile"],
            }
        ],
        conflicts=[
            {
                "field_id": "platform",
                "description": "Statements conflict",
                "statements": ["Web only", "Native apps required"],
            }
        ],
        reasons_for_suggestions={},
        skipped_fields=[],
    )
    assert len(ambiguous.ambiguities[0].interpretations) == 2
    assert len(ambiguous.conflicts[0].statements) == 2


def test_specification_cannot_fill_a_skipped_field():
    with pytest.raises(ValidationError, match="Skipped fields"):
        SpecificationBuilderResult.model_validate(
            {
                "specification": {
                    "budget": {
                        "field_id": "budget",
                        "value": "USD 5,000",
                        "provenance": "AI_SUGGESTED",
                        "status": "PROPOSED",
                    },
                    "skipped_fields": ["budget"],
                }
            }
        )


def test_specification_result_preserves_confirmed_skipped_and_missing_input():
    input_data = SpecificationBuilderInput(
        requirements=[
            _fact("platform", "Web"),
            _fact("timeline", None, status=RequirementStatus.SKIPPED),
        ],
        missing_fields=[{"field_id": "budget", "reason": "The employer has not shared a budget."}],
        skipped_fields=["timeline"],
    )
    specification = SpecificationBuilderResult(
        specification={
            "technical_requirements": [input_data.requirements[0]],
            "unresolved_information": input_data.missing_fields,
            "skipped_fields": ["timeline"],
        }
    )
    validate_specification_builder_result(input_data, specification)

    with pytest.raises(ValueError, match="preserve confirmed"):
        validate_specification_builder_result(
            input_data,
            SpecificationBuilderResult(
                specification={
                    "unresolved_information": input_data.missing_fields,
                    "skipped_fields": ["timeline"],
                }
            ),
        )


UC5_EXAMPLE_CASES = [
    pytest.param(skill, scenario, input_model, output_model, validator, id=f"{skill}-{scenario}")
    for skill, input_model, output_model, validator in [
        (
            "analyze-project-requirements",
            RequirementAnalysisInput,
            RequirementAnalysisResult,
            validate_requirement_analysis_result,
        ),
        (
            "design-clarification-questions",
            ClarificationInput,
            ClarificationResult,
            validate_clarification_result,
        ),
        (
            "build-project-specification",
            SpecificationBuilderInput,
            SpecificationBuilderResult,
            validate_specification_builder_result,
        ),
    ]
    for scenario in ("normal", "incomplete", "ambiguous")
]


@pytest.mark.parametrize(
    ("skill", "scenario", "input_model", "output_model", "cross_validator"),
    UC5_EXAMPLE_CASES,
)
def test_uc5_example_pair_validates_input_output_and_business_rules(
    skill, scenario, input_model, output_model, cross_validator
):
    examples_dir = Path("skills/project_requirements") / skill / "examples"
    input_data = input_model.model_validate(
        json.loads((examples_dir / f"{scenario}.input.json").read_text(encoding="utf-8"))
    )
    result = output_model.model_validate(
        json.loads((examples_dir / f"{scenario}.output.json").read_text(encoding="utf-8"))
    )
    cross_validator(input_data, result)


def test_invalid_structured_input_example_is_rejected():
    with pytest.raises(ValidationError):
        RequirementAnalysisInput.model_validate(
            {
                "project_idea": "",
                "existing_requirements": [],
                "skipped_fields": [],
                "unexpected": "not allowed",
            }
        )


def test_invalid_skill_output_fails_validation():
    with pytest.raises(ValidationError):
        ClarificationResult.model_validate(
            {"questions": [{"field_id": "budget", "priority": 6, "can_skip": True}]}
        )


def test_schema_valid_pair_with_confirmed_mismatch_fails_cross_validation():
    input_data = RequirementAnalysisInput(
        project_idea="Build a platform",
        existing_requirements=[_fact("platform", "Native mobile application")],
    )
    result = RequirementAnalysisResult(
        extracted_requirements=[_fact("platform", "Web application")],
        suggested_requirements=[],
        missing_fields=[],
        ambiguities=[],
        conflicts=[],
        reasons_for_suggestions={},
        skipped_fields=[],
    )

    with pytest.raises(ValueError, match="preserve confirmed"):
        validate_requirement_analysis_result(input_data, result)
