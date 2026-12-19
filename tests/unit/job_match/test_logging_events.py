import json
import logging
from pathlib import Path

import pytest

from app.core.logging import JSONFormatter, bind_context
from app.features.job_match.pipeline import run_pipeline
from app.features.job_match.ports import PipelineOptions, RunState
from app.messaging.mock_core import MockCoreRpc


class LogCaptureHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list[dict] = []
        self.formatter = JSONFormatter()

    def emit(self, record):
        try:
            formatted = self.formatter.format(record)
            self.records.append(json.loads(formatted))
        except Exception:
            pass


@pytest.fixture
def log_capture():
    handler = LogCaptureHandler()
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    yield handler
    root_logger.removeHandler(handler)


@pytest.fixture(autouse=True)
def default_skill_models():
    from app.agents.subagent import override_skill_models
    from tests.unit.job_match.fakes import default_test_overrides

    with override_skill_models(default_test_overrides()):
        yield


@pytest.mark.asyncio
async def test_agent_role_and_parent_run_id(mock_user, log_capture):
    pdf_bytes = Path("evals/uc4/personas/cv-a.pdf").read_bytes()
    state = RunState(run_id="run-test-logging-1")

    await run_pipeline(
        state=state,
        pdf_bytes=pdf_bytes,
        user=mock_user,
        core_rpc=MockCoreRpc(),
        options=PipelineOptions(),
    )

    llm_events = [
        r for r in log_capture.records if r.get("event") in ("llm.request", "llm.response")
    ]
    for event in llm_events:
        assert event.get("parent_run_id") == "run-test-logging-1"
        assert event.get("agent_role") in {"profile", "skill_match", "search", "assessment"}


@pytest.mark.asyncio
async def test_stage_events_carry_run_id_after_agent_calls(mock_user, log_capture):
    pdf_bytes = Path("evals/uc4/personas/cv-a.pdf").read_bytes()
    state = RunState(run_id="run-test-logging-2")

    await run_pipeline(
        state=state,
        pdf_bytes=pdf_bytes,
        user=mock_user,
        core_rpc=MockCoreRpc(),
        options=PipelineOptions(),
    )

    stage_events = [r for r in log_capture.records if r.get("event") == "job_match.stage"]
    assert len(stage_events) >= 3
    for ev in stage_events:
        assert ev.get("run_id") == "run-test-logging-2"


@pytest.mark.asyncio
async def test_no_text_in_logs(mock_user, log_capture):
    pdf_bytes = Path("evals/uc4/personas/cv-b.pdf").read_bytes()
    state = RunState(run_id="run-test-logging-3")

    await run_pipeline(
        state=state,
        pdf_bytes=pdf_bytes,
        user=mock_user,
        core_rpc=MockCoreRpc(),
        options=PipelineOptions(),
    )

    # Grep all logged json values
    for record in log_capture.records:
        rec_str = json.dumps(record, ensure_ascii=False)
        assert "sentinel.candidate@example.com" not in rec_str
        assert "0912 000 111" not in rec_str
        assert "Nguyễn Văn Testcase" not in rec_str
        assert "12 Ngõ Thử Nghiệm" not in rec_str
        assert "Ví điện tử với hơn 2 triệu" not in rec_str


@pytest.mark.asyncio
async def test_no_model_output_in_error_logs(log_capture):
    from app.core.errors import AppError

    # Force an error with redact_errors=True
    try:
        bind_context(redact_errors=True)
        raise AppError(
            500, "INTERNAL_ERROR", "Failed to execute", extra={"sensitive": "secret_text"}
        )
    except Exception:
        logging.getLogger().error("Stage error occurred", exc_info=True)

    for record in log_capture.records:
        rec_str = json.dumps(record)
        assert "secret_text" not in rec_str


@pytest.mark.asyncio
async def test_run_emits_start_stage_end_with_totals(mock_user, log_capture):
    pdf_bytes = Path("evals/uc4/personas/cv-a.pdf").read_bytes()
    state = RunState(run_id="run-test-logging-4")

    await run_pipeline(
        state=state,
        pdf_bytes=pdf_bytes,
        user=mock_user,
        core_rpc=MockCoreRpc(),
        options=PipelineOptions(),
    )

    events = [r.get("event") for r in log_capture.records if r.get("event")]
    assert "job_match.start" in events
    assert "job_match.stage" in events
    assert "job_match.end" in events

    end_event = next(r for r in log_capture.records if r.get("event") == "job_match.end")
    assert "status" in end_event
    assert "tokens_in" in end_event
    assert "tokens_out" in end_event
    assert "cost_usd" in end_event
    assert isinstance(end_event.get("ms"), int)


@pytest.mark.asyncio
async def test_subagents_inherit_parent_session_id_and_stage_timing(mock_user, log_capture):
    from app.core.logging import get_current_context

    bind_context(session_id="chat-session-parent-1")
    try:
        pdf_bytes = Path("evals/uc4/personas/cv-a.pdf").read_bytes()
        state = RunState(run_id="run-test-logging-5")

        await run_pipeline(
            state=state,
            pdf_bytes=pdf_bytes,
            user=mock_user,
            core_rpc=MockCoreRpc(),
            options=PipelineOptions(),
        )

        llm_events = [
            r for r in log_capture.records if r.get("event") in ("llm.request", "llm.response")
        ]
        assert llm_events
        for event in llm_events:
            assert event.get("session_id") == "chat-session-parent-1"

        stage_events = [r for r in log_capture.records if r.get("event") == "job_match.stage"]
        assert any("prev_stage" in ev and "prev_ms" in ev for ev in stage_events)
        assert get_current_context().get("stage") is None
    finally:
        bind_context(session_id=None)


@pytest.mark.asyncio
async def test_stream_agent_cancelled_emits_warning_interrupted(mock_user, log_capture):
    import asyncio

    from pydantic_ai import Agent
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from app.agents.deps import AgentDeps
    from app.agents.runner import stream_agent

    async def slow_model(_messages, _info: AgentInfo):
        await asyncio.sleep(5)
        return "done"

    agent = Agent(FunctionModel(slow_model))
    deps = AgentDeps(user=mock_user, session_id="cancel-session-1")

    bind_context(session_id="cancel-session-1", stage="s2_profile")
    try:
        async def consume():
            async for _ in stream_agent(agent, "hello", deps=deps, use_case="chat"):
                pass

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        interrupted = [
            r for r in log_capture.records if r.get("event") == "run.interrupted"
        ]
        assert interrupted
        rec = interrupted[-1]
        assert rec.get("level") == "WARNING"
        assert rec.get("reason") == "client_disconnected"
        assert rec.get("last_stage") == "s2_profile"
    finally:
        bind_context(session_id=None, stage=None)
