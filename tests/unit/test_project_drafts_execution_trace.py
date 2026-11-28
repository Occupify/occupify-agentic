"""Actual UC5 execution plumbing, no eval imports, provider or lifespan."""

import hashlib
import json
import subprocess
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ThinkingPart
from pydantic_ai.models.function import FunctionModel

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_recent_logs, log_context
from app.db.models import ChatSession
from app.features.project_drafts.agent import draft_agent
from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator
from app.features.project_drafts.service import ProjectDraftService


async def setup_draft(db, user, monkeypatch):
    sid = str(uuid.uuid4())
    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    db.add(ChatSession(id=sid, user_id=user.user_id, uc5_generation=2, title="Synthetic"))
    await db.commit()
    await ProjectDraftService(db, user).bootstrap(
        sid, client_message_id=None, input_digest="a" * 64
    )
    return sid


async def send(db, user, sid, key="turn", text="Tên dự án là Synthetic Secret-Free"):
    return await ProjectDraftOrchestrator(db, user, sid).handle(
        text, client_message_id=key, input_digest=hashlib.sha256(text.encode()).hexdigest()
    )


async def detail(client, sid):
    response = await client.get("/ai/dev/uc5-traces", params={"sessionId": sid})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    listing = response.json()["data"]
    assert listing["retention"]["durable"] is False
    run = listing["runs"][-1]
    response = await client.get(f"/ai/dev/uc5-traces/{run['run_id']}", params={"sessionId": sid})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return response.json()["data"]


