"""Internal synthetic-only evidence API. Never enabled by HTTP or model arguments."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from app.core.logging import get_current_context


@dataclass(frozen=True)
class SyntheticEvidence:
    case_id: str
    case_run_id: str
    sink: Callable[[dict[str, Any]], None]


_active: ContextVar[SyntheticEvidence | None] = ContextVar("uc5_synthetic_evidence", default=None)


@contextmanager
def synthetic_evidence(
    *, case_id: str, case_run_id: str, sink: Callable[[dict[str, Any]], None], synthetic_data: bool
) -> Iterator[None]:
    """Caller attests all content is synthetic and owns the sink and its retention.

    IDs must be opaque fixture labels, never employer/session identifiers. This
    context must surround the internal ChatService/UC5 call, never a public route.
    """
    if synthetic_data is not True:
        raise ValueError("Synthetic data attestation is required")
    for value in (case_id, case_run_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
            raise ValueError("Use an opaque fixture identifier")
    token = _active.set(SyntheticEvidence(case_id, case_run_id, sink))
    try:
        yield
    finally:
        _active.reset(token)


def current_evidence() -> SyntheticEvidence | None:
    return _active.get()


def _sanitize(value: Any) -> Any:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, dict):
        return {
            key: _sanitize(item)
            for key, item in value.items()
            if isinstance(key, str)
            and not re.search(r"token|secret|password|authorization|api.?key|credential", key, re.I)
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"(?i)(bearer\s+\S+|sk-[A-Za-z0-9_-]+)", "[REDACTED]", value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return "[UNSUPPORTED]"


def record_evidence(event: str, **payload: Any) -> None:
    active = current_evidence()
    if active is None:
        return
    context = get_current_context()
    # A sink failure must not alter a business decision or trigger a model retry.
    # Callers must verify receipt/completeness before claiming evaluation success.
    try:
        active.sink(
            {
                "event": event,
                "case_id": active.case_id,
                "case_run_id": active.case_run_id,
                "correlation_id": context.get("correlation_id"),
                "run_id": context.get("run_id"),
                "parent_run_id": context.get("parent_run_id"),
                "tool_invocation_id": context.get("tool_invocation_id"),
                "payload": _sanitize(payload),
            }
        )
    except Exception:
        from app.core.logging import log_step

        log_step("uc5.synthetic_evidence.delivery_failed")


def record_model_messages(messages: list[Any]) -> None:
    """Preserve original responses/retry attempts in the synthetic sink only."""
    if current_evidence() is None:
        return
    try:
        record_evidence(
            "uc5.model_messages",
            messages=model_message_evidence(messages),
        )
    except Exception:
        from app.core.logging import log_step

        log_step("uc5.synthetic_evidence.delivery_failed")


def model_message_evidence(messages: list[Any]) -> list[dict[str, Any]]:
    """Shared synthetic artifact serialization, with the same credential redaction."""
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    return _sanitize(ModelMessagesTypeAdapter.dump_python(messages, mode="json"))
