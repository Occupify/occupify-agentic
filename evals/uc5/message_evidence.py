"""Đối chiếu retry representations của SDK pinned; không chuẩn hóa output Agent."""

from copy import deepcopy
from importlib.metadata import version

from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest
from pydantic_ai.models import (
    _standing_system_prompt_count,
    _translate_retry_parts,
    _wrap_non_leading_system_prompts,
)

from app.features.project_requirements.diagnostics import model_message_evidence

CHECKER_VERSION = "uc5-retry-history-v1"
SDK_VERSION = "2.61.0"


def normalized(messages: list[dict]) -> list[dict]:
    # SDK assigns these IDs after request returns; do not discard any part content.
    return [
        {k: v for k, v in m.items() if k not in {"run_id", "conversation_id"}} for m in messages
    ]


def project_retry_parts(messages: list[dict], profile: dict) -> list[dict]:
    """Use SDK rendering only at RetryFeedbackPart positions; retain all siblings exactly."""
    if (
        version("pydantic-ai-slim") != SDK_VERSION
        or set(profile) != {"supports_inline_system_prompts", "renders_retry_feedback"}
        or any(type(value) is not bool for value in profile.values())
    ):
        raise ValueError("Unsupported retry projection contract")
    positions = []
    for i, message in enumerate(messages):
        if message.get("kind") != "request":
            continue
        for j, part in enumerate(message["parts"]):
            if part.get("part_kind") != "retry-feedback":
                continue
            retry = part.get("retry", {})
            if (
                set(part) != {"part_kind", "content", "retry", "timestamp"}
                or set(retry) != {"cause", "attempt", "max_retries"}
                or retry["cause"] not in {"no_output", "validation_error", "model_retry"}
                or type(retry["attempt"]) is not int
                or type(retry["max_retries"]) is not int
                or not 1 <= retry["attempt"] <= retry["max_retries"]
            ):
                raise ValueError("Incomplete canonical retry metadata")
            positions.append((i, j))
    if not positions:
        return deepcopy(messages)
    typed = ModelMessagesTypeAdapter.validate_python(messages)
    first = next((m for m in typed if isinstance(m, ModelRequest)), None)
    standing = _standing_system_prompt_count(first) if first else 0
    prepared = _translate_retry_parts(typed, keep_feedback=profile["renders_retry_feedback"])
    if not profile["supports_inline_system_prompts"]:
        prepared = _wrap_non_leading_system_prompts(prepared, standing_prompt_count=standing)
    rendered = model_message_evidence(prepared)
    result = deepcopy(messages)
    for i, j in positions:
        result[i]["parts"][j] = rendered[i]["parts"][j]
    return result


def request_history_matches(history: list[dict], call: dict, *, require_canonical: bool) -> bool:
    """v3 proves canonical metadata too; v2 can only reconstruct its rendered retry text."""
    try:
        request = call["request_messages"]
        capture = call.get("request_capture")
        if require_canonical or capture is not None:
            if not isinstance(capture, dict) or capture.get("sdk_version") != SDK_VERSION:
                return False
            canonical = capture["canonical_messages"]
            if normalized(history) != normalized(canonical):
                return False
            expected = project_retry_parts(canonical, capture["profile"])
        elif normalized(history) == normalized(request):
            return True
        else:
            # Legacy v2 compatibility is bounded to audited Zai / SDK default test
            # models. No provider construction or network lookup is performed.
            if call.get("model_class") not in {"ZaiModel", "FunctionModel", "TestModel"}:
                return False
            expected = project_retry_parts(
                history, {"supports_inline_system_prompts": False, "renders_retry_feedback": False}
            )
        return normalized(expected) == normalized(request)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False
