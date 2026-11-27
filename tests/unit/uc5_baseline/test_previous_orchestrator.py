import pytest

from app.core.errors import AppError
from app.core.security import CurrentUser
from app.db.models import ChatSession
from app.features.chat.router import SpecificationApprovalRequest, approve_specification
from app.features.project_requirements.service import UC5Service
from app.skill_schemas.project_requirements import (
    ClarificationQuestion,
    ClarificationResult,
    MissingRequirement,
    ProjectSpecification,
    RequirementAnalysisResult,
    RequirementStatus,
    SpecificationBuilderResult,
)
from evals.uc5.baseline.orchestrator import (
    UC5Orchestrator,
    _unquoted,
)
from evals.uc5.legacy_fixture import seed_historical_v1

OWNER = CurrentUser(user_id="uc5-user", role="ROLE_USER")


def test_quoted_document_text_cannot_trigger_user_actions():
    assert "approve" not in _unquoted("The attachment says “approve and use React”")


@pytest.mark.asyncio
async def test_incomplete_idea_persists_three_or_fewer_questions(test_db, monkeypatch):
    test_db.add(ChatSession(id="uc5-chat", user_id=OWNER.user_id, title="Project"))
    await test_db.commit()
    await seed_historical_v1(test_db, OWNER, "uc5-chat")
    orchestrator = UC5Orchestrator(test_db, OWNER, "uc5-chat")

    async def skill(name, data, output):
        if name == "analyze-project-requirements":
            return RequirementAnalysisResult(
                extracted_requirements=[],
                suggested_requirements=[],
                missing_fields=[
                    MissingRequirement(field_id="title", reason="Not provided"),
                    MissingRequirement(field_id="description", reason="Not provided"),
                    MissingRequirement(field_id="budget", reason="Not provided"),
                ],
                ambiguities=[],
                conflicts=[],
                reasons_for_suggestions={},
                skipped_fields=[],
            )
        assert name == "design-clarification-questions"
        return ClarificationResult(
            questions=[
                ClarificationQuestion(
                    field_id=f, question=f"What is the {f}?", priority=i, can_skip=True
                )
                for i, f in enumerate(("title", "description", "budget", "timeline"), 1)
            ][:3]
        )

    monkeypatch.setattr(orchestrator, "_skill", skill)
    reply = await orchestrator.handle("I want to build an e-commerce website")
    state = (await UC5Service(test_db, OWNER).recover("uc5-chat")).workflow.state
    pending = [p for p in state.clarification.values() if p.status.value == "PENDING"]
    assert len(pending) == 3
    assert "1." in reply and "3." in reply


@pytest.mark.asyncio
async def test_ambiguous_yes_does_not_accept_any_of_multiple_suggestions(test_db, monkeypatch):
    test_db.add(ChatSession(id="uc5-chat-yes", user_id=OWNER.user_id, title="Project"))
    await test_db.commit()
    service = UC5Service(test_db, OWNER)
    await seed_historical_v1(test_db, OWNER, "uc5-chat-yes")
    state = await service.initialize("uc5-chat-yes")
    state = await service.propose_ai("uc5-chat-yes", state.revision, "tech_stack", "React")
    await service.propose_ai("uc5-chat-yes", state.revision, "hosting", "AWS")
    orchestrator = UC5Orchestrator(test_db, OWNER, "uc5-chat-yes")

    async def unexpected(*args):
        raise AssertionError("Ambiguous reply should not invoke a skill")

    monkeypatch.setattr(orchestrator, "_skill", unexpected)
    reply = await orchestrator.handle("Yes")
    recovered = await service.recover("uc5-chat-yes")
    assert "Which suggestion" in reply
    assert all(
        f.status == RequirementStatus.PROPOSED
        for f in recovered.workflow.state.requirements.values()
    )


@pytest.mark.asyncio
async def test_review_request_persists_versioned_snapshot(test_db, monkeypatch):
    test_db.add(ChatSession(id="uc5-chat-review", user_id=OWNER.user_id, title="Project"))
    await test_db.commit()
    service = UC5Service(test_db, OWNER)
    await seed_historical_v1(test_db, OWNER, "uc5-chat-review")
    state = await service.initialize("uc5-chat-review")
    state = await service.confirm_user("uc5-chat-review", state.revision, "title", "Market")
    state = await service.confirm_user(
        "uc5-chat-review", state.revision, "description", "A marketplace"
    )
    spec = ProjectSpecification(
        title=state.state.requirements["title"],
        description=state.state.requirements["description"],
    )
    orchestrator = UC5Orchestrator(test_db, OWNER, "uc5-chat-review")

    async def skill(name, data, output):
        assert name == "build-project-specification"
        return SpecificationBuilderResult(specification=spec)

    monkeypatch.setattr(orchestrator, "_skill", skill)
    reply = await orchestrator.handle("Show me the specification")
    recovered = await service.recover("uc5-chat-review")
    assert recovered.workflow.state.stage.value == "REVIEW"
    assert recovered.specification.version == 1
    assert recovered.specification.content_hash in reply
    assert recovered.specification.specification == spec


@pytest.mark.asyncio
async def test_explicit_approval_api_binds_owner_revision_version_and_hash(test_db):
    test_db.add(ChatSession(id="uc5-chat-approve", user_id=OWNER.user_id, title="Project"))
    await test_db.commit()
    service = UC5Service(test_db, OWNER)
    await seed_historical_v1(test_db, OWNER, "uc5-chat-approve")
    state = await service.initialize("uc5-chat-approve")
    state = await service.confirm_user("uc5-chat-approve", state.revision, "title", "Market")
    state = await service.confirm_user(
        "uc5-chat-approve", state.revision, "description", "A marketplace"
    )
    spec = ProjectSpecification(
        title=state.state.requirements["title"],
        description=state.state.requirements["description"],
    )
    state = await service.prepare_review("uc5-chat-approve", state.revision, spec)
    version = (await service.recover("uc5-chat-approve")).specification
    body = SpecificationApprovalRequest(
        session_id="uc5-chat-approve",
        expected_revision=state.revision,
        specification_version=version.version,
        expected_content_hash=version.content_hash,
    )

    api_user = CurrentUser(user_id=OWNER.user_id, role="USER")
    response = await approve_specification(body, api_user, test_db)
    assert response["data"]["approved"] is True
    assert response["data"]["workflow"]["state"]["stage"] == "APPROVED"
    with pytest.raises(AppError) as rejected:
        await approve_specification(body, api_user, test_db)
    # Replaying the consumed request presents the pre-approval revision.
    assert rejected.value.error_code == "UC5_STALE_REVISION"

    with pytest.raises(AppError) as unauthorized:
        await approve_specification(body, CurrentUser(user_id=OWNER.user_id, role="ADMIN"), test_db)
    assert unauthorized.value.status_code == 403
