import pytest

from app.features.project_requirements.domain import UC5Workflow
from app.features.project_requirements.schemas import UC5Stage, UC5State, normalize_field_id


def test_initial_and_invalid_transitions():
    state = UC5State(session_id="chat", user_id="employer")
    assert state.stage == UC5Stage.COLLECTING
    with pytest.raises(ValueError):
        UC5Workflow(state).request_revision()
    with pytest.raises(ValueError):
        UC5Workflow(state).approve(1, "bad-hash", "employer")


@pytest.mark.parametrize(
    "field,expected",
    [
        (" Tech Stack ", "tech_stack"),
        ("payments.method", "payments.method"),
        ("payment", "payment"),
        ("payment_method", "payment_method"),
        ("online_payment", "online_payment"),
    ],
)
def test_field_identity(field, expected):
    assert normalize_field_id(field) == expected


@pytest.mark.parametrize("field", ["", "1budget", "payment/method", "x..y", "équipe"])
def test_invalid_field_identity(field):
    with pytest.raises(ValueError):
        normalize_field_id(field)


def test_provenance_and_skip_rules():
    from app.skill_schemas.project_requirements import RequirementStatus

    workflow = UC5Workflow(UC5State(session_id="chat", user_id="employer"))
    workflow.propose_ai("Tech Stack", "React")
    assert workflow.state.requirements["tech_stack"].status == RequirementStatus.PROPOSED
    workflow.accept_ai("tech_stack")
    assert workflow.state.requirements["tech_stack"].provenance == "AI_SUGGESTED"
    workflow.confirm_user("tech_stack", "Vue")
    assert workflow.state.requirements["tech_stack"].provenance == "USER_PROVIDED"
    workflow.skip("tech_stack")
    assert workflow.state.requirements["tech_stack"].value is None
    with pytest.raises(ValueError):
        workflow.propose_ai("tech_stack", "Angular")
    workflow.reopen("tech_stack")
    assert "tech_stack" not in workflow.state.requirements
    assert "tech_stack" in workflow.state.missing_fields


def test_issue_context_and_question_tracking():
    import json

    from app.features.project_requirements.schemas import build_context_snapshot
    from app.skill_schemas.project_requirements import (
        ClarificationQuestion,
        MissingRequirement,
        RequirementAmbiguity,
        RequirementConflict,
    )

    initial = UC5State(session_id="chat", user_id="employer")
    workflow = UC5Workflow(initial)
    workflow.record_issues(
        "budget",
        MissingRequirement(field_id="budget", reason="Unknown"),
        RequirementAmbiguity(
            field_id="budget", description="Currency unclear", interpretations=["USD", "VND"]
        ),
        RequirementConflict(
            field_id="budget", description="Two budgets", statements=["100", "200"]
        ),
    )
    workflow.propose_ai("platform", "Web")
    workflow.skip("timeline")
    question = ClarificationQuestion(
        field_id="budget", question="Budget?", priority=1, can_skip=False
    )
    workflow.record_question(question)
    with pytest.raises(ValueError):
        workflow.skip("budget")
    context = build_context_snapshot(workflow.state)
    assert context == build_context_snapshot(workflow.state)
    data = json.loads(context)
    assert data["missing_fields"]["budget"]["reason"] == "Unknown"
    assert data["ambiguities"]["budget"]["interpretations"] == ["USD", "VND"]
    assert data["conflicts"]["budget"]["statements"] == ["100", "200"]
    assert data["clarification"]["budget"]["status"] == "PENDING"
    assert initial.requirements == {}  # Domain operations do not alias input state.
    workflow.respond("budget", "100 USD")
    assert (
        not workflow.state.missing_fields
        and not workflow.state.ambiguities
        and not workflow.state.conflicts
    )
    assert workflow.state.clarification["budget"].status == "ANSWERED"
    workflow.record_question(question)  # New evidence can require another question.
    assert workflow.state.clarification["budget"].asked_count == 2


def test_hash_and_review_validation():
    from app.features.project_requirements.domain import content_hash
    from app.skill_schemas.project_requirements import ProjectSpecification, RequirementFact

    workflow = UC5Workflow(UC5State(session_id="chat", user_id="employer"))
    with pytest.raises(ValueError):
        workflow.prepare_review(ProjectSpecification(), 1)
    workflow.confirm_user("title", "Alpha")
    workflow.confirm_user("description", "An application")
    spec = ProjectSpecification(
        title=workflow.state.requirements["title"],
        description=workflow.state.requirements["description"],
    )
    assert content_hash(spec) == content_hash(
        ProjectSpecification.model_validate_json(spec.model_dump_json())
    )
    fake = RequirementFact(
        field_id="tech_stack", value="React", status="CONFIRMED", provenance="AI_SUGGESTED"
    )
    spec.technical_requirements = [fake]
    with pytest.raises(ValueError, match="explicit requirement operations"):
        workflow.prepare_review(spec, 1)
    spec.technical_requirements = []
    workflow.prepare_review(spec, 1)
    with pytest.raises(ValueError):
        workflow.approve(1, content_hash(spec), "intruder")
    workflow.approve(1, content_hash(spec), "employer")
    assert workflow.state.stage == UC5Stage.APPROVED
    workflow.confirm_user("title", "Beta")
    assert workflow.state.current_specification is None
    assert workflow.state.approved_by is None
    assert workflow.state.stage == UC5Stage.COLLECTING


def test_invalid_state_identity_and_approval():
    from pydantic import ValidationError

    from app.skill_schemas.project_requirements import RequirementFact

    with pytest.raises(ValidationError):
        UC5State(session_id="chat", user_id="employer", approved_by="employer")
    with pytest.raises(ValidationError):
        UC5State(session_id="chat", user_id="employer", stage="REVIEW")
    with pytest.raises(ValidationError):
        UC5State(
            session_id="chat",
            user_id="employer",
            requirements={
                "budget": RequirementFact(
                    field_id="timeline",
                    value="Soon",
                    provenance="USER_PROVIDED",
                    status="CONFIRMED",
                )
            },
        )
