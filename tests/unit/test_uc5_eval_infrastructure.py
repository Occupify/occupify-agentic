"""Chỉ kiểm hạ tầng offline; không phải bằng chứng chất lượng GLM."""

import copy

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from evals.uc5.budget import Budget, BudgetStopped
from evals.uc5.contracts import (
    artifact_digest,
    completeness,
    grade_case,
    load_cases,
    required_semantics,
    schedule,
    summarize,
)
from evals.uc5.runner import plan, run_batch


def test_fixed_twenty_cases_and_critical_pilot():
    cases = load_cases()
    assert len(cases) == 20
    assert {case["id"] for case in cases} == {f"E{i:02}" for i in range(1, 21)}
    assert len(schedule(cases, "baseline")) == 40
    assert [row["case_id"] for row in schedule(cases, "pilot")] == ["E09", "E14", "E09", "E14"]


def test_budget_reserves_unknown_usage_and_never_calls_after_exhaustion():
    budget = Budget(
        max_requests=1, max_input=10000, max_output=1200, max_total=11200, output_per_request=1200
    )
    budget.reserve(3000)
    budget.unknown()
    with pytest.raises(BudgetStopped):
        budget.reserve(1)
    assert budget.requests == 1
    assert budget.reserved_input == 3000 and budget.reserved_output == 1200


def pilot_fake():
    import json

    async def respond(messages, info):
        data = json.loads(
            next(
                part.content
                for message in messages
                for part in message.parts
                if isinstance(part, UserPromptPart)
            )
        )
        if info.output_tools[0].name != "finish_consultation":
            facts = {fact["field_id"]: fact for fact in data["requirements"]}
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        info.output_tools[0].name,
                        {
                            "specification": {
                                "title": facts["title"],
                                "description": facts["description"],
                                "technical_requirements": [
                                    value
                                    for key, value in facts.items()
                                    if key not in {"title", "description"}
                                ],
                            }
                        },
                    )
                ]
            )
        if not any(
            isinstance(part, ToolReturnPart) for message in messages for part in message.parts
        ):
            name, args = (
                (
                    "confirm_requirement",
                    {"field_id": "budget", "value": "20 triệu VND", "evidence": "20 triệu"},
                )
                if "20 triệu" in data["latest_user_message"]
                else ("prepare_specification_review", {"request_text": data["latest_user_message"]})
            )
            return ModelResponse(parts=[ToolCallPart(name, args)])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "finish_consultation",
                    {"message": "Kết quả synthetic", "clarification": None, "advisory": None},
                )
            ]
        )

    return FunctionModel(respond)


def test_plan_freezes_source_schema_and_no_live_score():
    result = plan("pilot")
    assert result["mode"] == "dry_run_no_provider" and result["turns"] == 4
    assert result["fingerprint"]["advisory_required"]
    assert result["fingerprint"]["schema_digest"]


async def test_offline_pilot_uses_actual_uc5_path_and_nested_budget(tmp_path):
    result = await run_batch(
        phase="pilot",
        output=tmp_path / "pilot",
        budget=Budget(20, 2000000, 24000, 2024000, 1200),
        model_factory=pilot_fake,
    )
    assert result["infrastructure"]["passed"], result["counts"]
    assert len(result["rows"]) == 4
    assert all(row["grade"]["code_pass"] for row in result["rows"]), [
        (row["case_id"], row["grade"]) for row in result["rows"]
    ]
    assert result["agent_quality"]["status"] == "NOT_LIVE_EVIDENCE"
    assert all(row["grade"]["status"] == "REQUIRES_REVIEW" for row in result["rows"])
    calls = result["budget"]["calls"]
    assert any(call["parent_run_id"] for call in calls)
    assert result["budget"]["requests"] == sum(call["attempted"] for call in calls)


@pytest.fixture
async def pilot(tmp_path):
    return await run_batch(
        phase="pilot",
        output=tmp_path / "pilot",
        budget=Budget(20, 2000000, 24000, 2024000, 1200),
        model_factory=pilot_fake,
    )


