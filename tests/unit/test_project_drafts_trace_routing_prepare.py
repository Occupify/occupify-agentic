"""F1: real routing preparation failures retain owned trace without remapping errors."""

import json
import uuid
from collections import OrderedDict
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_recent_logs
from app.core.security import CurrentUser
from app.db.models import ChatMessage, ChatSession, ProjectDraft, ProjectDraftTurnReceipt
from app.db.repositories.chat import ChatRepository
from app.features.chat import service as chat_module
from app.features.chat.service import ChatService
from app.features.project_drafts import trace as tracing


async def eligible(db, user, monkeypatch):
    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    sid = str(uuid.uuid4())
    db.add(ChatSession(id=sid, user_id=user.user_id, title="Synthetic", uc5_generation=2))
    await db.commit()
    await ChatRepository(db).save_turn(
        sid, user.user_id, "Synthetic prior input", "Synthetic prior reply", [], []
    )
    return sid


def preparation_fault(monkeypatch, boundary, error):
    classifier = AsyncMock(side_effect=AssertionError("Preparation must not call classifier"))
    monkeypatch.setattr(chat_module, "classify_intent", classifier)
    if boundary == "history":
        history = AsyncMock(side_effect=error)
        monkeypatch.setattr(ChatRepository, "get_recent_messages", history)
    else:
        original = chat_module.clean

        def fail_at_source(text, *, source, **kwargs):
            if source == ("routing history" if boundary == "clean_history" else "routing message"):
                raise error
            return original(text, source=source, **kwargs)

        monkeypatch.setattr(chat_module, "clean", fail_at_source)
    return classifier


async def read_failed_trace(client, sid, error):
    response = await client.get("/ai/dev/uc5-traces", params={"sessionId": sid})
    assert response.status_code == 200
    runs = response.json()["data"]["runs"]
    assert len(runs) == 1, "Owned routing preparation run must remain discoverable"
    run_id = runs[0]["run_id"]
    response = await client.get(f"/ai/dev/uc5-traces/{run_id}", params={"sessionId": sid})
    assert response.status_code == 200
    trace = response.json()["data"]
    assert trace["status"] == "failed" and trace["capture_status"] == "complete"
    events = trace["events"]
    assert [e["event"] for e in events] == [
        "input.received",
        "routing.started",
        "routing.failed",
        "run.failed",
    ]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert all(e["run_id"] == run_id and e["session_id"] == sid for e in events)
    for event in events[-2:]:
        assert event["payload"]["phase"] == "routing_prepare"
        assert event["payload"]["error_type"] == type(error).__name__
    assert events[-1]["duration_ms"] >= 0
    assert trace["draft_id"] is None and trace["receipt_id"] is None
    assert trace["persisted"]["status"] == "not_committed"
    public = get_recent_logs(1000, session_id=sid)
    assert any(e.get("run_id") == run_id for e in public)
    assert "PRIVATE_PREP_INPUT" not in json.dumps(public)
    return trace


async def counts(db):
    return [
        await db.scalar(select(func.count()).select_from(model))
        for model in (ChatMessage, ProjectDraft, ProjectDraftTurnReceipt)
    ]


@pytest.mark.parametrize("env", ["local", "test"])
@pytest.mark.parametrize("boundary", ["history", "clean_history", "clean_input"])
@pytest.mark.parametrize("typed", [False, True])
async def test_preparation_failure_keeps_original_exception_and_owned_trace(
    client, test_db, mock_user, monkeypatch, env, boundary, typed
):
    monkeypatch.setattr(get_settings(), "APP_ENV", env)
    sid = await eligible(test_db, mock_user, monkeypatch)
    before = await counts(test_db)
    error = (
        AppError(422, "Synthetic preparation issue", "SYNTHETIC_PREP")
        if typed
        else RuntimeError("Synthetic preparation error")
    )
    classifier = preparation_fault(monkeypatch, boundary, error)
    with pytest.raises(type(error)) as caught:
        await ChatService(test_db)._route_turn(mock_user, sid, "PRIVATE_PREP_INPUT", [])
    assert caught.value is error  # No conversion to the classifier's 502 error.
    if typed:
        assert caught.value.status_code == 422 and caught.value.error_code == "SYNTHETIC_PREP"
    classifier.assert_not_awaited()
    trace = await read_failed_trace(client, sid, error)
    assert trace["events"][0]["payload"]["received"] == "PRIVATE_PREP_INPUT"
    assert await counts(test_db) == before
    row = await test_db.get(ChatSession, sid, populate_existing=True)
    assert row.uc5_binding is None and row.uc5_generation == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("boundary", ["history", "clean_history", "clean_input"])
