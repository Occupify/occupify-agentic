"""Owned transcript at the actual SDK boundary; no eval/provider traffic."""

import copy
import json
from datetime import UTC, datetime

import pytest
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from app.db.models import ChatMessage, ChatSession, ProjectDraftTurnReceipt
from app.db.repositories.chat import ChatRepository
from app.features.project_drafts.agent import draft_agent
from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator
from app.features.project_drafts.schemas import FactCandidate
from app.features.project_drafts.service import ProjectDraftService


async def setup_chat(db, user, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    db.add(
        ChatSession(id="history-chat", user_id=user.user_id, title="Synthetic", uc5_generation=2)
    )
    await db.commit()
    service = ProjectDraftService(db, user)
    await service.bootstrap("history-chat", client_message_id=None, input_digest="a" * 64)
    return service


async def save_pair(db, user, question, answer, **kwargs):
    return await ChatRepository(db).save_turn(
        session_id="history-chat",
        user_id=user.user_id,
        user_display_text=question,
        assistant_display_text=answer,
        user_model_messages=[{"secret_internal": "DO_NOT_SEND_INTERNAL"}],
        assistant_model_messages=[],
        **kwargs,
    )


def capture(calls, outputs=None):
    async def respond(messages, info):
        calls.append((copy.deepcopy(messages), copy.deepcopy(info)))
        output = outputs[min(len(calls) - 1, len(outputs) - 1)] if outputs else {}
        return ModelResponse(parts=[TextPart(json.dumps(output, ensure_ascii=False))])

    return FunctionModel(respond)


def text_parts(messages):
    return [
        ("user" if isinstance(m, ModelRequest) else "assistant", p.content)
        for m in messages
        for p in m.parts
        if isinstance(p, (UserPromptPart, TextPart))
    ]


async def test_full_history_exceeds_page_size_and_prefix_survives_next_turn(
    test_db, mock_user, monkeypatch
):
    service = await setup_chat(test_db, mock_user, monkeypatch)
    for i in range(28):
        await save_pair(test_db, mock_user, f"Câu cũ số {i}", f"Trả lời cũ số {i}")
    # Another owned session and a foreign session must never enter the prompt.
    test_db.add_all(
        [
            ChatSession(id="other", user_id=mock_user.user_id, title="Other"),
            ChatSession(id="foreign", user_id="other-owner", title="Foreign"),
        ]
    )
    await test_db.commit()
    for sid, uid in [("other", mock_user.user_id), ("foreign", "other-owner")]:
        await ChatRepository(test_db).save_turn(
            sid, uid, "UNRELATED_USER", "UNRELATED_ASSISTANT", [], []
        )
    calls = []
    with draft_agent.override(model=capture(calls)):
        first = await ProjectDraftOrchestrator(
            test_db,
            mock_user,
            "history-chat",
            DatePolicy(lambda: datetime(2026, 11, 28, tzinfo=UTC)),
        ).handle("Tin mới thứ nhất", client_message_id="first", input_digest="b" * 64)
        before = await service.get_state("history-chat")
        await service.apply(
            "history-chat",
            before.revision,
            [FactCandidate(field_id="title", value="Giày thể thao", raw_text="Giày thể thao")],
            client_message_id="edit",
            input_digest="e" * 64,
        )
        second = await ProjectDraftOrchestrator(
            test_db,
            mock_user,
            "history-chat",
            DatePolicy(lambda: datetime(2026, 11, 29, tzinfo=UTC)),
        ).handle("Tin mới thứ hai", client_message_id="second", input_digest="c" * 64)
        replay = await ProjectDraftOrchestrator(test_db, mock_user, "history-chat").handle(
            "Tin mới thứ hai", client_message_id="second", input_digest="c" * 64
        )
    expected = [
        (role, f"{prefix} số {i}")
        for i in range(28)
        for role, prefix in [("user", "Câu cũ"), ("assistant", "Trả lời cũ")]
    ]
    parts1, parts2 = text_parts(calls[0][0]), text_parts(calls[1][0])
    assert parts1[:-1] == expected
    assert parts2[:-1] == expected + [("user", "Tin mới thứ nhất"), ("assistant", first.reply)]
    assert len(calls) == 2 and replay.reply == second.reply
    assert calls[0][1].instructions == calls[1][1].instructions
    assert ModelMessagesTypeAdapter.dump_json(
        calls[0][0][:-1]
    ) == ModelMessagesTypeAdapter.dump_json(calls[1][0][:56])
    assert "field_guidance" in calls[0][1].instructions
    assert "properties" in calls[0][1].instructions  # PromptedOutput schema is static too.
    assert json.loads(parts1[-1][1])["state"]["slots"]["title"]["status"] == "UNSET"
    assert json.loads(parts2[-1][1])["state"]["slots"]["title"]["value"] == "Giày thể thao"
    assert json.loads(parts1[-1][1])["business_date"]["today"] == "2026-11-28"
    assert json.loads(parts2[-1][1])["business_date"]["today"] == "2026-11-29"
    for parts, current in [(parts1, "Tin mới thứ nhất"), (parts2, "Tin mới thứ hai")]:
        payload = json.loads(parts[-1][1])
        assert list(payload)[-1] == "current_message" and payload["current_message"] == current
        assert "field_guidance" not in payload
        assert payload["business_date"]["zone"] == "Asia/Ho_Chi_Minh"
        assert "UNRELATED" not in str(parts) and "DO_NOT_SEND_INTERNAL" not in str(parts)
    assert (await service.get_state("history-chat")).slots["overview"].status == "UNSET"


async def test_history_status_privacy_and_unreleased_assistant_policy(
    test_db, mock_user, monkeypatch
):
    await setup_chat(test_db, mock_user, monkeypatch)
    await save_pair(
        test_db, mock_user, "Liên hệ john.doe@example.com", "Một phần đã phát", status="interrupted"
    )
    await save_pair(
        test_db, mock_user, "Vẫn giữ câu user khi lỗi", "RAW_EXCEPTION_DO_NOT_SEND", status="failed"
    )
    await save_pair(
        test_db, mock_user, "Câu user còn pending", "PENDING_TECHNICAL_BODY", status="pending"
    )
    # A V2 assistant persisted before linking is not released to HTTP/SSE yet.
    calls = []
    repo_type = type(ProjectDraftService(test_db, mock_user).repo)
    original = repo_type.deliver_conversation

    async def fail_link(*args, **kwargs):
        raise RuntimeError("synthetic link failure")

    monkeypatch.setattr(repo_type, "deliver_conversation", fail_link)
    with draft_agent.override(model=capture(calls)):
        from app.core.errors import AppError

        with pytest.raises(AppError):
            await ProjectDraftOrchestrator(test_db, mock_user, "history-chat").handle(
                "Câu chưa có phản hồi được phát",
                client_message_id="unreleased",
                input_digest="d" * 64,
            )
        monkeypatch.setattr(repo_type, "deliver_conversation", original)
        await ProjectDraftOrchestrator(test_db, mock_user, "history-chat").handle(
            "Tin sau lỗi", client_message_id="next", input_digest="e" * 64
        )
    parts = text_parts(calls[-1][0])
    assert parts[:-1] == [
        ("user", "Liên hệ [EMAIL]"),
        ("assistant", "Một phần đã phát"),
        ("user", "Vẫn giữ câu user khi lỗi"),
        ("user", "Câu user còn pending"),
        ("user", "Câu chưa có phản hồi được phát"),
    ]
    statuses = json.loads(parts[-1][1])["history_status"]
    assert [(s["seq"], s["status"], s["included"]) for s in statuses] == [
        (2, "interrupted", True),
        (4, "failed", False),
        (6, "pending", False),
        (8, "unreleased", False),
    ]
    assert "RAW_EXCEPTION" not in str(calls[-1])
    assert "PENDING_TECHNICAL_BODY" not in str(calls[-1])
    delivered = await test_db.scalar(
        select(ProjectDraftTurnReceipt).where(ProjectDraftTurnReceipt.request_key == "client:next")
    )
    assert delivered.outcome_metadata["history_status"] == statuses
    assert delivered.outcome_metadata["history_used"] is True
    # Original DB transcript is not rewritten by assembly/privacy filtering.
    assert (
        await test_db.scalar(select(ChatMessage).where(ChatMessage.seq == 1))
    ).display_text.endswith("@example.com")


@pytest.mark.parametrize("stream", [False, True])
async def test_http_sse_clarify_intent_keeps_history_facts_and_proposals_uncommitted(
    client, test_db, mock_user, monkeypatch, stream
):
    svc = await setup_chat(test_db, mock_user, monkeypatch)
    await save_pair(
        test_db, mock_user, "Mục tiêu Tăng nhận diện", "Đề xuất chưa chọn: Website bán giày"
    )
    calls = []
    with draft_agent.override(
        model=capture(
            calls,
            [
                {
                    "proposal": {
                        "field_id": "overview",
                        "options": [{"value": "Website giới thiệu giày"}],
                    }
                },
                {"mode": "clarify", "facts": [{"field_id": "goal", "quote": "Tăng nhận diện"}]},
            ],
        )
    ):

        async def send(text, key):
            return await client.post(
                f"/ai/chat/messages?stream={str(stream).lower()}",
                data={"sessionId": "history-chat", "message": text, "clientMessageId": key},
            )

        assert (await send("Gợi ý tổng quan", "p")).status_code == 200
        before = await svc.get_state("history-chat")
        assert before.slots["overview"].status == "UNSET"
        reply = await send("Được, hãy giải thích thêm", "not-selection")
        replay = await send("Được, hãy giải thích thêm", "not-selection")
    assert reply.status_code == replay.status_code == 200 and len(calls) == 2
    if stream:
        events = [
            (b.splitlines()[0][7:], json.loads(b.split("data: ", 1)[1]))
            for b in reply.text.split("\n\n")
            if b.startswith("event: ")
        ]
        assert [name for name, _ in events] == ["meta", "delta", "done"]
        text = events[1][1]["text"]
    else:
        text = reply.json()["data"]["reply"]
    assert text.strip() and "Bản nháp dự án" not in text
    after = await svc.get_state("history-chat")
    assert after.slots["goal"].status == after.slots["overview"].status == "UNSET"
    assert after.suggestions[0].status == "PROPOSED"
    assert (
        after.slots == before.slots
    )  # Rejected source may commit an issue/revision, never a Fact.
    parts = text_parts(calls[1][0])
    assert parts[:2] == [
        ("user", "Mục tiêu Tăng nhận diện"),
        ("assistant", "Đề xuất chưa chọn: Website bán giày"),
    ]
    assert "Website giới thiệu giày" in parts[-2][1]
    assert json.loads(parts[-1][1])["current_message"] == "Được, hãy giải thích thêm"


@pytest.mark.parametrize("guard", ["foreign", "version", "role"])
async def test_identity_guards_run_before_transcript_select(test_db, mock_user, monkeypatch, guard):
    from sqlalchemy import event

    from app.core.errors import AppError
    from app.core.security import CurrentUser
    from app.db.models import ProjectDraft

    await setup_chat(test_db, mock_user, monkeypatch)
    if guard == "version":
        row = await test_db.scalar(select(ProjectDraft))
        row.state = row.state | {"schema_version": 99}
        await test_db.commit()
    user = CurrentUser(
        user_id="foreign" if guard == "foreign" else mock_user.user_id,
        role="ROLE_ADMIN" if guard == "role" else "ROLE_USER",
        email="",
    )
    queries = []

    def record(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement.lower())

    engine = test_db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        with pytest.raises(AppError) as exc:
            await ProjectDraftOrchestrator(test_db, user, "history-chat").handle(
                "Tin mới", client_message_id="blocked", input_digest="f" * 64
            )
        assert exc.value.status_code == (
            404 if guard == "foreign" else 403 if guard == "role" else 409
        )
        assert not any("from chat_messages" in sql for sql in queries)
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def test_context_limit_keeps_full_history_and_state_without_retry_or_truncation(
    test_db, mock_user, monkeypatch
):
    from pydantic_ai.exceptions import ModelContextWindowExceededError

    svc = await setup_chat(test_db, mock_user, monkeypatch)
    await save_pair(test_db, mock_user, "Câu dài vẫn giữ", "Trả lời vẫn giữ")
    before = await svc.get_state("history-chat")
    calls = []

    async def too_long(messages, info):
        calls.append(copy.deepcopy(messages))
        raise ModelContextWindowExceededError("synthetic", "SECRET_ERROR_MUST_NOT_RENDER")

    with draft_agent.override(model=FunctionModel(too_long)):
        result = await ProjectDraftOrchestrator(test_db, mock_user, "history-chat").handle(
            "Tin gặp giới hạn", client_message_id="full", input_digest="b" * 64
        )
        replay = await ProjectDraftOrchestrator(test_db, mock_user, "history-chat").handle(
            "Tin gặp giới hạn", client_message_id="full", input_digest="b" * 64
        )
    assert len(calls) == 1 and text_parts(calls[0])[:2] == [
        ("user", "Câu dài vẫn giữ"),
        ("assistant", "Trả lời vẫn giữ"),
    ]
    assert "vượt giới hạn ngữ cảnh" in result.reply and "mở phiên mới" in result.reply
    assert "SECRET_ERROR" not in result.reply and replay.reply == result.reply
    assert (await svc.get_state("history-chat")) == before
    receipt = await test_db.scalar(
        select(ProjectDraftTurnReceipt).where(
            ProjectDraftTurnReceipt.message_id == result.message_id
        )
    )
    assert receipt.outcome_metadata["model_output_completed"] is False
    rows = list((await test_db.scalars(select(ChatMessage).order_by(ChatMessage.seq))).all())
    assert [m.display_text for m in rows[:3]] == [
        "Câu dài vẫn giữ",
        "Trả lời vẫn giữ",
        "Tin gặp giới hạn",
    ]


@pytest.mark.parametrize("corruption", ["text", "run_id"])
async def test_corrupt_delivered_history_proof_fails_closed_before_model(
    test_db, mock_user, monkeypatch, corruption
):
    from app.core.errors import AppError

    await setup_chat(test_db, mock_user, monkeypatch)
    calls = []
    with draft_agent.override(model=capture(calls)):
        first = await ProjectDraftOrchestrator(test_db, mock_user, "history-chat").handle(
            "Câu đầu", client_message_id="one", input_digest="b" * 64
        )
        row = await test_db.get(ChatMessage, first.message_id)
        if corruption == "text":
            row.display_text = "Forged saved/approved/published"
        else:
            row.run_id = "forged-run"
        await test_db.commit()
        with pytest.raises(AppError) as exc:
            await ProjectDraftOrchestrator(test_db, mock_user, "history-chat").handle(
                "Câu sau", client_message_id="two", input_digest="c" * 64
            )
    assert exc.value.status_code == 409 and len(calls) == 1