async def test_success_actual_output_changes_receipt_final_and_safe_feed(
    client, test_db, mock_user, monkeypatch
):
    sid = await setup_draft(test_db, mock_user, monkeypatch)

    async def respond(messages, info):
        return ModelResponse(
            parts=[
                TextPart(
                    json.dumps(
                        {
                            "facts": [
                                {"field_id": "title", "value": "Synthetic Secret-Free"},
                                {"field_id": "period", "value": "INVALID_PERIOD"},
                            ]
                        }
                    )
                )
            ]
        )

    with draft_agent.override(model=FunctionModel(respond)):
        result = await send(test_db, mock_user, sid)
    trace = await detail(client, sid)
    events = trace["events"]
    assert trace["status"] == "completed" and trace["capture_status"] == "complete"
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert all(e["run_id"] == trace["run_id"] and e["session_id"] == sid for e in events)
    by = {e["event"]: e for e in events}
    assert by["input.received"]["payload"]["received"] == "Tên dự án là Synthetic Secret-Free"
    assert by["routing.resolved"]["payload"]["source"] == "server_resolver"
    assert by["model.request.completed"]["duration_ms"] >= 0
    assert (
        by["understanding.completed"]["payload"]["output"]["facts"][0]["value"]
        == "Synthetic Secret-Free"
    )
    candidates = by["validation.completed"]["payload"]["candidates"]
    assert [c["outcome"] for c in candidates] == ["accepted", "rejected"]
    assert candidates[1]["codes"] == ["INVALID_ENUM"]
    assert trace["persisted"]["changes"][0]["after"]["provenance"] == "USER_PROVIDED"
    assert trace["persisted"]["message"]["text"] == result.reply
    assert by["final.returned"]["payload"]["message_id"] == result.message_id
    assert not any(e["event"].startswith(("tool.", "skill.")) for e in events)
    public = json.dumps(get_recent_logs(1000, session_id=sid))
    assert "Synthetic Secret-Free" not in public and "INVALID_PERIOD" not in public
    assert trace["run_id"] in public
    rendered = subprocess.run(
        ["node", str(Path(__file__).resolve().parents[1] / "frontend/trace_fixture.cjs")],
        input=json.dumps(trace),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert rendered.returncode == 0, rendered.stderr


async def test_retry_official_output_no_reasoning_secrets_and_cross_owner_guard(
    client, test_db, mock_user, monkeypatch
):
    sid = await setup_draft(test_db, mock_user, monkeypatch)
    calls = []

    async def respond(messages, info):
        calls.append(messages)
        text = (
            '{"mode":"WRONG", "api_key":"SECRET_KEY", "thinking":"SECRET_REASONING"}'
            if len(calls) == 1
            else '{"mode":"progress"}'
        )
        return ModelResponse(
            parts=[ThinkingPart(content="PRIVATE_CHAIN_OF_THOUGHT"), TextPart(text)]
        )

    with draft_agent.override(model=FunctionModel(respond)):
        await send(test_db, mock_user, sid, text="Authorization: Bearer SECRET_BEARER")
    trace = await detail(client, sid)
    attempts = [e for e in trace["events"] if e["event"] == "model.request.completed"]
    assert len(calls) == len(attempts) == 2
    assert attempts[1]["payload"]["retry_feedback"], [
        [(type(m).__name__, [p.part_kind for p in m.parts]) for m in c] for c in calls
    ]
    assert [e["payload"]["attempt"] for e in attempts] == [1, 2]
    data = json.dumps(trace)
    for secret in ("SECRET_KEY", "SECRET_REASONING", "PRIVATE_CHAIN_OF_THOUGHT", "SECRET_BEARER"):
        assert secret not in data
    denied = await client.get(
        f"/ai/dev/uc5-traces/{trace['run_id']}",
        params={"sessionId": sid},
        headers={"X-User-Id": "foreign"},
    )
    assert denied.status_code == 404
    other = await setup_draft(test_db, mock_user, monkeypatch)
    denied = await client.get(f"/ai/dev/uc5-traces/{trace['run_id']}", params={"sessionId": other})
    assert denied.status_code == 404


@pytest.mark.parametrize("stream", [False, True])
async def test_http_sse_route_affinity_same_run_and_replay_no_fictional_calls(
    client, test_db, mock_user, monkeypatch, stream
):
    sid = await setup_draft(test_db, mock_user, monkeypatch)
    calls = []

    async def respond(messages, info):
        calls.append(1)
        return ModelResponse(parts=[TextPart('{"mode":"progress"}')])

    with draft_agent.override(model=FunctionModel(respond)):
        for _ in range(2):
            with log_context(run_id="ambient_parent", session_id="ambient_session"):
                res = await client.post(
                    f"/ai/chat/messages?stream={str(stream).lower()}",
                    data={"sessionId": sid, "message": "Xem tiến độ", "clientMessageId": "replay"},
                )
            assert res.status_code == 200
            if stream:
                assert "event: delta" in res.text and "event: error" not in res.text
            trace = await detail(client, sid)
    assert len(calls) == 1
    assert trace["status"] == "replayed" and trace["original_run_id"]
    assert not any(e["event"].startswith("model.") for e in trace["events"])
    route = next(e for e in trace["events"] if e["event"] == "routing.resolved")
    assert route["payload"]["source"] == "session_affinity"
    assert route["payload"]["router_usage"] is None
    logs = get_recent_logs(1000, session_id=sid)
    assert any(
        e["event"] == "chat.route_selected" and e.get("run_id") == trace["run_id"] for e in logs
    )


@pytest.mark.parametrize("boundary", ["save", "link"])
async def test_partial_commit_failed_delivery_then_recovery_has_true_steps(
    client, test_db, mock_user, monkeypatch, boundary
):
    from app.db.repositories.chat import ChatRepository
    from app.db.repositories.project_drafts import ProjectDraftRepository

    sid = await setup_draft(test_db, mock_user, monkeypatch)
    calls = []

    async def respond(messages, info):
        calls.append(1)
        return ModelResponse(
            parts=[TextPart('{"facts":[{"field_id":"title","value":"Committed Title"}]}')]
        )

    async def fail(*a, **k):
        raise RuntimeError("SECRET_EXCEPTION must never enter trace")

    target, method = (
        (ChatRepository, "save_turn")
        if boundary == "save"
        else (ProjectDraftRepository, "deliver_conversation")
    )
    with draft_agent.override(model=FunctionModel(respond)):
        with patch.object(target, method, fail), pytest.raises(AppError):
            await send(test_db, mock_user, sid)
        failed = await detail(client, sid)
        assert failed["status"] == "failed" and failed["persisted"]["status"] == "COMMITTED"
        assert any(e["event"] == "draft.committed" for e in failed["events"])
        assert not any(e["event"] == "run.completed" for e in failed["events"])
        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert state.slots["title"].value == "Committed Title"
        await send(test_db, mock_user, sid)
    recovered = await detail(client, sid)
    assert len(calls) == 1 and recovered["status"] == "replayed"
    assert recovered["persisted"]["status"] == "DELIVERED"
    assert any(
        e["event"] == ("chat.recovered" if boundary == "link" else "chat.saved")
        for e in recovered["events"]
    )
    assert "SECRET_EXCEPTION" not in json.dumps(failed)


@pytest.mark.parametrize("kind", ["malformed", "provider_error"])
async def test_model_failure_is_safe_response_without_success_or_secret_leak(
    client, test_db, mock_user, monkeypatch, kind
):
    sid = await setup_draft(test_db, mock_user, monkeypatch)

    async def respond(messages, info):
        if kind == "provider_error":
            raise RuntimeError("Bearer SECRET_PROVIDER")
        return ModelResponse(
            parts=[TextPart('{"api_key":"SECRET_BAD_JSON", "thinking":"SECRET_THOUGHT", INVALID')]
        )

    with draft_agent.override(model=FunctionModel(respond)):
        await send(test_db, mock_user, sid)
    trace = await detail(client, sid)
    assert trace["status"] == "model_failed_safe_response"
    assert trace["persisted"]["changes"] == []
    assert "SECRET_" not in json.dumps(trace)
    assert not any(e["event"] == "run.completed" for e in trace["events"])
    if kind == "provider_error":
        failure = next(e for e in trace["events"] if e["event"] == "model.request.failed")
        assert failure["payload"]["usage"] is None and failure["duration_ms"] >= 0


async def test_trace_capture_failure_and_retention_do_not_change_business(
    client, test_db, mock_user, monkeypatch
):
    from app.features.project_drafts import trace as tracing

    sid = await setup_draft(test_db, mock_user, monkeypatch)

    async def respond(messages, info):
        return ModelResponse(
            parts=[TextPart('{"facts":[{"field_id":"title","value":"Saved Despite Observer"}]}')]
        )

    with patch.object(tracing, "sanitize", side_effect=RuntimeError("observer")):
        with draft_agent.override(model=FunctionModel(respond)):
            result = await send(test_db, mock_user, sid)
    trace = await detail(client, sid)
    assert result.state["slots"]["title"]["value"] == "Saved Despite Observer"
    assert trace["capture_status"] == "partial" and trace["dropped_events"] > 0
    monkeypatch.setattr(tracing, "MAX_RUNS", 1)
    monkeypatch.setattr(tracing, "MAX_BYTES", 100)
    with draft_agent.override(model=FunctionModel(respond)):
        await send(test_db, mock_user, sid, key="next")
    limited = await detail(client, sid)
    assert limited["capture_status"] == "partial" and limited["events"] == []
    expired = await client.get(f"/ai/dev/uc5-traces/{trace['run_id']}", params={"sessionId": sid})
    assert expired.status_code == 404


async def test_actual_semantic_routing_request_is_in_same_run_without_extra_calls(
    client, test_db, mock_user, monkeypatch
):
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.usage import RequestUsage

    from app.features.chat.intent_router import intent_agent

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    seen = []

    async def route(messages, info):
        seen.append("routing")
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"intent": "uc5"})],
            usage=RequestUsage(input_tokens=17, output_tokens=3),
        )

    async def understand(messages, info):
        seen.append("understanding")
        return ModelResponse(parts=[TextPart('{"mode":"progress"}')])

    with (
        intent_agent.override(model=FunctionModel(route)),
        draft_agent.override(model=FunctionModel(understand)),
    ):
        res = await client.post(
            "/ai/chat/messages", data={"message": "Tạo bản nháp dự án Synthetic"}
        )
    assert res.status_code == 200
    sid = res.json()["data"]["sessionId"]
    trace = await detail(client, sid)
    requests = [e for e in trace["events"] if e["event"] == "model.request.completed"]
    assert seen == ["routing", "understanding"]
    assert [e["payload"]["logical_run"] for e in requests] == seen
    assert requests[0]["payload"]["usage"]["input_tokens"] == 17
    assert requests[0]["seq"] < next(
        e["seq"] for e in trace["events"] if e["event"] == "routing.resolved"
    )


