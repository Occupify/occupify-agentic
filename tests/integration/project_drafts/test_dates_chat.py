"""Actual V2 HTTP/SSE, receipts and synthetic DB with provider boundary scripted."""

import json
from datetime import datetime

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from app.db.models import ChatMessage, ProjectDraft, ProjectDraftTurnReceipt
from app.features.project_drafts.dates import DatePolicy

MESSAGE = "Dự án sẽ diễn ra trong giai đoạn từ 1/1/2027 - 1/3/2027. Hạn bàn giao cho tôi phải là 5 ngày sau ngày kết thúc dự án."
FACTS = [
    {"field_id": "start_date", "quote": "1/1/2027 - 1/3/2027"},
    {"field_id": "end_date", "quote": "1/1/2027 - 1/3/2027"},
    {"field_id": "due_date", "quote": "5 ngày sau ngày kết thúc dự án"},
]


@pytest.fixture
def dates_boundary(monkeypatch):
    from app.core.config import get_settings
    from app.features.chat.intent_router import IntentDecision, RoutingResult

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    instant = [datetime.fromisoformat("2026-11-28T17:30:00+00:00")]
    monkeypatch.setattr(
        "app.features.project_drafts.orchestrator.DatePolicy",
        lambda: DatePolicy(clock=lambda: instant[0]),
    )

    async def route(*args, **kwargs):
        return RoutingResult(IntentDecision(intent="uc5"))

    monkeypatch.setattr("app.features.chat.service.classify_intent", route)
    return instant


def model_fixture(calls):
    async def response(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart(json.dumps({"facts": FACTS}))])

    return FunctionModel(response)


def payload(response, stream):
    if stream:
        events = [
            (block.splitlines()[0][7:], json.loads(block.split("data: ", 1)[1]))
            for block in response.text.split("\n\n")
            if block.startswith("event: ")
        ]
        assert [name for name, _ in events] == ["meta", "delta", "done"]
        return {
            "sessionId": events[0][1]["sessionId"],
            "messageId": events[0][1]["messageId"],
            "reply": events[1][1]["text"],
            "state": events[2][1]["state"],
        }
    return response.json()["data"]


@pytest.mark.parametrize("stream", [False, True])
async def test_manual_range_dates_persist_before_delivery_and_replay_without_model(
    client,
    test_db,
    dates_boundary,
    stream,
):
    from app.features.project_drafts.agent import draft_agent

    calls = []
    with draft_agent.override(model=model_fixture(calls)):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"message": MESSAGE, "clientMessageId": "date-turn"},
        )
        assert response.status_code == 200
        data = payload(response, stream)
        slots = data["state"]["slots"]
        assert slots["start_date"]["status"] == "UNSET" and slots["start_date"]["value"] is None
        assert slots["start_date"]["pending_date"]["day"] == "2027-01-01"
        assert slots["end_date"]["pending_date"]["day"] == "2027-03-01"
        assert slots["due_date"]["value"] == "2027-03-06"
        assert "chưa có giờ" in data["reply"] and "DATE_POLICY_UNAVAILABLE" not in data["reply"]
        row = await test_db.scalar(select(ProjectDraft))
        assert row.state == data["state"]
        receipt = await test_db.scalar(
            select(ProjectDraftTurnReceipt).where(
                ProjectDraftTurnReceipt.message_id == data["messageId"]
            )
        )
        assert (
            receipt.execution_status == "DELIVERED"
            and "pending_reply" not in receipt.outcome_metadata
        )
        dates_boundary[0] = datetime.fromisoformat("2027-03-07T12:00:00+00:00")
        # Past-at-replay deadline remains historical evidence; no auto-reapply.
        retry = await client.post(
            "/ai/chat/messages",
            data={
                "sessionId": data["sessionId"],
                "message": MESSAGE,
                "clientMessageId": "date-turn",
            },
        )
        assert retry.status_code == 200 and retry.json()["data"]["messageId"] == data["messageId"]
        assert len(calls) == 1
        assert len((await test_db.scalars(select(ChatMessage))).all()) == 2
        conflict = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={
                "sessionId": data["sessionId"],
                "message": "1/4/2027",
                "clientMessageId": "date-turn",
            },
        )
        assert conflict.status_code == (200 if stream else 409)
        assert "UC5_V2_CONFLICT" in conflict.text and "event: delta" not in conflict.text
        foreign = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            headers={"X-User-Id": "foreign"},
            data={"sessionId": data["sessionId"], "message": MESSAGE},
        )
        assert foreign.status_code == (200 if stream else 404)
        assert "2027-03-06" not in foreign.text and len(calls) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_date_partial_commit_survives_chat_save_failure_without_success_delta(
    client,
    test_db,
    dates_boundary,
    monkeypatch,
    stream,
):
    from app.db.repositories.chat import ChatRepository
    from app.features.project_drafts.agent import draft_agent

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic save failure")

    calls = []
    with draft_agent.override(model=model_fixture(calls)):
        with monkeypatch.context() as patch:
            patch.setattr(ChatRepository, "save_turn", fail)
            response = await client.post(
                f"/ai/chat/messages?stream={str(stream).lower()}",
                data={"message": MESSAGE, "clientMessageId": "save-retry"},
            )
        assert response.status_code == (200 if stream else 500)
        assert "UC5_V2_DELIVERY_FAILED" in response.text
        assert "event: delta" not in response.text and "event: done" not in response.text
        draft = await test_db.scalar(select(ProjectDraft))
        assert draft.state["slots"]["due_date"]["value"] == "2027-03-06"
        retry = await client.post(
            "/ai/chat/messages",
            data={
                "sessionId": draft.session_id,
                "message": MESSAGE,
                "clientMessageId": "save-retry",
            },
        )
        assert retry.status_code == 200 and len(calls) == 1
        receipt = await test_db.scalar(
            select(ProjectDraftTurnReceipt).where(
                ProjectDraftTurnReceipt.message_id == retry.json()["data"]["messageId"]
            )
        )
        assert receipt.execution_status == "DELIVERED"


