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


@pytest.mark.asyncio
async def test_pipeline_emits_phase2_observability_events(mock_user, log_capture):
    pdf_bytes = Path("evals/uc4/personas/cv-a.pdf").read_bytes()
    state = RunState(run_id="run-test-phase2")

    await run_pipeline(
        state=state,
        pdf_bytes=pdf_bytes,
        user=mock_user,
        core_rpc=MockCoreRpc(),
        options=PipelineOptions(),
    )

    by_event: dict[str, list[dict]] = {}
    for rec in log_capture.records:
        ev = rec.get("event")
        if ev:
            by_event.setdefault(ev, []).append(rec)

    assert "job_match.profile_extracted" in by_event
    prof = by_event["job_match.profile_extracted"][-1]
    assert prof["run_id"] == "run-test-phase2"
    assert isinstance(prof["skills"], list) and prof["skills_n"] >= 2

    assert "job_match.queries_built" in by_event
    qb = by_event["job_match.queries_built"][-1]
    assert qb["q0"]
    assert isinstance(qb["queries"], list)
    assert "lexical" in qb

    assert "job_match.retrieved" in by_event
    ret = by_event["job_match.retrieved"][-1]
    assert ret["retrieval_mode"] == "core_rpc_fallback"
    assert isinstance(ret["rpc_keywords"], list)
    assert isinstance(ret["candidates"], list)

    if "job_match.scored" in by_event:
        sc = by_event["job_match.scored"][-1]
        assert isinstance(sc["ranked_jobs"], list)
        assert "evaluated_jobs_n" in sc
        assert "fitting_projects_n" in sc

    if "job_match.freshness_checked" in by_event:
        fc = by_event["job_match.freshness_checked"][-1]
        assert "open_n" in fc and "checked_n" in fc
        assert isinstance(fc["open_projects"], list)


@pytest.mark.asyncio
async def test_runner_logs_real_tools_skips_final_result_and_suppresses_uc5(
    mock_user, log_capture
):
    from pydantic import BaseModel
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from app.agents.deps import AgentDeps
    from app.agents.runner import run_agent, stream_agent

    # 1. stream_agent with a real function tool call + return
    call_count = 0

    async def tool_model(messages, _info: AgentInfo):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="lookup_jobs",
                        args={"keyword": "AWS", "token": "SECRET_TOK"},
                        tool_call_id="tc-1",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart("Found AWS jobs.")])

    chat_agent = Agent(FunctionModel(tool_model))

    @chat_agent.tool_plain
    def lookup_jobs(keyword: str, token: str = "") -> dict:
        return {"outcome": "OK", "itemCount": 1, "keyword": keyword, "employer": "Hidden Corp"}

    deps = AgentDeps(user=mock_user, session_id="tool-log-sess-1")
    async for _ in stream_agent(chat_agent, "find aws", deps=deps, use_case="chat"):
        pass

    tc_events = [r for r in log_capture.records if r.get("event") == "agent.tool_call"]
    tr_events = [r for r in log_capture.records if r.get("event") == "agent.tool_result"]
    assert len(tc_events) == 1
    assert tc_events[0]["tool_name"] == "lookup_jobs"
    assert tc_events[0]["tool_args"]["keyword"] == "AWS"
    assert tc_events[0]["tool_args"]["token"] == "[redacted]"
    assert len(tr_events) == 1
    assert tr_events[0]["ok"] is True
    assert tr_events[0]["tool_output"]["outcome"] == "OK"
    assert "Hidden Corp" not in json.dumps(tr_events[0])

    # 2. run_agent with output_type must NOT log synthetic final_result tool
    log_capture.records.clear()

    class StructuredOut(BaseModel):
        answer: str

    def out_model(_messages, info: AgentInfo):
        out_name = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(out_name, {"answer": "ok"}, tool_call_id="out-1")])

    struct_agent = Agent(FunctionModel(out_model), output_type=StructuredOut)
    await run_agent(struct_agent, "hi", deps=deps, use_case="job_match")
    assert not any(
        r.get("event") in ("agent.tool_call", "agent.tool_result") for r in log_capture.records
    )

    # 3. uc5 / uc5_v2 must suppress agent.tool_call / agent.tool_result
    log_capture.records.clear()
    call_count = 0
    async for _ in stream_agent(chat_agent, "draft", deps=deps, use_case="uc5_v2"):
        pass
    assert not any(
        r.get("event") in ("agent.tool_call", "agent.tool_result") for r in log_capture.records
    )


@pytest.mark.asyncio
async def test_per_call_token_logging_with_shared_budget_usage(mock_user, log_capture):
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel
    from pydantic_ai.usage import RequestUsage, RunUsage

    from app.agents.deps import AgentDeps
    from app.agents.runner import run_agent

    def model_fn(_messages, _info: AgentInfo):
        return ModelResponse(
            parts=[TextPart("ok")],
            usage=RequestUsage(input_tokens=120, output_tokens=30),
        )

    agent = Agent(FunctionModel(model_fn))
    deps = AgentDeps(user=mock_user, session_id="shared-usage-sess", agent_role="skill_match")
    shared_usage = RunUsage()

    await run_agent(agent, "call 1", deps=deps, use_case="job_match", usage=shared_usage)
    await run_agent(agent, "call 2", deps=deps, use_case="job_match", usage=shared_usage)
    await run_agent(agent, "call 3", deps=deps, use_case="job_match", usage=shared_usage)

    # Shared RunUsage still accumulates for RunBudget
    assert shared_usage.input_tokens == 360
    assert shared_usage.output_tokens == 90

    # Each llm.response and run.end logs ONLY that call's tokens (not cumulative 360/90)
    resp_events = [r for r in log_capture.records if r.get("event") == "llm.response"]
    end_events = [r for r in log_capture.records if r.get("event") == "run.end"]
    assert len(resp_events) == 3
    assert len(end_events) == 3
    for ev in resp_events + end_events:
        assert ev["tokens_in"] == 120
        assert ev["tokens_out"] == 30


