import json
import logging

from app.core.logging import JSONFormatter, bind_context, get_current_context, log_context


def test_json_formatter():
    formatter = JSONFormatter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="test message",
        args=(),
        exc_info=None,
    )
    bind_context(
        trace_id="trace-123",
        correlation_id="corr-789",
        run_id="run-456",
        use_case="chat",
    )
    output = formatter.format(record)
    data = json.loads(output)

    assert data["trace_id"] == "trace-123"
    assert data["correlation_id"] == "corr-789"
    assert data["run_id"] == "run-456"
    assert data["use_case"] == "chat"
    assert data["level"] == "INFO"


def test_log_context_scopes_correlation_fields_and_restores_caller():
    bind_context(trace_id="outer-trace", user_id="outer-user", session_id="outer-session")
    with log_context(
        trace_id="uc5-trace",
        correlation_id="uc5-correlation",
        run_id="uc5-run",
        user_id=None,
        session_id=None,
    ):
        context = get_current_context()
        assert context["trace_id"] == "uc5-trace"
        assert context["correlation_id"] == "uc5-correlation"
        assert context["run_id"] == "uc5-run"
        assert "user_id" not in context
        assert "session_id" not in context

    context = get_current_context()
    assert context["trace_id"] == "outer-trace"
    assert context["user_id"] == "outer-user"
    assert context["session_id"] == "outer-session"


def test_log_step_extra_fields():
    formatter = JSONFormatter()
    bind_context(trace_id="tr-1", user_id="u-1")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="test.py",
        lineno=20,
        msg="",
        args=(),
        exc_info=None,
    )
    record.event = "llm.response"
    record.extra_fields = {"tokens_in": 100, "tokens_out": 50, "ms": 250}
    output = formatter.format(record)
    data = json.loads(output)

    assert data["event"] == "llm.response"
    assert data["tokens_in"] == 100
    assert data["tokens_out"] == 50
    assert data["ms"] == 250
    assert data["trace_id"] == "tr-1"
    assert data["user_id"] == "u-1"