async def test_end_day_edit_invalidates_derived_due_and_explicit_relation_reapplies(
    client,
    test_db,
    dates_boundary,
):
    from app.features.project_drafts.agent import draft_agent

    calls = []
    outputs = [
        FACTS,
        [{"field_id": "end_date", "quote": "2/3/2027 lúc 15:00"}],
        [{"field_id": "due_date", "quote": "5 ngày sau ngày kết thúc"}],
        [{"field_id": "due_date", "status": "SKIPPED"}],
    ]

    async def response(messages, info):
        calls.append(messages)
        return ModelResponse(parts=[TextPart(json.dumps({"facts": outputs[len(calls) - 1]}))])

    with draft_agent.override(model=FunctionModel(response)):
        first = await client.post(
            "/ai/chat/messages", data={"message": MESSAGE, "clientMessageId": "first"}
        )
        assert first.status_code == 200
        sid = first.json()["data"]["sessionId"]
        edit = await client.post(
            "/ai/chat/messages",
            data={
                "sessionId": sid,
                "message": "Ngày kết thúc 2/3/2027 lúc 15:00",
                "clientMessageId": "edit",
            },
        )
        assert edit.status_code == 200
        due = edit.json()["data"]["state"]["slots"]["due_date"]
        assert due["value"] is None and due["pending_date"]["reason"] == "DATE_ANCHOR_CHANGED"
        assert "áp dụng lại" in edit.json()["data"]["reply"]
        again = await client.post(
            "/ai/chat/messages",
            data={
                "sessionId": sid,
                "message": "Hạn bàn giao 5 ngày sau ngày kết thúc",
                "clientMessageId": "again",
            },
        )
        assert again.status_code == 200
        due = again.json()["data"]["state"]["slots"]["due_date"]
        assert due["value"] == "2027-03-07" and due["date_relation"]["anchor_day"] == "2027-03-02"
        assert (
            due["source"]["receipt_id"]
            != first.json()["data"]["state"]["slots"]["due_date"]["source"]["receipt_id"]
        )
        skipped = await client.post(
            "/ai/chat/messages",
            data={"sessionId": sid, "message": "Bỏ qua hạn dự kiến", "clientMessageId": "skip"},
        )
        assert skipped.status_code == 200
        assert skipped.json()["data"]["state"]["slots"]["due_date"]["status"] == "SKIPPED"
        assert len(calls) == 4
        stored = await test_db.scalar(select(ProjectDraft))
        assert stored.state["slots"]["due_date"]["date_relation"] is None