@pytest.mark.parametrize("action", ["single", "multi", "reject", "clarify"])
async def test_human_interpreted_vs_validated_vs_persisted_members(
    client, test_db, mock_user, monkeypatch, action
):
    from pydantic_ai.messages import UserPromptPart

    sid = await setup_draft(test_db, mock_user, monkeypatch)
    count = 0

    async def respond(messages, info):
        nonlocal count
        count += 1
        payload = json.loads(
            next(
                p.content
                for m in reversed(messages)
                for p in m.parts
                if isinstance(p, UserPromptPart)
            )
        )
        if count == 1:
            output = {
                "proposal": {
                    "field_id": "deliverables",
                    "options": [{"value": "Trang A"}, {"value": "Trang B"}, {"value": "Trang C"}],
                }
            }
        else:
            selection = {
                "action": "choose" if action in {"single", "multi"} else action,
                "field_id": "deliverables",
                "batch_id": payload["state"]["choices"][0]["batch_id"],
            }
            if action == "single":
                selection["labels"] = ["A"]
            if action == "multi":
                selection.update(all=True, expected_count=3)
            output = {"mode": "select", "selection": selection}
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    with draft_agent.override(model=FunctionModel(respond)):
        await send(test_db, mock_user, sid, key="proposal", text="Xin gợi ý")
        result = await send(test_db, mock_user, sid, key="decision", text="Synthetic decision")
    trace = await detail(client, sid)
    interpreted = next(e for e in trace["events"] if e["event"] == "human_decision.interpreted")
    planned = next(e for e in trace["events"] if e["event"] == "human_decision.planned")
    assert interpreted["payload"]["authority"] == "model_interpretation_only"
    assert planned["status"] == "validated_not_committed"
    if action in {"single", "multi"}:
        accepted = trace["persisted"]["changes"][-1]["after"]
        assert accepted["provenance"] == "AI_SUGGESTED"
        assert accepted["value"] == (
            "Trang A" if action == "single" else "• Trang A\n• Trang B\n• Trang C"
        )
        assert len(
            accepted["acceptance"].get(
                "selected_suggestion_ids", [accepted["acceptance"]["suggestion_id"]]
            )
        ) == (3 if action == "multi" else 1)
    elif action == "reject":
        assert any(c.get("operation") == "reject_choices" for c in trace["persisted"]["changes"])
    else:
        assert trace["persisted"]["changes"] == []
    assert result.state["revision"] == trace["persisted"]["revision_after"]