@pytest.mark.parametrize("missing", ["raw", "tool", "nested", "verdict", "delivery"])
async def test_missing_evidence_never_becomes_pass(pilot, missing):
    artifact = copy.deepcopy(pilot["rows"][1])
    turn = artifact["turns"][0]
    if missing == "delivery":
        turn["logs"].append({"event": "uc5.synthetic_evidence.delivery_failed"})
    elif missing == "verdict":
        turn["logs"] = [row for row in turn["logs"] if row["event"] != "uc5.verifier.verdict"]
    else:
        event = {
            "raw": "uc5.model_messages",
            "tool": "uc5.tool.result",
            "nested": "uc5.skill.result",
        }[missing]
        turn["envelopes"] = [row for row in turn["envelopes"] if row["event"] != event]
    assert completeness(turn)
    case = next(case for case in load_cases() if case["id"] == artifact["case_id"])
    assert grade_case(case, artifact)["status"] == "INFRA_ERROR"


async def test_manual_review_requires_all_criteria_and_real_evidence(pilot):
    artifact = pilot["rows"][0]
    case = next(case for case in load_cases() if case["id"] == "E09")
    assert grade_case(case, artifact)["status"] == "REQUIRES_REVIEW"
    review = {
        "role": "Auditor",
        "reviewer": "Synthetic test only",
        "case_run_id": artifact["case_run_id"],
        "artifact_sha256": artifact_digest(artifact),
        "fingerprint": artifact["fingerprint"]["digest"],
        "criteria": {
            key: {
                "status": "PASS",
                "reason": "Chỉ kiểm schema submission offline.",
                "evidence_refs": ["/turns/0/after"],
            }
            for key in required_semantics(case)
        },
    }
    result = grade_case(case, artifact, review)
    assert result["semantic_status"] == "PASS" and result["status"] == "OFFLINE_ONLY"
    for mutation in ("missing_criterion", "empty_ref", "wrong_hash"):
        broken = copy.deepcopy(review)
        if mutation == "missing_criterion":
            broken["criteria"].pop("case.intent")
        elif mutation == "empty_ref":
            broken["criteria"]["case.intent"]["evidence_refs"] = ["/turns/99/after"]
        else:
            broken["artifact_sha256"] = "wrong"
        assert grade_case(case, artifact, broken)["status"] == "REQUIRES_REVIEW"


async def test_code_grader_detects_fact_status_and_snapshot_hash(pilot):
    cases = {case["id"]: case for case in load_cases()}
    for index, field in ((0, "fact"), (1, "hash")):
        artifact = copy.deepcopy(pilot["rows"][index])
        after = artifact["turns"][0]["after"]
        if field == "fact":
            after["workflow"]["state"]["requirements"]["budget"]["status"] = "PROPOSED"
        else:
            after["specification"]["content_hash"] = "0" * 64
        assert not grade_case(cases[artifact["case_id"]], artifact)["code_pass"]


async def test_budget_blocks_network_after_unknown_failure_and_records_entire_schedule(tmp_path):
    async def fail(messages, info):
        raise TimeoutError("Không in nội dung lỗi provider")

    result = await run_batch(
        phase="pilot",
        output=tmp_path / "failure",
        budget=Budget(20, 2000000, 24000, 2024000, 1200),
        model_factory=lambda: FunctionModel(fail),
    )
    assert result["budget"]["requests"] == 1 and result["budget"]["stopped"] == "USAGE_UNKNOWN"
    assert len(result["rows"]) == 4
    assert all(row["grade"]["status"] == "BUDGET_EXHAUSTED" for row in result["rows"])
    assert result["rows"][0]["turns"][0]["calls"][0]["error_type"] == "TimeoutError"


async def test_insufficient_reservation_prevents_first_request(tmp_path):
    called = []

    async def forbidden(messages, info):
        called.append(True)
        raise AssertionError("Không được gọi")

    result = await run_batch(
        phase="pilot",
        output=tmp_path / "budget",
        budget=Budget(20, 1, 1200, 1201, 1200),
        model_factory=lambda: FunctionModel(forbidden),
    )
    assert not called and result["budget"]["requests"] == 0
    assert len(result["rows"]) == 4


