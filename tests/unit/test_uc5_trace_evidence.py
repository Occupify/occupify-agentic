"""Exercise emitted JSON, isolated persistence and the internal synthetic sink."""

import io
import json
import logging
from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.agents.subagent import override_skill_models
from app.core.logging import JSONFormatter, setup_logging
from app.db.models import ChatMessage
from app.features.chat.service import ChatService
from app.features.project_requirements.agent import uc5_agent
from app.features.project_requirements.diagnostics import synthetic_evidence
from app.features.project_requirements.orchestrator import UC5Orchestrator
from tests.unit.test_uc5_agent_tools import OWNER, scripted, setup


@pytest.fixture
def json_trace():
    setup_logging()
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(JSONFormatter())
    logging.getLogger().addHandler(handler)
    try:
        yield lambda: [json.loads(line) for line in buffer.getvalue().splitlines()]
    finally:
        logging.getLogger().removeHandler(handler)


@pytest.mark.parametrize("save_failure", [False, True])
async def test_stream_json_order_case_identity_and_synthetic_envelope(
    test_db, monkeypatch, json_trace, save_failure
):
    service = await setup(test_db)
    chat = ChatService(test_db)
    if save_failure:
        monkeypatch.setattr(
            chat.chat_repo,
            "save_turn",
            AsyncMock(
                side_effect=DBAPIError("INSERT", None, ValueError("private exception detail"))
            ),
        )
    envelopes = []
    value = "synthetic-scope-marker"
    model, _ = scripted(
        [
            [("consult_requirement_skill", {"skill": "design-clarification-questions"})],
            [
                (
                    "confirm_requirement",
                    {"field_id": "description", "value": value, "evidence": value},
                )
            ],
        ]
    )

    async def skill(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"questions": []})])

    with (
        synthetic_evidence(
            case_id="case01", case_run_id="execution02", sink=envelopes.append, synthetic_data=True
        ),
        override_skill_models({"design-clarification-questions": FunctionModel(skill)}),
        uc5_agent.override(model=model),
    ):
        chunks = [
            chunk async for chunk in chat.stream_chat_turn(OWNER, value, session_id="agent-chat")
        ]
    rows = [row for row in json_trace() if row["event"].startswith("uc5.")]
    events = [row["event"] for row in rows]
    terminal = (
        "uc5.chat_message.persistence_failed" if save_failure else "uc5.chat_message.persisted"
    )
    assert (
        events.index("uc5.mutation.committed")
        < events.index("uc5.agent_output.completed")
        < events.index(terminal)
    )
    assert ("event: error" in "".join(chunks)) is save_failure
    correlation = next(row["run_id"] for row in rows if row["event"] == "uc5.turn.started")
    assert all(row["case_id"] == "case01" and row["case_run_id"] == "execution02" for row in rows)
    assert all(row["correlation_id"] == correlation for row in rows)
    nested = next(row for row in rows if row.get("agent_role", "").startswith("skill:"))
    assert nested["run_id"] != correlation and nested["parent_run_id"] == correlation
    assert value not in json.dumps(rows)
    assert "private exception detail" not in json.dumps(rows)
    assert "private exception detail" not in json.dumps(json_trace())
    argument = next(
        row
        for row in envelopes
        if row["event"] == "uc5.tool.arguments" and row["payload"]["tool"] == "confirm_requirement"
    )
    assert argument["payload"]["arguments"]["value"] == value
    assert argument["payload"]["arguments"]["evidence"] == value
    assert argument["run_id"] == correlation
    business_result = next(
        row
        for row in envelopes
        if row["event"] == "uc5.tool.result" and row["payload"]["tool"] == "confirm_requirement"
    )
    assert business_result["payload"]["result"] == {
        "ok": True,
        "revision": 2,
        "stage": "COLLECTING",
    }
    assert any(
        row["event"] == "uc5.skill.result" and row["run_id"] == nested["run_id"]
        for row in envelopes
    )
    assert all(
        row["case_id"] == "case01" and row["case_run_id"] == "execution02" for row in envelopes
    )
    state = await service.get_state("agent-chat")
    assert state.state.user_id == OWNER.user_id
    assert state.state.requirements["description"].value == value
    messages = (await test_db.execute(select(ChatMessage))).scalars().all()
    assert (len(messages) == 0) is save_failure
    if not save_failure:
        assert all(message.run_id == correlation for message in messages)


