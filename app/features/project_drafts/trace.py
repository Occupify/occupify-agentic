"""Local/test UC5 observer. Content never enters the public log buffer/stdout.

Bounded volatile details complement owned durable receipts/changes/messages.
This module does not write DB, authorize decisions or retry any business action.
"""

import copy
import json
import math
import re
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import wraps
from threading import RLock

from pydantic import BaseModel
from pydantic_ai.capabilities import Hooks
from pydantic_ai.messages import (
    ModelRequest,
    RetryFeedbackPart,
    RetryPromptPart,
    TextPart,
    ToolCallPart,
)

from app.core.config import get_settings
from app.core.logging import log_context, log_step

MAX_RUNS, MAX_EVENTS, MAX_BYTES = 32, 256, 262144
_runs: OrderedDict[str, "ExecutionTrace"] = OrderedDict()
_lock = RLock()
_current: ContextVar["ExecutionTrace | None"] = ContextVar("uc5_manual_trace", default=None)
_private_key = re.compile(
    r"authorization|cookie|password|secret|credential|api.?key|api.?token|^token$|access.?token|refresh.?token|reasoning|thinking|chain.?of.?thought",
    re.I,
)


def sanitize(value):
    """Allow official content, exclude credentials/CoT; never serialize provider objects."""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, dict):
        if any(_private_key.search(str(k)) for k in value.get("loc", ())):
            return {"type": value.get("type"), "input": "[REDACTED]", "loc": ["[REDACTED_FIELD]"]}
        return {str(k): sanitize(v) for k, v in value.items() if not _private_key.search(str(k))}
    if isinstance(value, (list, tuple)):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        value = re.sub(
            r"(?is)<(?:think|thinking|reasoning)\b[^>]*>.*?(?:</(?:think|thinking|reasoning)>|$)",
            "[REDACTED_REASONING]",
            value,
        )
        value = re.sub(r"(?i)\bBearer\s+[^\s\"',;]+|\bsk-[A-Za-z0-9_-]+", "[REDACTED]", value)
        return re.sub(
            r"""(?i)(["']?(?:authorization|cookie|password|api[_-]?key|api[_-]?token|token|access[_-]?token|refresh[_-]?token|secret|thinking|reasoning|chain_of_thought)["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'[^']*'|[^\n,;}]+)""",
            r'\1"[REDACTED]"',
            value,
        )
    if isinstance(value, float) and not math.isfinite(value):
        return "[NON_FINITE]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[UNSUPPORTED]"


def official_text(text):
    try:
        return sanitize(json.loads(text))
    except (ValueError, TypeError):
        return sanitize(text)


@dataclass
class ExecutionTrace:
    owner_id: str
    session_id: str
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    draft_id: str | None = None
    status: str = "running"
    capture_status: str = "complete"
    phase: str = "routing"
    receipt_id: str | None = None
    original_run_id: str | None = None
    events: list = field(default_factory=list)
    seq: int = 0
    dropped: int = 0
    size: int = 0
    attempts: int = 0
    logical_attempts: dict = field(default_factory=dict)
    published: bool = False
    started: float = field(default_factory=time.perf_counter)

    def publish(self):
        try:
            with _lock:
                _runs[self.run_id] = self
                while len(_runs) > MAX_RUNS:
                    _runs.popitem(last=False)
            self.published = True
            for event in self.events:
                self._metadata(event)
        except Exception:
            self.capture_status = "partial"

    def _metadata(self, event):
        with log_context(
            run_id=self.run_id, correlation_id=self.run_id, session_id=self.session_id, user_id=None
        ):
            log_step(
                "uc5_v2.trace.event",
                trace_seq=event["seq"],
                trace_event=event["event"],
                trace_status=event["status"],
                capture_status=self.capture_status,
            )

    def emit(self, event, *, status="observed", duration_ms=None, **payload):
        # An observer failure must not alter business results; it is explicitly partial.
        try:
            self.phase = event
            self.seq += 1
            entry = {
                "run_id": self.run_id,
                "session_id": self.session_id,
                "draft_id": self.draft_id,
                "seq": self.seq,
                "event": event,
                "status": status,
                "ts": datetime.now(UTC).isoformat(),
                "duration_ms": duration_ms,
                "payload": sanitize(payload),
            }
            size = len(json.dumps(entry, ensure_ascii=False).encode())
            if len(self.events) >= MAX_EVENTS or self.size + size > MAX_BYTES:
                self.dropped += 1
                self.capture_status = "partial"
            else:
                self.events.append(entry)
                self.size += size
            if self.published:
                self._metadata(entry)
        except Exception:
            self.dropped += 1
            self.capture_status = "partial"

    def finish(self, status, **payload):
        self.status = status
        self.emit(
            "run." + ("completed" if status in {"completed", "replayed"} else "failed"),
            status=status,
            duration_ms=(time.perf_counter() - self.started) * 1000,
            **payload,
        )

    def snapshot(self):
        return copy.deepcopy(
            {
                "run_id": self.run_id,
                "session_id": self.session_id,
                "draft_id": self.draft_id,
                "status": self.status,
                "capture_status": self.capture_status,
                "dropped_events": self.dropped,
                "last_seq": self.seq,
                "events": self.events,
                "receipt_id": self.receipt_id,
                "original_run_id": self.original_run_id,
                "tools": {
                    "status": "not_applicable",
                    "reason": "Understanding Agent has no tools or nested skills",
                },
                "transport_attempts": None,
            }
        )


