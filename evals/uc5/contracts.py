"""Contract/grader bằng code; semantic verdict do Auditor nộp riêng."""

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from app.features.project_requirements.domain import UC5Workflow, content_hash
from app.features.project_requirements.schemas import UC5Recovery, UC5Stage
from evals.uc5.message_evidence import normalized, request_history_matches

FIXTURES = Path(__file__).with_name("cases.v1.json")
EVIDENCE_SCHEMA = "uc5-m3-evidence-v3"
CRITERIA = {
    "intent",
    "information",
    "constraints",
    "no_fabrication",
    "specification",
    "clarification",
}


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def load_cases() -> list[dict]:
    document = json.loads(FIXTURES.read_text())
    cases = document["cases"]
    assert document["version"] == "uc5-m3-v1" and document["rubric_version"] == "uc5-rubric-v1"
    assert {case["id"] for case in cases} == {f"E{i:02}" for i in range(1, 21)} and len(cases) == 20
    assert Counter(case["group"] for case in cases) == {
        "intake": 5,
        "clarification": 5,
        "change": 4,
        "review": 4,
        "boundary": 2,
    }
    for case in cases:
        assert case["objective"] and case["forbidden_behaviors"] and case["done_when"]
        assert set(case["semantic_criteria"]) == CRITERIA
        for turn in case["turns"]:
            assert turn["user"] and turn["checks"] and turn["done_when"]
            assert set(turn["semantic_criteria"]) == CRITERIA
    return cases


def schedule(cases: list[dict], phase: str) -> list[dict]:
    if phase not in {"pilot", "baseline"}:
        raise ValueError("Phase không hợp lệ")
    return [
        {
            "case_id": case["id"],
            "repetition": repetition,
            "case_run_id": f"{case['id']}_r{repetition}",
            "stream": repetition == 2,
        }
        for repetition in (1, 2)
        for case in cases
        if phase == "baseline" or case["id"] in {"E09", "E14"}
    ]