@pytest.mark.asyncio
async def test_pipeline_emits_phase3_decision_io_events_without_pii(mock_user, log_capture, monkeypatch):
    class FakeReranker:
        def score_batch(self, pairs):
            return [0.85 if i == 0 else 0.25 for i in range(len(pairs))]

    monkeypatch.setattr("app.features.job_match.pipeline.get_reranker", lambda: FakeReranker())

    pdf_bytes = Path("evals/uc4/personas/cv-b.pdf").read_bytes()
    state = RunState(run_id="run-test-phase3")

    await run_pipeline(
        state=state,
        pdf_bytes=pdf_bytes,
        user=mock_user,
        core_rpc=MockCoreRpc(),
        options=PipelineOptions(rerank=True),
    )

    by_event: dict[str, list[dict]] = {}
    for rec in log_capture.records:
        ev = rec.get("event")
        if ev:
            by_event.setdefault(ev, []).append(rec)

    assert "job_match.cv_gated" in by_event
    gated = by_event["job_match.cv_gated"][-1]
    assert gated["actor"] == "PRIVACY_GATE"
    assert isinstance(gated["removed_pii"], dict)
    assert gated["cv_chars"] > 0

    assert "job_match.precheck_passed" in by_event
    precheck = by_event["job_match.precheck_passed"][-1]
    assert precheck["actor"] == "CODE_GATE"
    assert isinstance(precheck["matched_sections"], list) and precheck["matched_sections"]

    assert "job_match.rerank_started" in by_event
    assert "job_match.rerank_completed" in by_event
    rr_done = by_event["job_match.rerank_completed"][-1]
    assert rr_done["actor"] == "LOCAL_ML"
    assert rr_done["pairs_n"] >= 1
    assert isinstance(rr_done["ms"], int)
    assert isinstance(rr_done["top_rerank"], list)

    assert "job_match.skill_match_summary" in by_event
    sm_sum = by_event["job_match.skill_match_summary"][-1]
    assert sm_sum["actor"] == "LLM"
    assert sm_sum["projects_n"] >= 1
    assert isinstance(sm_sum["project_results"], list)

    if "job_match.scored" in by_event:
        sc = by_event["job_match.scored"][-1]
        assert sc["actor"] == "CODE_GATE"
        assert "formula" in sc
        assert any("formula_detail" in j for j in sc["ranked_jobs"])

    assert "job_match.stage_skipped" in by_event
    skip = by_event["job_match.stage_skipped"][-1]
    assert skip["skipped_stage"] == "s7_search_agent"
    assert skip["why"]

    # Ensure no PII and no prompt_preview in APP_ENV=test
    for rec in log_capture.records:
        rec_str = json.dumps(rec, ensure_ascii=False)
        assert "prompt_preview" not in rec
        assert "output_preview" not in rec
        assert "sentinel.candidate@example.com" not in rec_str
        assert "0912 000 111" not in rec_str
        assert "Nguyễn Văn Testcase" not in rec_str


@pytest.mark.asyncio
async def test_dev_log_include_payloads_gated_by_local_env(mock_user, log_capture, monkeypatch):
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from app.agents.deps import AgentDeps
    from app.agents.runner import run_agent
    from app.core.config import get_settings

    agent = Agent(FunctionModel(lambda _m, _i: ModelResponse(parts=[TextPart("Reply ok")])))
    deps = AgentDeps(user=mock_user, session_id="preview-gate-sess")

    # 1. local + DEV_LOG_INCLUDE_PAYLOADS=True -> prompt_preview & output_preview included & PII masked
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("DEV_LOG_INCLUDE_PAYLOADS", "true")
    get_settings.cache_clear()
    try:
        log_capture.records.clear()
        await run_agent(
            agent,
            "Contact me at hidden.user@example.com or 0912345678",
            deps=deps,
            use_case="job_match",
        )
        req = next(r for r in log_capture.records if r.get("event") == "llm.request")
        resp = next(r for r in log_capture.records if r.get("event") == "llm.response")
        assert "prompt_preview" in req
        assert "hidden.user@example.com" not in req["prompt_preview"]
        assert "0912345678" not in req["prompt_preview"]
        assert resp.get("output_preview") == "Reply ok"

        # 2. local + DEV_LOG_INCLUDE_PAYLOADS=False -> omitted
        monkeypatch.setenv("DEV_LOG_INCLUDE_PAYLOADS", "false")
        get_settings.cache_clear()
        log_capture.records.clear()
        await run_agent(agent, "hello", deps=deps, use_case="job_match")
        req2 = next(r for r in log_capture.records if r.get("event") == "llm.request")
        resp2 = next(r for r in log_capture.records if r.get("event") == "llm.response")
        assert "prompt_preview" not in req2
        assert "output_preview" not in resp2
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