@pytest.mark.parametrize("failure_at", [None, "initialize", "recover"])
async def test_latency_includes_initialize_and_recovery(
    test_db, monkeypatch, json_trace, failure_at
):
    await setup(test_db)
    adapter = UC5Orchestrator(test_db, OWNER, "agent-chat")
    clock = [10.0]
    monkeypatch.setattr(
        "app.features.project_requirements.orchestrator.time.perf_counter", lambda: clock[0]
    )
    for name, duration in (("initialize", 2), ("recover", 3)):
        original = getattr(adapter.service, name)

        async def delayed(*args, _name=name, _duration=duration, _original=original):
            clock[0] += _duration
            if _name == failure_at:
                raise RuntimeError("private failure")
            return await _original(*args)

        monkeypatch.setattr(adapter.service, name, delayed)
    model, _ = scripted([])
    with uc5_agent.override(model=model):
        if failure_at:
            with pytest.raises(RuntimeError):
                await adapter.handle("hello")
        else:
            await adapter.handle("hello")
    rows = json_trace()
    event = "uc5.turn.failed" if failure_at else "uc5.turn.completed"
    terminal = next(row for row in rows if row["event"] == event)
    assert terminal["latency_ms"] == {None: 8000, "initialize": 2000, "recover": 5000}[failure_at]
    assert "case_id" not in terminal and "case_run_id" not in terminal
    assert "private failure" not in json.dumps(rows)


def test_synthetic_api_requires_attestation_and_scrubs_credentials():
    from app.features.project_requirements.diagnostics import record_evidence

    envelopes = []
    record_evidence("disabled", value="not captured")
    with pytest.raises(ValueError):
        with synthetic_evidence(
            case_id="a", case_run_id="b", sink=envelopes.append, synthetic_data=False
        ):
            pass
    with synthetic_evidence(
        case_id="a", case_run_id="b", sink=envelopes.append, synthetic_data=True
    ):
        record_evidence(
            "fixture",
            arguments={
                "api_key": "hidden",
                "password": "hidden",
                "value": "Bearer hidden",
                "evidence": "sk-hidden",
            },
        )
    assert "hidden" not in json.dumps(envelopes)
    record_evidence("disabled", value="not captured")
    assert len(envelopes) == 1


async def test_default_stream_partial_commit_and_model_failure_are_distinct(test_db, json_trace):
    service = await setup(test_db)

    async def fail_after_write(index, info):
        if index == 1:
            raise RuntimeError("private provider response")

    model, _ = scripted(
        [
            [
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "100 VND", "evidence": "100 VND"},
                )
            ]
        ],
        inspect=fail_after_write,
    )
    with uc5_agent.override(model=model):
        chunks = [
            chunk
            async for chunk in ChatService(test_db).stream_chat_turn(
                OWNER, "100 VND case_id=untrusted", session_id="agent-chat"
            )
        ]
    rows = [row for row in json_trace() if row["event"].startswith("uc5.")]
    events = [row["event"] for row in rows]
    assert (
        events.index("uc5.mutation.committed")
        < events.index("uc5.model_call.failed")
        < events.index("uc5.chat_message.persisted")
    )
    assert "uc5.agent_output.completed" not in events
    assert "uc5.finish_consultation.succeeded" not in events
    assert "uc5.finish_consultation.failed" in events
    assert (
        next(row for row in rows if row["event"] == "uc5.turn.completed")["outcome"]
        == "partial_failure"
    )
    assert all("case_id" not in row and "case_run_id" not in row for row in rows)
    assert "private provider response" not in json.dumps(json_trace())
    assert "event: done" in "".join(chunks)
    assert (await service.get_state("agent-chat")).state.requirements["budget"].value == "100 VND"