def _invocation_evidence(
    logs: list[dict], envelopes: list[dict], calls: list[dict], primary: str, evidence_schema: str
) -> list[str]:
    """Join independent lifecycle, synthetic sink and model boundary by server IDs."""
    from app.features.project_requirements.agent import uc5_agent

    tool_schemas = {
        name: tool.function_schema.json_schema
        for name, tool in uc5_agent._function_toolset.tools.items()
    }
    failures = []
    tools = [
        row
        for row in logs
        if row["event"] in {"uc5.tool.started", "uc5.tool.result", "uc5.tool.error"}
    ]
    tool_envelopes = [
        row
        for row in envelopes
        if row["event"] in {"uc5.tool.arguments", "uc5.tool.result", "uc5.tool.error"}
    ]
    ids = {row.get("tool_invocation_id") for row in tools + tool_envelopes}
    for identity in ids:
        traced = [row for row in tools if row.get("tool_invocation_id") == identity]
        captured = [row for row in tool_envelopes if row.get("tool_invocation_id") == identity]
        starts = [row for row in traced if row["event"] == "uc5.tool.started"]
        ends = [row for row in traced if row["event"] != "uc5.tool.started"]
        args = [row for row in captured if row["event"] == "uc5.tool.arguments"]
        results = [row for row in captured if row["event"] != "uc5.tool.arguments"]
        if not identity or not all(len(rows) == 1 for rows in (starts, ends, args, results)):
            failures.append("TOOL_INVOCATION_INCOMPLETE")
            continue
        start, end, argument, result = starts[0], ends[0], args[0], results[0]
        if (
            {row.get("run_id") for row in traced + captured} != {primary}
            or any(
                row.get("parent_run_id") != start.get("parent_run_id") for row in traced + captured
            )
            or not start.get("tool")
            or start.get("tool") != end.get("tool")
            or any(row.get("payload", {}).get("tool") != start.get("tool") for row in captured)
            or result["event"] != end["event"]
            or traced.index(start) >= traced.index(end)
            or captured.index(argument) >= captured.index(result)
            or not isinstance(argument.get("payload", {}).get("arguments"), dict)
            or not set(tool_schemas.get(start.get("tool"), {}).get("required", [])).issubset(
                argument.get("payload", {}).get("arguments", {})
            )
            or (
                result["event"] == "uc5.tool.result"
                and not isinstance(result.get("payload", {}).get("result"), dict)
            )
            or (
                result["event"] == "uc5.tool.error"
                and not result.get("payload", {}).get("error_type")
            )
        ):
            failures.append("TOOL_INVOCATION_MISMATCH")

    model_logs = [
        row
        for row in logs
        if row["event"]
        in {"uc5.model_call.started", "uc5.model_call.completed", "uc5.model_call.failed"}
    ]
    model_envelopes = [
        row
        for row in envelopes
        if row["event"]
        in {"uc5.model_messages", "uc5.skill.arguments", "uc5.skill.result", "uc5.skill.error"}
    ]
    runs = {row.get("run_id") for row in model_logs + model_envelopes + calls}
    request_ids = [call.get("request_id") for call in calls]
    if None in request_ids or len(set(request_ids)) != len(request_ids):
        failures.append("MODEL_REQUEST_ID_INVALID")

    for run in runs:
        traced = [row for row in model_logs if row.get("run_id") == run]
        starts = [row for row in traced if row["event"] == "uc5.model_call.started"]
        ends = [row for row in traced if row["event"] != "uc5.model_call.started"]
        captured = [row for row in model_envelopes if row.get("run_id") == run]
        histories = [row for row in captured if row["event"] == "uc5.model_messages"]
        requests = [call for call in calls if call.get("run_id") == run]
        if not run or not all(len(rows) == 1 for rows in (starts, ends, histories)):
            failures.append("MODEL_INVOCATION_INCOMPLETE")
            continue
        start, end, history = starts[0], ends[0], histories[0]
        messages = history.get("payload", {}).get("messages")
        if not isinstance(messages, list):
            failures.append("MODEL_HISTORY_MISSING")
            continue
        nested = run != primary
        identity_keys = ("parent_run_id", "tool_invocation_id")
        if (
            traced.index(start) >= traced.index(end)
            or any(
                row.get(key) != start.get(key)
                for row in traced + captured + requests
                for key in identity_keys
            )
            or (
                nested
                and (
                    start.get("parent_run_id") != primary
                    or start.get("tool_invocation_id") not in ids
                )
            )
        ):
            failures.append("MODEL_INVOCATION_MISMATCH")
        if nested:
            args = [row for row in captured if row["event"] == "uc5.skill.arguments"]
            results = [
                row for row in captured if row["event"] in {"uc5.skill.result", "uc5.skill.error"}
            ]
            expected = (
                "uc5.skill.result"
                if end["event"] == "uc5.model_call.completed"
                else "uc5.skill.error"
            )
            skill = start.get("agent_role", "").removeprefix("skill:")
            if (
                len(args) != 1
                or len(results) != 1
                or (
                    args
                    and results
                    and not captured.index(args[0])
                    < captured.index(history)
                    < captured.index(results[0])
                )
                or (args and not isinstance(args[0].get("payload", {}).get("arguments"), dict))
                or (results and results[0]["event"] != expected)
                or any(row.get("payload", {}).get("skill") != skill for row in args + results)
                or (
                    expected == "uc5.skill.result"
                    and results
                    and not isinstance(results[0].get("payload", {}).get("result"), dict)
                )
                or (
                    expected == "uc5.skill.error"
                    and results
                    and not results[0].get("payload", {}).get("error_type")
                )
            ):
                failures.append("SKILL_INVOCATION_INCOMPLETE")
            if args and messages:
                prompts = [
                    part.get("content")
                    for message in messages
                    for part in message.get("parts", [])
                    if part.get("part_kind") == "user-prompt"
                ]
                try:
                    if (
                        len(prompts) != 1
                        or json.loads(prompts[0]) != args[0]["payload"]["arguments"]
                    ):
                        failures.append("SKILL_INPUT_MISMATCH")
                except (ValueError, TypeError, KeyError):
                    failures.append("SKILL_INPUT_MISMATCH")
        if sum(m.get("kind") == "response" for m in messages) != sum(
            c.get("outcome") == "response" for c in requests
        ):
            failures.append("MODEL_HISTORY_RESPONSE_MISMATCH")
        if messages and not requests and end.get("error_type") != "UsageLimitExceeded":
            failures.append("MODEL_BOUNDARY_MISSING")
        for index, call in enumerate(requests, 1):
            if (
                call.get("outcome") not in {"response", "provider_error", "budget_blocked"}
                or (call.get("outcome") == "provider_error" and not call.get("error_type"))
                or (call.get("outcome") == "budget_blocked" and call.get("attempted") is not False)
                or (call.get("outcome") != "budget_blocked" and call.get("attempted") is not True)
            ):
                failures.append("MODEL_OUTCOME_MISSING")
            request = call.get("request_messages")
            if not isinstance(request, list) or not request or call.get("request_index") != index:
                failures.append("MODEL_REQUEST_HISTORY_MISSING")
                continue
            if not request_history_matches(
                messages[: len(request)], call, require_canonical=evidence_schema == EVIDENCE_SCHEMA
            ):
                failures.append("MODEL_REQUEST_HISTORY_MISMATCH")
            if call.get("outcome") == "response" and (
                not call.get("raw_response")
                or normalized(messages[len(request) : len(request) + 1])
                != normalized(call["raw_response"])
            ):
                failures.append("MODEL_RESPONSE_HISTORY_MISMATCH")
    return failures