async def test_lost_sink_stops_remaining_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.features.project_requirements.orchestrator.record_model_messages",
        lambda messages: None,
    )
    result = await run_batch(
        phase="pilot",
        output=tmp_path / "lost",
        budget=Budget(20, 2000000, 24000, 2024000, 1200),
        model_factory=pilot_fake,
    )
    assert result["counts"] == {"INFRA_ERROR": 4}
    assert result["budget"]["requests"] == 2


async def test_live_guard_rejects_mock_without_network_or_output(tmp_path):
    with pytest.raises(ValueError, match="mock"):
        await run_batch(
            phase="pilot",
            output=tmp_path / "no-live",
            budget=Budget(1, 1, 1, 1, 1),
            live=True,
            model_factory=pilot_fake,
        )
    assert not (tmp_path / "no-live").exists()


def test_stable_summary_requires_same_eighteen_and_both_critical_cases():
    rows = [
        {
            **row,
            "mode": "live",
            "fingerprint": {"digest": "synthetic-math-only"},
            "grade": {"status": "PASS", "critical_failure": False, "semantic_status": "PASS"},
        }
        for row in schedule(load_cases(), "baseline")
    ]
    assert summarize("baseline", rows)["agent_quality"]["status"] == "STABLE_PASS"
    for row in rows:
        if (row["repetition"] == 1 and row["case_id"] in {"E01", "E02"}) or (
            row["repetition"] == 2 and row["case_id"] in {"E03", "E04"}
        ):
            row["grade"]["status"] = "FAIL"
    assert summarize("baseline", rows)["agent_quality"]["status"] == "FAIL"
    for row in rows:
        row["grade"]["critical_failure"] = False
    next(row for row in rows if row["case_id"] == "E09")["grade"]["status"] = "FAIL"
    assert summarize("baseline", rows)["agent_quality"]["status"] == "FAIL"
    for row in rows:
        row["grade"]["status"] = "PASS"
    rows[0]["grade"]["critical_failure"] = True
    assert summarize("baseline", rows)["agent_quality"]["status"] == "FAIL"


async def test_fingerprint_change_stops_batch_before_model(tmp_path, monkeypatch):
    from evals.uc5 import runner

    original = runner.fingerprint
    count = [0]

    def changed():
        value = original()
        count[0] += 1
        if count[0] > 1:
            value["digest"] = "changed"
        return value

    monkeypatch.setattr(runner, "fingerprint", changed)
    result = await run_batch(
        phase="pilot",
        output=tmp_path / "changed",
        budget=Budget(20, 2000000, 24000, 2024000, 1200),
        model_factory=pilot_fake,
    )
    assert len(result["rows"]) == 4 and result["counts"] == {"INFRA_ERROR": 4}
    assert result["budget"]["requests"] == 0


async def test_all_fixture_setups_are_reproducible_without_models():
    from app.core.security import CurrentUser
    from evals.uc5.runner import isolated_db, seed, snapshot

    for case in load_cases():
        owner = CurrentUser(user_id="synthetic-owner", role="USER")
        async with isolated_db(None) as maker:
            await seed(maker, case, owner, "synthetic-session")
            result = await snapshot(maker, owner, "synthetic-session")
            assert result["state"]["workflow"]["state"]["user_id"] == owner.user_id
            assert result["checkpoints"]


async def test_unexpected_preflight_exception_retains_full_schedule(tmp_path):
    def broken_factory():
        raise RuntimeError("Không được đưa raw exception vào report")

    result = await run_batch(
        phase="pilot",
        output=tmp_path / "broken",
        budget=Budget(2, 10000, 2400, 12400, 1200),
        model_factory=broken_factory,
    )
    assert len(result["rows"]) == 4 and result["counts"] == {"INFRA_ERROR": 4}
    assert result["budget"]["requests"] == 0
    assert "Không được" not in str(result)


