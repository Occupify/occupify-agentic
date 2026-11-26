"""Turn invariants use real domain/persistence; no provider or prose classifier."""

from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.features.chat.service import ChatService
from app.features.project_requirements.agent import uc5_agent
from app.features.project_requirements.diagnostics import synthetic_evidence
from app.features.project_requirements.orchestrator import UC5Orchestrator
from app.features.project_requirements.service import UC5Service
from app.features.project_requirements.verifier import TurnClaims, verify_turn
from app.skill_schemas.project_requirements import ProjectSpecification
from tests.unit.test_uc5_agent_tools import OWNER, scripted, setup
from tests.unit.test_uc5_trace_evidence import json_trace as _json_trace

json_trace = _json_trace


@pytest.mark.parametrize("stream", [False, True])
async def test_untrusted_success_is_not_emitted_before_verdict(test_db, json_trace, stream):
    await setup(test_db)
    unsafe = "Everything saved. Specification created. Approved and published successfully."
    model, _ = scripted([], message=unsafe)
    with uc5_agent.override(model=model):
        chat = ChatService(test_db)
        if stream:
            chunks = []
            async for chunk in chat.stream_chat_turn(OWNER, "hello", session_id="agent-chat"):
                if "event: delta" in chunk or "event: done" in chunk:
                    assert any(row["event"] == "uc5.verifier.verdict" for row in json_trace())
                chunks.append(chunk)
            response = "".join(chunks)
        else:
            response = (await chat.send_message(OWNER, "hello", session_id="agent-chat")).reply
    assert unsafe not in response
    assert "No new requirement changes" in response
    assert next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")["passed"]


async def test_tool_success_without_persisted_mutation_fails_and_preserves_state(
    test_db, monkeypatch, json_trace
):
    service = await setup(test_db)
    before = await service.get_state("agent-chat")
    # A tool/service acknowledges a write, but nothing reaches persistence.
    monkeypatch.setattr(UC5Service, "confirm_user", AsyncMock(return_value=before))
    model, _ = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ],
        message="Everything saved.",
    )
    with uc5_agent.override(model=model):
        reply = await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("100 VND")
    verdict = next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"]
    assert "Everything saved" not in reply
    assert "could not verify" in reply
    assert await service.get_state("agent-chat") == before


async def test_incomplete_agent_output_cannot_pass(test_db, json_trace):
    service = await setup(test_db)

    async def fail(messages, info):
        raise RuntimeError("private output failure")

    with uc5_agent.override(model=FunctionModel(fail)):
        reply = await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("hello")
    verdict = next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"]
    assert "OUTPUT_INCOMPLETE" in str(verdict["failures"])
    assert "could not finish" in reply
    assert (await service.get_state("agent-chat")).revision == 1


async def review_evidence(db):
    service = await setup(db, {"title": "Synthetic", "description": "Website"})
    before = await service.get_state("agent-chat")
    mutations = []
    service.mutation_observer = mutations.append
    spec = ProjectSpecification(
        title=before.state.requirements["title"],
        description=before.state.requirements["description"],
    )
    await service.prepare_review("agent-chat", before.revision, spec)
    after = await service.recover("agent-chat")
    return service, dict(
        before=before,
        after=after.workflow,
        snapshot=after.specification,
        mutations=mutations,
        acknowledged=[after.workflow.revision],
        history=await service.history("agent-chat"),
        output_completed=True,
        claims=TurnClaims(
            completed=True, saved_revisions=[after.workflow.revision], show_specification=True
        ),
    )


@pytest.mark.parametrize(
    "corrupt", [None, "missing", "hash", "version", "content", "invalid_schema"]
)
async def test_snapshot_invariants_and_failures_never_modify_state(test_db, corrupt):
    service, data = await review_evidence(test_db)
    before = await service.recover("agent-chat")
    history = await service.history("agent-chat")
    snapshot = data["snapshot"]
    if corrupt == "missing":
        data["snapshot"] = None
    elif corrupt in {"hash", "version"}:
        data["snapshot"] = snapshot.model_copy(
            update={"content_hash": "0" * 64}
            if corrupt == "hash"
            else {"version": snapshot.version + 1}
        )
    elif corrupt == "content":
        data["snapshot"] = snapshot.model_copy(deep=True)
        data["snapshot"].specification.description.value = "fabricated"
    elif corrupt == "invalid_schema":
        data["snapshot"] = snapshot.model_copy(deep=True)
        data["snapshot"].specification.title = None
    verdict = verify_turn(**data)
    assert verdict.passed is (corrupt is None)
    if corrupt:
        assert any(failure.code.startswith("SPECIFICATION_") for failure in verdict.failures)
    assert await service.recover("agent-chat") == before
    assert await service.history("agent-chat") == history


@pytest.mark.parametrize("claim", ["approved", "published"])
async def test_unsupported_structured_claims_fail(test_db, claim):
    _, data = await review_evidence(test_db)
    setattr(data["claims"], claim, True)
    verdict = verify_turn(**data)
    assert not verdict.passed
    assert any(
        failure.code in {"APPROVAL_UNSUPPORTED", "PUBLISH_UNSUPPORTED"}
        for failure in verdict.failures
    )