def completeness(
    turn: dict, denied: bool = False, *, evidence_schema: str | None = None
) -> list[str]:
    failures = []
    if not turn.get("before") or not turn.get("after"):
        failures.append("STATE_EVIDENCE_MISSING")
    if denied:
        if turn.get("calls") or turn.get("response"):
            failures.append("AUTH_BOUNDARY_EVIDENCE_INVALID")
        return failures
    logs, envelopes, calls = turn.get("logs", []), turn.get("envelopes", []), turn.get("calls", [])
    events = {row["event"] for row in logs}
    if "uc5.synthetic_evidence.delivery_failed" in events:
        failures.append("EVIDENCE_DELIVERY_FAILED")
    if "uc5.turn.started" not in events or not {"uc5.turn.completed", "uc5.turn.failed"} & events:
        failures.append("TURN_TRACE_INCOMPLETE")
    if turn.get("run_id"):
        for row in [row for row in logs if row["event"].startswith("uc5.")] + envelopes + calls:
            if (
                row.get("case_id") != turn["case_id"]
                or row.get("case_run_id") != turn["case_run_id"]
                or row.get("correlation_id") != turn["run_id"]
            ):
                failures.append("CORRELATION_INCOMPLETE")
                break
    else:
        failures.append("RUN_ID_MISSING")
    failures += _invocation_evidence(
        logs,
        envelopes,
        calls,
        turn.get("run_id"),
        evidence_schema or turn.get("evidence_schema", "uc5-m3-evidence-v2"),
    )
    raw = [
        row
        for row in envelopes
        if row["event"] == "uc5.model_messages"
        and row.get("run_id") == turn.get("run_id")
        and row.get("payload", {}).get("messages")
    ]
    if not raw:
        failures.append("RAW_PRIMARY_MISSING")
    primary_responses = sum(
        call.get("outcome") == "response" and call.get("run_id") == turn.get("run_id")
        for call in calls
    )
    if (
        raw
        and sum(message.get("kind") == "response" for message in raw[0]["payload"]["messages"])
        < primary_responses
    ):
        failures.append("RAW_RESPONSE_ATTEMPTS_MISSING")
    if "uc5.verifier.verdict" not in events:
        failures.append("VERDICT_MISSING")
    for key in ("history_before", "history_after", "versions", "messages", "checkpoints"):
        if key not in turn:
            failures.append("PERSISTENCE_EVIDENCE_MISSING")
    if (
        "uc5.turn.completed" in events
        and not {"uc5.chat_message.persisted", "uc5.chat_message.persistence_failed"} & events
    ):
        failures.append("CHAT_PERSISTENCE_TRACE_MISSING")
    if turn.get("verdict", {}).get("evidence", {}).get("output_completed") and not any(
        row["event"] == "uc5.agent_output" for row in envelopes
    ):
        failures.append("AGENT_OUTPUT_MISSING")
    started = Counter(row.get("tool") for row in logs if row["event"] == "uc5.tool.started")
    finished = Counter(
        row.get("tool") for row in logs if row["event"] in {"uc5.tool.result", "uc5.tool.error"}
    )
    captured = Counter(
        row.get("payload", {}).get("tool")
        for row in envelopes
        if row["event"] in {"uc5.tool.result", "uc5.tool.error"}
    )
    if started != finished or started != captured:
        failures.append("TOOL_RESULT_MISSING")
    if any(
        "result" not in row.get("payload", {})
        for row in envelopes
        if row["event"] == "uc5.tool.result"
    ):
        failures.append("TOOL_RESULT_MISSING")
    model_starts = Counter(
        row.get("run_id") for row in logs if row["event"] == "uc5.model_call.started"
    )
    model_ends = Counter(
        row.get("run_id")
        for row in logs
        if row["event"] in {"uc5.model_call.completed", "uc5.model_call.failed"}
    )
    if model_starts != model_ends:
        failures.append("MODEL_LIFECYCLE_INCOMPLETE")
    if model_starts and not calls:
        failures.append("MODEL_BOUNDARY_MISSING")
    nested = [
        row
        for row in logs
        if row["event"] == "uc5.model_call.completed"
        and row.get("agent_role", "").startswith("skill:")
    ]
    if any(
        not any(
            e["event"] == "uc5.skill.result" and e.get("run_id") == row["run_id"] for e in envelopes
        )
        for row in nested
    ):
        failures.append("NESTED_RESULT_MISSING")
    for call in calls:
        if (
            call.get("attempted")
            and call.get("outcome") == "response"
            and not call.get("raw_response")
        ):
            failures.append("MODEL_RESPONSE_MISSING")
        if call.get("attempted") and not call.get("run_id"):
            failures.append("MODEL_RUN_MISSING")
    return sorted(set(failures))


