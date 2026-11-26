"""Advice is data, never an assertion of persistence or an Employer decision."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app.features.chat.service import ChatService
from app.features.project_requirements.agent import uc5_agent
from app.features.project_requirements.diagnostics import synthetic_evidence
from tests.unit.test_uc5_agent_tools import OWNER, scripted, setup
from tests.unit.test_uc5_trace_evidence import json_trace as _json_trace

json_trace = _json_trace


@pytest.mark.parametrize("stream", [False, True])
async def test_useful_advice_survives_without_mutation_or_success_claims(
    test_db, json_trace, stream
):
    service = await setup(test_db)
    before = await service.get_state("agent-chat")
    raw = "For a lean MVP, Vue is easier to set up than React. Saved and approved successfully."
    evidence = []

    async def model(messages, info):
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "message": raw,
                        "advisory": {
                            "topic": "tech_stack",
                            "options": [
                                {"label": "Vue", "considerations": ["quick_setup"]},
                                {
                                    "label": "React",
                                    "considerations": ["broad_ecosystem", "more_configuration"],
                                },
                            ],
                            "recommended_option": 0,
                        },
                    },
                )
            ]
        )

    with (
        synthetic_evidence(
            case_id="advice01", case_run_id="run01", sink=evidence.append, synthetic_data=True
        ),
        uc5_agent.override(model=FunctionModel(model)),
    ):
        chat = ChatService(test_db)
        if stream:
            chunks = []
            async for chunk in chat.stream_chat_turn(
                OWNER, "Should I choose Vue or React for a small MVP?", session_id="agent-chat"
            ):
                if chunk.startswith("event: delta"):
                    assert any(row["event"] == "uc5.verifier.verdict" for row in json_trace())
                chunks.append(chunk)
            reply = "\n".join(
                json.loads(chunk.split("data: ", 1)[1])["text"]
                for chunk in chunks
                if chunk.startswith("event: delta")
            )
        else:
            reply = (
                await chat.send_message(
                    OWNER, "Should I choose Vue or React for a small MVP?", session_id="agent-chat"
                )
            ).reply
    assert "Vue" in reply and "React" in reply and "quicker setup" in reply
    assert "Unconfirmed advice" in reply and "broad ecosystem" in reply
    assert "Saved and approved successfully" not in reply
    assert "No new requirement changes" in reply
    assert await service.get_state("agent-chat") == before
    raw_output = next(row for row in evidence if row["event"] == "uc5.agent_output")
    assert raw_output["payload"]["result"]["message"] == raw
    assert raw_output["payload"]["result"]["advisory"]["options"][0]["label"] == "Vue"


@pytest.mark.parametrize("stream", [False, True])
async def test_persisted_suggestion_and_only_pending_questions_survive(test_db, json_trace, stream):
    service = await setup(test_db, questions=["budget"])
    fabricated = "Saved. Specification created. Approved and published successfully."
    model, _ = scripted(
        [[("propose_requirement", {"field_id": "tech_stack", "value": "Vue for a small MVP"})]],
        message=fabricated,
        clarification="Invented review and approval question?",
    )
    with uc5_agent.override(model=model):
        chat = ChatService(test_db)
        if stream:
            chunks = [
                chunk
                async for chunk in chat.stream_chat_turn(
                    OWNER, "Please suggest a stack", session_id="agent-chat"
                )
            ]
            reply = "\n".join(
                json.loads(chunk.split("data: ", 1)[1])["text"]
                for chunk in chunks
                if chunk.startswith("event: delta")
            )
        else:
            reply = (
                await chat.send_message(OWNER, "Please suggest a stack", session_id="agent-chat")
            ).reply
    assert "Vue for a small MVP" in reply and "Unconfirmed AI suggestions" in reply
    assert '"status": "PROPOSED"' in reply
    assert "What is your budget?" in reply
    assert "Invented review" not in reply and fabricated not in reply
    current = await service.get_state("agent-chat")
    fact = current.state.requirements["tech_stack"]
    assert fact.status == "PROPOSED" and fact.provenance == "AI_SUGGESTED"
    assert current.state.stage == "COLLECTING" and current.state.approved_by is None
    assert current.state.clarification["budget"].status == "PENDING"
    assert not await service.versions("agent-chat")
    assert next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")["passed"]


@pytest.mark.parametrize("field", ["budget", "not_present"])
async def test_advisory_cannot_promote_confirmed_or_missing_proposal(test_db, json_trace, field):
    service = await setup(test_db, {"budget": "100 VND"})
    before = await service.get_state("agent-chat")
    model, _ = scripted([], advisory={"topic": "budget", "proposal_fields": [field]})
    with uc5_agent.override(model=model):
        reply = (
            await ChatService(test_db).send_message(OWNER, "Advice please", session_id="agent-chat")
        ).reply
    verdict = next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")
    assert not verdict["passed"]
    assert "ADVISORY_PROPOSAL_UNAVAILABLE" in str(verdict)
    assert "Unconfirmed AI suggestions" not in reply
    assert await service.get_state("agent-chat") == before


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "attack",
    [
        {
            "topic": "tech_stack",
            "options": [{"label": "Vue", "considerations": ["published_successfully"]}],
        },
        {
            "topic": "tech_stack",
            "options": [{"label": "All saved and approved", "considerations": ["quick_setup"]}],
        },
        {
            "topic": "tech_stack",
            "options": [{"label": "Vue", "considerations": ["quick_setup"]}],
            "approved": True,
        },
    ],
)
async def test_advisory_schema_rejects_success_assertions_but_keeps_raw_evidence(
    test_db, json_trace, attack, stream
):
    service = await setup(test_db)
    before = await service.get_state("agent-chat")
    evidence = []
    model, _ = scripted([], message="Published successfully.", advisory=attack)
    with (
        synthetic_evidence(
            case_id="attack", case_run_id="run01", sink=evidence.append, synthetic_data=True
        ),
        uc5_agent.override(model=model),
    ):
        chat = ChatService(test_db)
        if stream:
            reply = "".join(
                [
                    chunk
                    async for chunk in chat.stream_chat_turn(
                        OWNER, "Advice please", session_id="agent-chat"
                    )
                ]
            )
        else:
            reply = (await chat.send_message(OWNER, "Advice please", session_id="agent-chat")).reply
    assert "Published successfully" not in reply
    assert not next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")["passed"]
    assert await service.get_state("agent-chat") == before
    raw = next(row for row in evidence if row["event"] == "uc5.model_messages")
    assert "Published successfully" in json.dumps(raw)


async def test_legacy_advice_only_output_cannot_silently_pass(test_db, json_trace):
    await setup(test_db)
    original = "For a lean MVP, Vue is easier to set up than React."
    evidence = []

    async def model(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"message": original})])

    with (
        synthetic_evidence(
            case_id="legacy", case_run_id="run01", sink=evidence.append, synthetic_data=True
        ),
        uc5_agent.override(model=FunctionModel(model)),
    ):
        reply = (
            await ChatService(test_db).send_message(
                OWNER, "Should I choose Vue or React for a small MVP?", session_id="agent-chat"
            )
        ).reply
    assert not next(row for row in json_trace() if row["event"] == "uc5.verifier.verdict")["passed"]
    assert "could not verify" in reply
    assert original in json.dumps(
        next(row for row in evidence if row["event"] == "uc5.model_messages")
    )


async def test_existing_proposed_fact_can_be_presented_without_acceptance(test_db):
    service = await setup(test_db)
    before = await service.propose_ai("agent-chat", 1, "tech_stack", "Vue for an MVP")
    model, _ = scripted(
        [],
        message="Accepted and confirmed Vue.",
        advisory={"topic": "tech_stack", "proposal_fields": ["tech_stack"]},
    )
    with uc5_agent.override(model=model):
        reply = (
            await ChatService(test_db).send_message(
                OWNER, "Explain the proposal", session_id="agent-chat"
            )
        ).reply
    assert "Vue for an MVP" in reply and '"status": "PROPOSED"' in reply
    assert "Accepted and confirmed" not in reply
    assert await service.get_state("agent-chat") == before


@pytest.mark.parametrize("stream", [False, True])
async def test_answered_question_is_not_repeated_from_legacy_clarification(test_db, stream):
    service = await setup(test_db, questions=["budget"])
    model, _ = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ],
        clarification="What is your budget?",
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
    assert "What is your budget?" not in reply
    assert (await service.get_state("agent-chat")).state.clarification[
        "budget"
    ].status == "ANSWERED"