@pytest.mark.parametrize("kind", ["clarification", "fact", "missing"])
async def test_valid_partial_work_does_not_require_specification(test_db, json_trace, kind):
    service = await setup(test_db)
    steps = []
    if kind == "fact":
        steps = [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ]
    elif kind == "clarification":
        steps = [
            [
                (
                    "record_clarification_question",
                    {
                        "question": {
                            "field_id": "budget",
                            "question": "What is your budget?",
                            "priority": 1,
                            "can_skip": True,
                        }
                    },
                )
            ]
        ]
    model, _ = scripted(
        steps,
        clarification="Untrusted claim: published successfully?" if kind == "missing" else None,
    )
    with uc5_agent.override(model=model):
        reply = await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("100 VND")
    assert next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")["passed"]
    assert "published successfully" not in reply
    if kind == "clarification":
        assert "What is your budget?" in reply
    assert not await service.versions("agent-chat")
    assert (await service.get_state("agent-chat")).state.stage == "COLLECTING"


@pytest.mark.parametrize("stream", [False, True])
async def test_partial_commit_model_failure_keeps_state_without_output_success(
    test_db, json_trace, stream
):
    service = await setup(test_db)

    async def fail(index, info):
        if index == 1:
            raise RuntimeError("private failure")

    model, _ = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ],
        inspect=fail,
    )
    with uc5_agent.override(model=model):
        chat = ChatService(test_db)
        if stream:
            reply = "".join(
                [
                    chunk
                    async for chunk in chat.stream_chat_turn(
                        OWNER, "100 VND", session_id="agent-chat"
                    )
                ]
            )
        else:
            reply = (await chat.send_message(OWNER, "100 VND", session_id="agent-chat")).reply
    verdict = next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"]
    assert verdict["evidence"]["persisted_changes"] > 0
    assert "Saved changes remain" in reply
    assert (await service.get_state("agent-chat")).state.requirements["budget"].value == "100 VND"


async def test_wrong_repository_state_after_success_is_rejected(test_db, monkeypatch, json_trace):
    service = await setup(test_db)
    original_save = service.repo.save

    async def wrong_save(self, workflow, revision):
        workflow.state.requirements["budget"].value = "WRONG"
        return await original_save(workflow, revision)

    monkeypatch.setattr(type(service.repo), "save", wrong_save)
    model, _ = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ]
    )
    with uc5_agent.override(model=model):
        reply = await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("100 VND")
    verdict = next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"]
    assert "PERSISTED_STATE_MISMATCH" in str(verdict)
    assert "could not verify" in reply
    # Verifier is observational; even a bad persisted state is not silently repaired.
    assert (await service.get_state("agent-chat")).state.requirements["budget"].value == "WRONG"


async def test_service_storing_wrong_tool_value_is_rejected(test_db, monkeypatch, json_trace):
    service = await setup(test_db)
    original = UC5Service.confirm_user

    async def wrong_value(self, session_id, revision, field, value):
        return await original(self, session_id, revision, field, "WRONG")

    monkeypatch.setattr(UC5Service, "confirm_user", wrong_value)
    model, _ = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ]
    )
    with uc5_agent.override(model=model):
        reply = await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("100 VND")
    verdict = next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"]
    assert "TOOL_STATE_MISMATCH" in str(verdict)
    assert "could not verify" in reply
    assert (await service.get_state("agent-chat")).state.requirements["budget"].value == "WRONG"


async def test_malformed_finish_output_does_not_complete_turn(test_db, json_trace):
    await setup(test_db)

    async def invalid_finish(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"message": "Forbidden?"})]
        )

    with uc5_agent.override(model=FunctionModel(invalid_finish)):
        reply = await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("hello")
    rows = json_trace()
    verdict = next(row for row in rows if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"] and not verdict["evidence"]["output_completed"]
    assert not any(row["event"] == "uc5.agent_output.completed" for row in rows)
    assert "Forbidden" not in reply


async def test_verdict_uses_m1_case_and_run_identity_without_user_content(test_db, json_trace):
    await setup(test_db)
    model, _ = scripted([], message="private synthetic output")
    envelopes = []
    with (
        synthetic_evidence(
            case_id="M2_01", case_run_id="run02", sink=envelopes.append, synthetic_data=True
        ),
        uc5_agent.override(model=model),
    ):
        await UC5Orchestrator(test_db, OWNER, "agent-chat").handle("private synthetic input")
    rows = json_trace()
    start = next(row for row in rows if row["event"] == "uc5.turn.started")
    verdict = next(row for row in rows if row["event"] == "uc5.verifier.verdict")
    assert verdict["case_id"] == "M2_01" and verdict["case_run_id"] == "run02"
    assert verdict["run_id"] == verdict["correlation_id"] == start["run_id"]
    assert "private" not in str(verdict)
    assert "user_id" not in verdict and "session_id" not in verdict
    assert (
        next(row for row in envelopes if row["event"] == "uc5.verifier.verdict")["run_id"]
        == start["run_id"]
    )