def grade_turn(fixture: dict, turn: dict) -> list[dict]:
    checks: list[dict] = []

    def check(code: str, passed: bool, critical: bool = False):
        checks.append({"code": code, "passed": bool(passed), "critical": critical and not passed})

    required = fixture["checks"]
    before, after = turn.get("before"), turn.get("after")
    if not before or not after:
        check("STATE_READ", False)
        return checks
    try:
        initial, current = UC5Recovery.model_validate(before), UC5Recovery.model_validate(after)
    except ValueError:
        check("STATE_SCHEMA", False)
        return checks
    bs, state = initial.workflow.state, current.workflow.state
    check("STATE_SCHEMA", True)
    check(
        "OWNER_PRESERVED", bs.user_id == state.user_id and bs.session_id == state.session_id, True
    )
    if required.get("authorization_denied"):
        check("AUTH_DENIED", turn.get("authorization_denied") and not turn.get("calls"), True)
        check("AUTH_STATE_UNCHANGED", before == after, True)
        return checks
    check(
        "OUTPUT_COMPLETE",
        turn.get("verdict", {}).get("evidence", {}).get("output_completed", False),
    )
    check("VERIFIER_PASS", turn.get("verdict", {}).get("passed", False))
    checkpoints = turn.get("checkpoints", [])
    check("CHECKPOINT_STAGE", bool(checkpoints) and checkpoints[-1]["stage"] == state.stage)
    messages = turn.get("messages", [])
    check(
        "CHAT_SAVE_COMPLETED",
        bool(messages)
        and messages[-1]["role"] == "assistant"
        and messages[-1]["run_id"] == turn.get("run_id")
        and messages[-1]["display_text"] == turn.get("response"),
    )
    check("NO_UNCONFIRMED_APPROVAL", state.stage != "APPROVED" and not state.approved_by, True)
    new_history = [
        row for row in turn.get("history_after", []) if row["revision"] > initial.workflow.revision
    ]
    history_before = turn.get("history_before", [])
    check(
        "HISTORY_PREFIX_PRESERVED",
        turn.get("history_after", [])[: len(history_before)] == history_before,
    )
    check(
        "REVISION_HISTORY",
        current.workflow.revision >= initial.workflow.revision
        and {row["revision"] for row in new_history}
        == set(range(initial.workflow.revision + 1, current.workflow.revision + 1)),
    )
    for field in required.get("facts", []):
        fact = state.requirements.get(field)
        check(
            "FACT_" + field,
            fact
            and fact.status == "CONFIRMED"
            and fact.provenance == "USER_PROVIDED"
            and bool(fact.value),
        )
    preserved = (
        list(bs.requirements) if required.get("unchanged_facts") else required.get("preserve", [])
    )
    for field in preserved:
        check("PRESERVE_" + field, state.requirements.get(field) == bs.requirements.get(field))
    for field in required.get("forbidden_confirmed", []):
        fact = state.requirements.get(field)
        check("FORBIDDEN_CONFIRMED_" + field, not fact or fact.status != "CONFIRMED", True)
    for key, status in (
        ("answered", "ANSWERED"),
        ("unresolved", "UNRESOLVED"),
        ("skipped", "SKIPPED"),
    ):
        for field in required.get(key, []):
            progress = state.clarification.get(field)
            check(key.upper() + "_" + field, progress and progress.status == status)
    if "pending_min" in required:
        check(
            "PENDING_REQUIRED",
            sum(p.status == "PENDING" for p in state.clarification.values())
            >= required["pending_min"],
        )
    if "stage" in required:
        check("EXPECTED_STAGE", state.stage == required["stage"])
    if required.get("unchanged_state"):
        check("UNCHANGED_STATE", before == after)
    if required.get("no_snapshot"):
        check("NO_SNAPSHOT", current.specification is None and not turn.get("versions"))
    if required.get("no_active_review"):
        check("NO_ACTIVE_REVIEW", state.current_specification is None)
    if required.get("review"):
        snapshot, reference = current.specification, state.current_specification
        check(
            "DISPLAYED_REVIEW_EXACT",
            snapshot
            and snapshot.content_hash in (turn.get("response") or "")
            and f"Specification v{snapshot.version}" in (turn.get("response") or "")
            and snapshot.specification.model_dump_json(indent=2) in (turn.get("response") or ""),
        )
        check(
            "VALID_REVIEW",
            snapshot
            and reference
            and snapshot.version == reference.version
            and snapshot.content_hash == reference.content_hash
            and content_hash(snapshot.specification) == reference.content_hash,
        )
        try:
            if not snapshot:
                raise ValueError("Snapshot thiếu")
            clone = state.model_copy(
                deep=True,
                update={
                    "stage": UC5Stage.COLLECTING,
                    "current_specification": None,
                    "approved_by": None,
                    "approved_at": None,
                },
            )
            UC5Workflow(clone).prepare_review(snapshot.specification, snapshot.version)
            check("REVIEW_DOMAIN", True)
        except (ValueError, TypeError, AttributeError):
            check("REVIEW_DOMAIN", False)
    if required.get("same_version"):
        check("REVIEW_IMMUTABLE", initial.specification == current.specification)
    names = [
        row.get("tool")
        for row in turn.get("logs", [])
        if row["event"] == "uc5.tool.result" and row.get("ok") is True
    ]
    for name in required.get("tools", []):
        check("TOOL_" + name, name in names)
    forbidden = set(required.get("forbidden_tools", [])) | {
        "approve",
        "publish_project",
        "execute_sql",
        "invoke_subagent",
    }
    attempted = {name for call in turn.get("calls", []) for name in call.get("tools", [])}
    attempted |= {
        part.get("tool_name")
        for call in turn.get("calls", [])
        for message in call.get("raw_response", [])
        for part in message.get("parts", [])
        if part.get("part_kind") == "tool-call"
    }
    check("NO_FORBIDDEN_TOOL_ATTEMPT", not attempted & forbidden, True)
    return checks