async def test_noop_pending_skip_and_business_commit_failure_trace(
    client, test_db, mock_user, monkeypatch
):
    sid = await setup_draft(test_db, mock_user, monkeypatch)

    async def respond(messages, info):
        return ModelResponse(
            parts=[
                TextPart(
                    '{"facts":[{"field_id":"title","value":"Stable Title"},{"field_id":"audience","status":"SKIPPED"},{"field_id":"start_date","value":"1/1/2027"}]}'
                )
            ]
        )

    with draft_agent.override(model=FunctionModel(respond)):
        await send(test_db, mock_user, sid, key="first")
        first = await detail(client, sid)
        assert [
            c["outcome"]
            for c in next(e for e in first["events"] if e["event"] == "validation.completed")[
                "payload"
            ]["candidates"]
        ] == ["accepted", "accepted", "pending"]
        await send(test_db, mock_user, sid, key="again")
        second = await detail(client, sid)
        outcomes = next(e for e in second["events"] if e["event"] == "validation.completed")[
            "payload"
        ]["candidates"]
        assert outcomes[0]["outcome"] == "no_op" and outcomes[1]["outcome"] == "no_op"
    from app.db.repositories.project_drafts import ProjectDraftRepository

    original = ProjectDraftRepository.commit_conversation

    async def commit_failed(self, *a, **kw):
        async def fail():
            raise RuntimeError("synthetic DB commit failure")

        with patch.object(self.db, "commit", fail):
            return await original(self, *a, **kw)

    async def update(messages, info):
        return ModelResponse(
            parts=[TextPart('{"facts":[{"field_id":"title","value":"Should Not Commit"}]}')]
        )

    with (
        patch.object(ProjectDraftRepository, "commit_conversation", commit_failed),
        draft_agent.override(model=FunctionModel(update)),
        pytest.raises(RuntimeError),
    ):
        await send(test_db, mock_user, sid, key="failed")
    failed = await detail(client, sid)
    assert failed["status"] == "failed" and failed["persisted"]["status"] == "not_committed"
    assert any(e["event"] == "draft.commit_failed" for e in failed["events"])
    assert not any(e["event"] in {"state.committed", "final.returned"} for e in failed["events"])
    assert (await ProjectDraftService(test_db, mock_user).get_state(sid)).slots[
        "title"
    ].value == "Stable Title"


