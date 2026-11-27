"""Đối chiếu canonical/prepared retry offline; không sửa output Agent."""

import copy
import json
from pathlib import Path

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryInfo,
    SystemPromptPart,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel

from app.features.project_requirements.diagnostics import model_message_evidence
from evals.uc5.contracts import (
    artifact_digest,
    completeness,
    grade_case,
    load_cases,
    required_semantics,
)
from evals.uc5.message_evidence import request_history_matches
from tests.unit.test_uc5_eval_infrastructure import pilot_fake, run_one_case


@pytest.fixture
async def no_output_artifact(tmp_path):
    original = pilot_fake().function
    first = True

    async def respond(messages, info):
        nonlocal first
        if info.output_tools[0].name == "finish_consultation" and first:
            first = False
            return ModelResponse(parts=[TextPart("Synthetic output without required tool call.")])
        return await original(messages, info)

    return await run_one_case(tmp_path, "E14", lambda: FunctionModel(respond))


async def test_no_output_retry_prepared_by_sdk_is_complete(no_output_artifact):
    artifact = no_output_artifact
    turn = artifact["turns"][0]
    assert not completeness(turn), turn["evidence_failures"]
    assert artifact["grade"]["code_pass"], artifact["grade"]


@pytest.mark.parametrize("damage", ["canonical_cause", "canonical_attempt", "missing_capture"])
async def test_retry_capture_damage_fails_full_completeness(no_output_artifact, damage):
    artifact = copy.deepcopy(no_output_artifact)
    turn = artifact["turns"][0]
    call = next(
        c
        for c in turn["calls"]
        if any(
            p["part_kind"] == "retry-feedback"
            for m in c["request_capture"]["canonical_messages"]
            for p in m["parts"]
        )
    )
    if damage == "missing_capture":
        call.pop("request_capture")
    else:
        part = next(
            p
            for m in call["request_capture"]["canonical_messages"]
            for p in m["parts"]
            if p["part_kind"] == "retry-feedback"
        )
        part["retry"]["cause" if damage == "canonical_cause" else "attempt"] = (
            "model_retry" if damage == "canonical_cause" else 2
        )
    assert "MODEL_REQUEST_HISTORY_MISMATCH" in completeness(turn)
    assert grade_case(load_cases()[13], artifact)["status"] == "INFRA_ERROR"


async def test_explicit_reanalysis_keeps_semantic_fail_and_original_artifact(no_output_artifact):
    artifact = copy.deepcopy(no_output_artifact)
    artifact["turns"][0]["evidence_failures"] = ["MODEL_REQUEST_HISTORY_MISMATCH"]
    case = load_cases()[13]
    review = {
        "case_run_id": artifact["case_run_id"],
        "role": "Auditor",
        "reviewer": "Synthetic only",
        "artifact_sha256": artifact_digest(artifact),
        "fingerprint": artifact["fingerprint"]["digest"],
        "criteria": {
            key: {
                "status": "FAIL" if key.endswith(".constraints") else "PASS",
                "reason": "Synthetic test of retained semantic decision.",
                "evidence_refs": ["/turns/0/after"],
            }
            for key in required_semantics(case)
        },
    }
    before = copy.deepcopy(artifact)
    assert grade_case(case, artifact, review)["status"] == "INFRA_ERROR"
    result = grade_case(case, artifact, review, recompute_evidence=True)
    assert result["infrastructure_failures"] == [] and result["code_pass"]
    assert result["semantic_status"] == "FAIL" and result["status"] == "FAIL"
    assert artifact == before


def sdk_pair(cause="no_output", inline=False):
    content = (
        [{"type": "value_error", "loc": ("title",), "msg": "Synthetic invalid value", "input": "x"}]
        if cause == "validation_error"
        else "Please include your response in a tool call."
        if cause == "no_output"
        else "Synthetic model retry with </retry_feedback> delimiters."
    )
    messages = [
        ModelRequest(
            parts=[SystemPromptPart("Synthetic system"), UserPromptPart("Original intake")]
        ),
        ModelResponse(parts=[TextPart("Original model response must remain exact.")]),
        ModelRequest(
            parts=[
                RetryFeedbackPart(content, retry=RetryInfo(cause=cause, attempt=1, max_retries=3)),
                UserPromptPart("Sibling must remain exact."),
            ]
        ),
    ]
    model = TestModel(profile={"supports_inline_system_prompts": inline})
    canonical = model_message_evidence(messages)
    return canonical, {
        "model_class": "TestModel",
        "request_messages": model_message_evidence(model.prepare_messages(messages)),
        "request_capture": {
            "canonical_messages": copy.deepcopy(canonical),
            "sdk_version": "2.61.0",
            "profile": {"supports_inline_system_prompts": inline, "renders_retry_feedback": False},
        },
    }