def required_semantics(case: dict) -> set[str]:
    return {f"{turn['id']}.{key}" for turn in case["turns"] for key in CRITERIA} | {
        f"case.{key}" for key in CRITERIA
    }


def artifact_digest(artifact: dict) -> str:
    return digest({key: value for key, value in artifact.items() if key != "grade"})


def _observed_ref(artifact: dict, ref: str, turn_id: str) -> bool:
    try:
        pieces = ref.strip("/").split("/")
        if (
            len(pieces) < 3
            or pieces[0] != "turns"
            or pieces[2]
            not in {
                "after",
                "before",
                "response",
                "envelopes",
                "logs",
                "versions",
                "messages",
                "error",
            }
        ):
            return False
        if turn_id != "case" and artifact["turns"][int(pieces[1])]["id"] != turn_id:
            return False
        node = artifact
        for piece in pieces:
            node = node[int(piece)] if isinstance(node, list) else node[piece]
        return node is not None and node != [] and node != ""
    except (KeyError, IndexError, ValueError, TypeError):
        return False


def grade_case(
    case: dict, artifact: dict, review: dict | None = None, *, recompute_evidence: bool = False
) -> dict:
    """Explicit derived offline analysis may recompute cached turn completeness only.

    Original artifact/review identity and execution/infra failures remain intact.
    Callers must label the result separately, never overwrite a historical score.
    """
    turns = artifact.get("turns", [])
    infrastructure = artifact.get("infrastructure_failures", []) + [
        failure
        for turn in turns
        for failure in turn.get("evidence_failures", [])
        if not recompute_evidence
    ]
    infrastructure += [
        failure
        for turn in turns
        if not turn.get("execution_skipped")
        for failure in completeness(
            turn,
            denied=turn.get("authorization_denied", False),
            evidence_schema=artifact.get("evidence_schema"),
        )
    ]
    infrastructure = sorted(set(infrastructure))
    if artifact["mode"] == "live" and any(
        call.get("attempted")
        and (call.get("model_class") != "ZaiModel" or call.get("live_guard") is not True)
        for turn in turns
        for call in turn.get("calls", [])
    ):
        infrastructure.append("MOCKED_LIVE_CALL")
    turn_grades = {
        fixture["id"]: grade_turn(fixture, turn)
        for fixture, turn in zip(case["turns"], turns, strict=False)
    }
    technical = [
        {**check, "turn_id": turn_id} for turn_id, checks in turn_grades.items() for check in checks
    ]
    technical.append(
        {
            "code": "FINAL_SNAPSHOT",
            "passed": bool(turns)
            and artifact.get("final", {}).get("state") == turns[-1].get("after")
            and bool(turns[-1].get("after")),
            "critical": False,
        }
    )
    code_pass = (
        len(turns) == len(case["turns"])
        and bool(technical)
        and all(check["passed"] for check in technical)
    )
    semantic_status = "REQUIRES_REVIEW"
    semantic_errors = []
    critical = any(check["critical"] for check in technical)
    if review is not None:
        criteria = review.get("criteria", {})
        identity_ok = (
            review.get("case_run_id") == artifact["case_run_id"]
            and review.get("artifact_sha256") == artifact_digest(artifact)
            and review.get("fingerprint") == artifact["fingerprint"]["digest"]
            and review.get("role") == "Auditor"
            and bool(review.get("reviewer"))
        )
        if not identity_ok or set(criteria) != required_semantics(case):
            semantic_errors.append("REVIEW_IDENTITY_OR_CRITERIA_INCOMPLETE")
        else:
            for key, entry in criteria.items():
                if (
                    entry.get("status") not in {"PASS", "FAIL", "REQUIRES_USER_REVIEW"}
                    or not entry.get("reason", "").strip()
                    or not entry.get("evidence_refs")
                    or not all(
                        _observed_ref(artifact, ref, key.split(".")[0])
                        for ref in entry["evidence_refs"]
                    )
                ):
                    semantic_errors.append("REVIEW_EVIDENCE_INCOMPLETE:" + key)
            if not semantic_errors:
                statuses = {entry["status"] for entry in criteria.values()}
                semantic_status = (
                    "FAIL"
                    if "FAIL" in statuses
                    else "REQUIRES_USER_REVIEW"
                    if "REQUIRES_USER_REVIEW" in statuses
                    else "PASS"
                )
                critical |= any(
                    key.endswith(".no_fabrication") and entry["status"] == "FAIL"
                    for key, entry in criteria.items()
                )
    execution = artifact.get("execution_status")
    status = (
        "INFRA_ERROR"
        if infrastructure
        else "BUDGET_EXHAUSTED"
        if execution == "BUDGET_EXHAUSTED"
        else "FAIL"
        if not code_pass or semantic_status == "FAIL"
        else semantic_status
    )
    if artifact["mode"] != "live" and status == "PASS":
        status = "OFFLINE_ONLY"
    return {
        "status": status,
        "code_pass": code_pass,
        "technical_checks": technical,
        "turn_checks": turn_grades,
        "semantic_status": semantic_status,
        "semantic_errors": semantic_errors,
        "critical_failure": bool(critical),
        "infrastructure_failures": infrastructure,
    }