async def test_http_sse_preparation_error_status_and_response_are_unchanged(
    client, test_db, mock_user, monkeypatch, stream, boundary
):
    sid = await eligible(test_db, mock_user, monkeypatch)
    error = AppError(422, "Synthetic preparation issue", "SYNTHETIC_PREP")
    classifier = preparation_fault(monkeypatch, boundary, error)
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": sid, "message": "PRIVATE_PREP_INPUT"},
    )
    if stream:
        assert response.status_code == 200
        errors = [
            json.loads(block.split("data: ", 1)[1])
            for block in response.text.split("\n\n")
            if block.startswith("event: error")
        ]
        assert errors == [{"errorCode": error.error_code, "message": error.message}]
        assert "event: delta" not in response.text
    else:
        assert response.status_code == 422
        body = response.json()
        assert body["errorCode"] == error.error_code and body["message"] == error.message
    classifier.assert_not_awaited()
    await read_failed_trace(client, sid, error)


async def test_denied_owner_never_reads_preparation_or_creates_content_trace(
    test_db, mock_user, monkeypatch
):
    sid = await eligible(test_db, mock_user, monkeypatch)
    history = AsyncMock(side_effect=AssertionError("Foreign content read"))
    monkeypatch.setattr(ChatRepository, "get_recent_messages", history)
    created = []
    original = chat_module.new_trace

    def track(*args):
        created.append(args)
        return original(*args)

    monkeypatch.setattr(chat_module, "new_trace", track)
    with pytest.raises(AppError) as caught:
        await ChatService(test_db)._route_turn(
            CurrentUser(user_id="foreign"), sid, "PRIVATE_PREP_INPUT", []
        )
    assert caught.value.status_code == 404
    history.assert_not_awaited()
    assert created == [] and tracing.owned_runs(mock_user.user_id, sid) == []
    assert not get_recent_logs(1000, session_id=sid)


@pytest.mark.parametrize("fault", ["publish", "store", "sanitize"])
async def test_capture_fault_cannot_mask_original_preparation_error(
    test_db, mock_user, monkeypatch, fault
):
    sid = await eligible(test_db, mock_user, monkeypatch)
    error = AppError(409, "Original preparation error", "ORIGINAL_PREP")
    expected_response = error.to_dict()
    classifier = preparation_fault(monkeypatch, "history", error)
    created = []
    original = chat_module.new_trace

    def track(*args):
        trace = original(*args)
        created.append(trace)
        return trace

    monkeypatch.setattr(chat_module, "new_trace", track)
    if fault == "store":

        class BrokenStore(OrderedDict):
            def __setitem__(self, *args):
                raise RuntimeError("Synthetic trace store failure")

        monkeypatch.setattr(tracing, "_runs", BrokenStore())
    else:

        def broken(*args, **kwargs):
            raise RuntimeError("Synthetic trace capture failure")

        monkeypatch.setattr(
            tracing.ExecutionTrace if fault == "publish" else tracing,
            "publish" if fault == "publish" else "sanitize",
            broken,
        )
    with pytest.raises(AppError) as caught:
        await ChatService(test_db)._route_turn(mock_user, sid, "PRIVATE_PREP_INPUT", [])
    assert caught.value is error and caught.value.to_dict() == expected_response
    classifier.assert_not_awaited()
    assert len(created) == 1 and created[0].status == "failed"
    assert created[0].capture_status == "partial"
    public = get_recent_logs(1000, session_id=sid)
    assert any(
        e["event"] == "uc5_v2.trace.capture_failed" and e.get("capture_status") == "partial"
        for e in public
    )
    assert "PRIVATE_PREP_INPUT" not in json.dumps(public)