def new_trace(owner_id, session_id):
    return (
        ExecutionTrace(owner_id, session_id)
        if get_settings().APP_ENV in {"local", "test"}
        else None
    )


@contextmanager
def trace_scope(trace):
    token = _current.set(trace)
    try:
        yield
    finally:
        _current.reset(token)


def trace_event(event, **payload):
    trace = _current.get()
    if trace:
        trace.emit(event, **payload)


def current_trace():
    return _current.get()


def observer(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        trace = _current.get()
        if trace is None:
            return None
        try:
            return fn(*args, **kwargs)
        except Exception:
            trace.capture_status = "partial"
            trace.dropped += 1
            return None

    return guarded


@observer
def compact_persisted(*, delivered=False, final_text=None):
    """After verified persistence, retain refs instead of duplicate changes/final text."""
    trace = _current.get()
    if trace.original_run_id:
        return  # A race/replay must not label its different planned data as original committed data.
    for event in trace.events:
        if event["event"] == "state.planned":
            event["payload"].pop("changes", None)
            event["payload"]["changes_ref"] = "persisted.changes"
        if (
            delivered
            and event["event"] in {"final.prepared", "review.response.prepared"}
            and (final_text is None or event["payload"].get("text") == final_text)
        ):
            event["payload"].pop("text", None)
            event["payload"]["text_ref"] = "persisted.message"
    trace.size = sum(len(json.dumps(e, ensure_ascii=False).encode()) for e in trace.events)


def owned_runs(owner_id, session_id, run_id=None):
    # Callers MUST do the DB owner/version guard before this content read.
    with _lock:
        return [
            r.snapshot()
            for r in _runs.values()
            if r.owner_id == owner_id
            and r.session_id == session_id
            and (run_id is None or r.run_id == run_id)
        ]


def retention():
    return {
        "durable": False,
        "max_runs_per_process": MAX_RUNS,
        "max_events_per_run": MAX_EVENTS,
        "max_bytes_per_run": MAX_BYTES,
        "restart_or_other_worker": "details_not_captured_here",
    }


def model_hooks(trace, logical_run="understanding"):
    if trace is None:
        return []

    @observer
    def feedback_for(request_context):
        feedback = []
        if request_context.messages and isinstance(request_context.messages[-1], ModelRequest):
            feedback = [
                official_text(p.content) if isinstance(p.content, str) else sanitize(p.content)
                for p in request_context.messages[-1].parts
                if isinstance(p, (RetryPromptPart, RetryFeedbackPart))
            ]
        return feedback

    @observer
    def completed(result, attempt, logical_attempt, feedback, duration):
        known = result.usage.has_values()
        trace.emit(
            "model.request.completed",
            status="response_received",
            attempt=attempt,
            logical_run=logical_run,
            logical_attempt=logical_attempt,
            duration_ms=duration,
            model=result.model_name,
            usage={
                "input_tokens": result.usage.input_tokens or None,
                "output_tokens": result.usage.output_tokens or None,
                "cache_read_tokens": result.usage.cache_read_tokens or None,
            }
            if known
            else None,
            usage_known=known,
            zero_counter_policy="SDK default zero is unknown, not evidence of measured zero",
            duration_scope="sdk_model_request_including_internal_transport_retries",
            retry_feedback=feedback,
            official_output=[
                official_text(p.content) for p in result.parts if isinstance(p, TextPart)
            ],
            output_tool_parts=[
                {
                    "name": p.tool_name,
                    "arguments": official_text(p.args)
                    if isinstance(p.args, str)
                    else sanitize(p.args),
                }
                for p in result.parts
                if isinstance(p, ToolCallPart)
            ],
        )

    async def request(ctx, request_context, handler):
        trace.attempts += 1
        attempt = trace.attempts
        trace.logical_attempts[logical_run] = trace.logical_attempts.get(logical_run, 0) + 1
        logical_attempt = trace.logical_attempts[logical_run]
        feedback = feedback_for(request_context)
        start = time.perf_counter()
        trace.emit(
            "model.request.started",
            attempt=attempt,
            logical_run=logical_run,
            logical_attempt=logical_attempt,
            model=request_context.model.model_name,
            retry_feedback=feedback,
            transport_attempts=None,
        )
        try:
            result = await handler(request_context)  # EXACTLY once. No request mutation/retry.
        except BaseException as exc:
            trace.emit(
                "model.request.failed",
                status="failed",
                attempt=attempt,
                logical_run=logical_run,
                logical_attempt=logical_attempt,
                duration_ms=(time.perf_counter() - start) * 1000,
                error_type=type(exc).__name__,
                usage=None,
                retry_feedback=feedback,
            )
            raise
        completed(result, attempt, logical_attempt, feedback, (time.perf_counter() - start) * 1000)
        return result

    return [Hooks(model_request=request)]


@observer
def observe_validation(before, state, output, changes, presentation):
    """Project already computed results; do not call validators/planner again."""
    candidates = []
    for index, fact in enumerate(output.facts):
        matching = [c for c in changes if c.get("field_id") == fact.field_id]
        codes = [c["issue"]["code"] for c in matching if "issue" in c]
        after = next((c["after"] for c in matching if "after" in c), None)
        if (
            output.mode not in {"collect", "select"}
            or (output.optional_deferred and output.mode == "select")
            or fact.kind in {"reference", "inferred", "suggestion"}
        ):
            outcome = "ignored"
        elif codes:
            outcome = "rejected"
        elif after:
            outcome = "pending" if after.get("pending_date") else "accepted"
        elif (
            output.selection
            and fact.field_id == output.selection.field_id
            or output.mode == "select"
            and output.selection is None
        ):
            outcome = "ignored"
        else:
            outcome = "no_op"
        candidates.append(
            {
                "candidate_id": f"candidate-{index + 1}",
                "field_id": fact.field_id,
                "value": fact.value,
                "status": fact.status,
                "kind": fact.kind,
                "outcome": outcome,
                "codes": codes,
            }
        )
    trace_event(
        "validation.completed",
        candidates=candidates,
        warning=presentation.get("warning"),
        revision_before=before.revision,
        revision_after=state.revision,
    )
    trace_event(
        "state.planned",
        changes=changes,
        revision_before=before.revision,
        revision_after=state.revision,
        stage_before=before.stage,
        stage_after=state.stage,
        stage_changed=before.stage != state.stage,
    )
    trace_event(
        "human_decision.planned",
        status="validated_not_committed",
        operations=[
            c for c in changes if c.get("operation") in {"accept_choice", "reject_choices"}
        ],
        accepted_slots={
            c["field_id"]: c["after"]
            for c in changes
            if "after" in c
            and (c["after"].get("acceptance") or c["after"].get("status") == "SKIPPED")
        },
        warning=presentation.get("warning"),
    )