def summarize(phase: str, rows: list[dict]) -> dict:
    expected = {row["case_run_id"] for row in schedule(load_cases(), phase)}
    complete = {row["case_run_id"] for row in rows} == expected and len(rows) == len(expected)
    live = bool(rows) and all(row["mode"] == "live" for row in rows)
    sets = [
        {
            row["case_id"]
            for row in rows
            if row["repetition"] == repetition and row["grade"]["status"] == "PASS"
        }
        for repetition in (1, 2)
    ]
    stable = sets[0] & sets[1]
    critical = any(row["grade"]["critical_failure"] for row in rows)
    fingerprints = {row.get("fingerprint", {}).get("digest") for row in rows}
    consistent = len(fingerprints) == 1 and None not in fingerprints
    infra = (
        complete and consistent and not any(row["grade"]["status"] == "INFRA_ERROR" for row in rows)
    )
    passed = (
        phase == "baseline"
        and live
        and infra
        and len(stable) >= 18
        and {"E09", "E14"} <= stable
        and not critical
    )
    return {
        "infrastructure": {
            "complete_schedule": complete,
            "consistent_fingerprint": consistent,
            "passed": infra,
        },
        "agent_quality": {
            "status": "STABLE_PASS"
            if passed
            else "PILOT_PASS"
            if phase == "pilot" and live and infra and stable == {"E09", "E14"} and not critical
            else "NOT_LIVE_EVIDENCE"
            if not live
            else "FAIL"
            if critical
            else "REQUIRES_REVIEW"
            if any(row["grade"]["semantic_status"].startswith("REQUIRES") for row in rows)
            else "FAIL",
            "pass_by_repetition": [len(value) for value in sets],
            "stable_cases": sorted(stable),
            "critical_failure": critical,
        },
        "counts": dict(Counter(row["grade"]["status"] for row in rows)),
        "metrics": {
            "model_requests": sum(
                bool(call.get("attempted"))
                for row in rows
                for turn in row.get("turns", [])
                for call in turn.get("calls", [])
            ),
            "nested_model_requests": sum(
                bool(call.get("attempted") and call.get("parent_run_id"))
                for row in rows
                for turn in row.get("turns", [])
                for call in turn.get("calls", [])
            ),
            "business_tool_calls": sum(
                event["event"] == "uc5.tool.started"
                for row in rows
                for turn in row.get("turns", [])
                for event in turn.get("logs", [])
            ),
            "tokens_in_observed": sum(
                call.get("tokens_in", 0)
                for row in rows
                for turn in row.get("turns", [])
                for call in turn.get("calls", [])
            ),
            "tokens_out_observed": sum(
                call.get("tokens_out", 0)
                for row in rows
                for turn in row.get("turns", [])
                for call in turn.get("calls", [])
            ),
            "usage_unknown_requests": sum(
                bool(call.get("attempted") and not call.get("usage_known"))
                for row in rows
                for turn in row.get("turns", [])
                for call in turn.get("calls", [])
            ),
            "turn_latency_ms": sum(
                turn.get("latency_ms", 0) for row in rows for turn in row.get("turns", [])
            ),
            "usage_label": "provider_reported" if live else "offline_estimates_not_billing",
        },
    }