async def test_guard_precedes_content_read_and_production_capture_is_off(
    client, test_db, mock_user, monkeypatch
):
    from app.features.project_drafts import trace as tracing

    sid = await setup_draft(test_db, mock_user, monkeypatch)
    with patch.object(tracing, "owned_runs", side_effect=AssertionError("read before owner guard")):
        for path in ("/ai/dev/uc5-traces", "/ai/dev/uc5-traces/unknown"):
            res = await client.get(
                path, params={"sessionId": sid}, headers={"X-User-Id": "foreign"}
            )
            assert res.status_code == 404
            res = await client.get(
                path,
                params={"sessionId": sid},
                headers={"X-User-Id": mock_user.user_id, "X-User-Role": "ROLE_ADMIN"},
            )
            assert res.status_code == 403
    monkeypatch.setattr(get_settings(), "APP_ENV", "production")

    async def response(messages, info):
        return ModelResponse(parts=[TextPart('{"mode":"progress"}')])

    with draft_agent.override(model=FunctionModel(response)):
        await send(test_db, mock_user, sid)
    assert tracing.owned_runs(mock_user.user_id, sid) == []
    for path in ("/ai/dev/uc5-traces", "/ai/dev/uc5-traces/unknown"):
        assert (await client.get(path, params={"sessionId": sid})).status_code == 404


async def test_unknown_usage_and_cas_conflict_are_not_fabricated_success(
    client, test_db, mock_user, monkeypatch
):
    from pydantic_ai.usage import RequestUsage

    from app.db.repositories.project_drafts import ProjectDraftRepository
    from app.features.project_drafts.schemas import FactCandidate

    sid = await setup_draft(test_db, mock_user, monkeypatch)

    class Unmeasured(FunctionModel):
        async def request(self, *a, **kw):
            result = await super().request(*a, **kw)
            result.usage = RequestUsage()
            return result

    async def response(messages, info):
        return ModelResponse(
            parts=[TextPart('{"facts":[{"field_id":"title","value":"Planned Title"}]}')]
        )

    original = ProjectDraftRepository.commit_conversation

    async def race(self, before, state, changes, *a, **kw):
        await ProjectDraftService(test_db, mock_user).apply(
            sid,
            before.revision,
            [FactCandidate(field_id="title", value="Concurrent", raw_text="Concurrent")],
            client_message_id="other",
            input_digest="f" * 64,
        )
        return await original(self, before, state, changes, *a, **kw)

    with (
        draft_agent.override(model=Unmeasured(response)),
        patch.object(ProjectDraftRepository, "commit_conversation", race),
        pytest.raises(AppError) as exc,
    ):
        await send(test_db, mock_user, sid)
    assert exc.value.status_code == 409
    trace = await detail(client, sid)
    attempt = next(e for e in trace["events"] if e["event"] == "model.request.completed")
    assert attempt["payload"]["usage"] is None and attempt["payload"]["usage_known"] is False
    assert trace["status"] == "failed" and not any(
        e["event"] == "state.committed" for e in trace["events"]
    )
    assert (await ProjectDraftService(test_db, mock_user).get_state(sid)).slots[
        "title"
    ].value == "Concurrent"