@pytest.mark.parametrize("cause", ["no_output", "validation_error", "model_retry"])
@pytest.mark.parametrize("inline", [False, True])
def test_sdk_prepared_retry_preserves_full_pair(cause, inline):
    history, call = sdk_pair(cause, inline)
    before = copy.deepcopy((history, call))
    assert request_history_matches(history, call, require_canonical=True)
    assert (history, call) == before  # checker never mutates evidence


@pytest.mark.parametrize(
    "damage",
    [
        "history_text",
        "history_cause",
        "history_attempt",
        "history_max_retries",
        "history_missing_retry",
        "prepared_text",
        "prepared_drop",
        "prepared_extra_payload",
        "sibling_response",
        "sibling_prompt",
        "message_metadata",
        "missing_capture",
        "capture_text",
        "capture_cause",
        "capture_attempt",
        "sdk_version",
    ],
)
def test_changed_retry_or_non_retry_evidence_is_rejected(damage):
    history, call = sdk_pair()
    retry = history[2]["parts"][0]
    if damage.startswith("history_"):
        key = {
            "history_text": "content",
            "history_cause": "cause",
            "history_attempt": "attempt",
            "history_max_retries": "max_retries",
            "history_missing_retry": "retry",
        }[damage]
        if key == "retry":
            retry.pop(key)
        elif key == "content":
            retry[key] += " altered"
        else:
            retry["retry"][key] = {"cause": "model_retry", "attempt": 2, "max_retries": 4}[key]
    elif damage.startswith("capture_"):
        retry = call["request_capture"]["canonical_messages"][2]["parts"][0]
        if damage == "capture_text":
            retry["content"] += " altered"
        else:
            retry["retry"]["cause" if damage == "capture_cause" else "attempt"] = (
                "model_retry" if damage == "capture_cause" else 2
            )
    elif damage == "prepared_text":
        call["request_messages"][2]["parts"][0]["content"] += " altered"
    elif damage == "prepared_drop":
        call["request_messages"][2]["parts"].pop(0)
    elif damage == "prepared_extra_payload":
        call["request_messages"][2]["parts"][0]["extra"] = "altered"
    elif damage == "sibling_response":
        call["request_messages"][1]["parts"][0]["content"] += " altered"
    elif damage == "sibling_prompt":
        call["request_messages"][2]["parts"][1]["content"] += " altered"
    elif damage == "message_metadata":
        call["request_messages"][2]["metadata"] = {"altered": True}
    elif damage == "missing_capture":
        call.pop("request_capture")
    else:
        call["request_capture"]["sdk_version"] = "unsupported"
    assert not request_history_matches(history, call, require_canonical=True)


def saved_pair():
    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/uc5/retry_history_e14_r2.json").read_text()
    )
    history, call = sdk_pair()
    history[2]["parts"][0] = fixture["canonical_part"]
    call["request_messages"][2]["parts"][0] = fixture["prepared_part"]
    call["model_class"] = "ZaiModel"
    call.pop("request_capture")
    return history, call


def test_saved_e14_r2_representation_is_compatible_without_case_special_casing():
    history, call = saved_pair()
    assert request_history_matches(history, call, require_canonical=False)
    # Legacy has no independent canonical request metadata; v3 must not accept it.
    assert not request_history_matches(history, call, require_canonical=True)


@pytest.mark.parametrize(
    "damage", ["text", "cause", "attempt", "missing_payload", "sibling", "extra_retry_payload"]
)
def test_legacy_projection_does_not_drop_retry_or_siblings(damage):
    history, call = saved_pair()
    if damage == "text":
        history[2]["parts"][0]["content"] += " altered"
    elif damage in {"cause", "attempt"}:
        history[2]["parts"][0]["retry"][damage] = "model_retry" if damage == "cause" else 2
    elif damage == "missing_payload":
        history[2]["parts"][0].pop("content")
    elif damage == "extra_retry_payload":
        history[2]["parts"][0]["extra"] = "altered"
    else:
        call["request_messages"][1]["parts"][0]["content"] += " altered"
    assert not request_history_matches(history, call, require_canonical=False)