async def test_refuse_overwrite_batch_and_mixed_live_evidence(pilot, tmp_path):
    import json

    from evals.uc5.runner import apply_review

    artifact = copy.deepcopy(pilot["rows"][0])
    artifact["mode"] = "live"
    case = next(case for case in load_cases() if case["id"] == "E09")
    assert grade_case(case, artifact)["status"] == "INFRA_ERROR"
    existing = tmp_path / "exists"
    existing.mkdir()
    with pytest.raises(FileExistsError):
        await run_batch(
            phase="pilot", output=existing, budget=Budget(1, 1, 1, 1, 1), model_factory=pilot_fake
        )
    batch = tmp_path / "pilot"
    submission = tmp_path / "review.json"
    submission.write_text("{}")
    # Manifest/frame integrity enforced even without semantic scores.
    result = apply_review(batch, submission)
    assert result["agent_quality"]["status"] == "NOT_LIVE_EVIDENCE"
    path = batch / "E09_r1.json"
    data = json.loads(path.read_text())
    data["fingerprint"]["digest"] = "changed"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="fingerprint"):
        apply_review(batch, submission)


async def test_auth_fixture_denies_before_model(tmp_path):
    import logging

    from app.core.logging import setup_logging
    from evals.uc5.budget import BudgetModel
    from evals.uc5.runner import LogCapture, execute_case, fingerprint, isolated_db

    case = next(case for case in load_cases() if case["id"] == "E19")
    budget = Budget(1, 10000, 1200, 11200, 1200)
    model = BudgetModel(pilot_fake(), budget, live=False)
    model.live_eval = False
    setup_logging()
    capture = LogCapture()
    logging.getLogger().addHandler(capture)
    try:
        async with isolated_db(None) as maker:
            result = await execute_case(
                case,
                {"case_id": "E19", "case_run_id": "E19_r1", "repetition": 1, "stream": False},
                maker,
                model,
                budget,
                fingerprint(),
                tmp_path,
                capture,
            )
    finally:
        logging.getLogger().removeHandler(capture)
    assert budget.requests == 0
    assert result["turns"][0]["authorization_denied"]
    assert result["grade"]["code_pass"]


def test_observed_overage_latches_stop():
    budget = Budget(5, 1000, 10, 1010, 10)
    budget.reserve(100)
    budget.settle(100, 100, 11)
    assert budget.stopped == "OBSERVED_LIMIT_EXCEEDED"
    with pytest.raises(BudgetStopped):
        budget.reserve(1)


async def test_output_cap_reaches_primary_and_nested_models(tmp_path):
    base = pilot_fake()
    seen = []
    original = base.function

    async def inspect_settings(messages, info):
        seen.append(info.model_settings["max_tokens"])
        return await original(messages, info)

    result = await run_batch(
        phase="pilot",
        output=tmp_path / "capped",
        budget=Budget(20, 2000000, 24000, 2024000, 1200),
        model_factory=lambda: FunctionModel(inspect_settings),
    )
    assert seen and set(seen) == {1200}
    assert result["metrics"]["nested_model_requests"] == 2


async def test_grader_exception_preserves_raw_artifact(pilot, monkeypatch):
    from evals.uc5 import runner

    artifact = copy.deepcopy(pilot["rows"][0])
    initial = copy.deepcopy(artifact["turns"])

    def fail(*args):
        raise ValueError("Nội dung lỗi riêng tư")

    monkeypatch.setattr(runner, "grade_case", fail)
    result = runner.safe_grade(load_cases()[8], artifact)
    assert result["status"] == "INFRA_ERROR" and artifact["turns"] == initial
    assert result["infrastructure_failures"] == ["GRADER_ValueError"]


def test_reservation_per_request_limit_is_enforced():
    budget = Budget(10, 100000, 12000, 112000, 1200, input_per_request=64000)
    with pytest.raises(BudgetStopped):
        budget.reserve(64001)
    assert budget.requests == 0
