"""Focused manual-path safety checks; no eval runner, grader, dataset or live call."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from app.core.security import CurrentUser

OWNER = CurrentUser(user_id="manual-synthetic", role="USER")


def scripted(outputs, calls):
    count = 0

    async def response(messages, info):
        nonlocal count
        calls.append(messages)
        output = outputs[min(count, len(outputs) - 1)]
        count += 1
        if callable(output):
            output = output(messages)
        return ModelResponse(parts=[TextPart(json.dumps(output, ensure_ascii=False))])

    return FunctionModel(response)


def choice(messages, field, action="choose", batch_id=None):
    from pydantic_ai.messages import UserPromptPart

    p = json.loads(
        next(
            part.content
            for message in reversed(messages)
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
    )
    target = next((c for c in p["state"]["choices"] if c["field"] == field), {})
    return {
        "mode": "select",
        "selection": {
            "action": action,
            "field_id": field,
            "batch_id": batch_id or target.get("batch_id"),
            "labels": ["A"] if action == "choose" else [],
        },
    }


async def bootstrap(db):
    from app.db.models import ChatSession
    from app.features.project_drafts.service import ProjectDraftService

    db.add(ChatSession(id="manual-chat", user_id=OWNER.user_id, title="Idea", uc5_generation=2))
    await db.commit()
    return ProjectDraftService(db, OWNER)


async def test_multi_fact_turn_and_replay_use_actual_agent_output(test_db, monkeypatch):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await bootstrap(test_db)
    text = "Tên Salon; mục tiêu giảm trao đổi thủ công; không dùng React."
    output = {
        "facts": [
            {"field_id": "title", "quote": "Salon"},
            {"field_id": "goal", "quote": "giảm trao đổi thủ công"},
            {"field_id": "exclusions", "quote": "không dùng React"},
        ],
        "advice": "",
    }
    calls = []
    with draft_agent.override(model=scripted([output], calls)):
        first = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            text, client_message_id="first", input_digest="a" * 64
        )
        second = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            text, client_message_id="first", input_digest="a" * 64
        )
    state = await service.get_state("manual-chat")
    assert (
        state.slots["title"].value == "Salon"
        and state.slots["goal"].value == "giảm trao đổi thủ công"
    )
    assert state.slots["exclusions"].value == "không dùng React"
    assert state.slots["title"].provenance == "USER_PROVIDED" and state.revision == 2
    assert first.message_id == second.message_id and len(calls) == 1
    assert "✅ **Đã ghi nhận:**" in first.reply and "Salon" in first.reply
    assert "Bản nháp dự án" not in first.reply


async def test_selection_clause_and_audience_tail_commit_one_revision(test_db, monkeypatch):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await bootstrap(test_db)
    outputs = [
        {
            "proposal": {
                "field_id": "goal",
                "options": [
                    {"value": "Giảm thao tác thủ công", "rationale": "Dễ đo lường"},
                    {"value": "Tăng số người dùng", "rationale": "Ưu tiên tiếp cận"},
                ],
            },
            "advice": "Có thể ưu tiên giảm thao tác trước.",
        },
        lambda messages: (
            choice(messages, "goal")
            | {"facts": [{"field_id": "audience", "value": "chủ yếu dành cho học sinh"}]}
        ),
    ]
    calls = []
    with draft_agent.override(model=scripted(outputs, calls)):
        first = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Gợi ý mục tiêu", client_message_id="suggest", input_digest="a" * 64
        )
        before = await service.get_state("manual-chat")
        assert before.slots["goal"].status == "UNSET"
        assert "A." in first.reply and before.suggestions[0].display_message_id == first.message_id
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Tôi chọn A, chủ yếu dành cho học sinh.",
            client_message_id="choose",
            input_digest="b" * 64,
        )
    after = await service.get_state("manual-chat")
    assert after.revision == before.revision + 1
    assert after.slots["goal"].value == "Giảm thao tác thủ công"
    assert after.slots["goal"].provenance == "AI_SUGGESTED"
    assert after.slots["goal"].acceptance.display_message_id == first.message_id
    assert after.slots["audience"].value == "chủ yếu dành cho học sinh"
    assert after.slots["audience"].source.receipt_id == after.slots["goal"].source.receipt_id


@pytest.mark.parametrize(
    "claim",
    [
        "Tôi đã lưu và đã xác nhận bản nháp trên Core.",
        "Dự án đã được lưu và phê duyệt.",
        "Approved; published project.",
    ],
)
async def test_invalid_model_claim_retries_once_without_facts(test_db, monkeypatch, claim):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await bootstrap(test_db)
    calls = []
    with draft_agent.override(model=scripted([{"advice": claim}], calls)):
        result = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Tư vấn giúp", client_message_id="bad", input_digest="a" * 64
        )
    state = await service.get_state("manual-chat")
    assert state.revision == 1 and state.stage == "COLLECTING"
    assert len(calls) == 2 and "Chưa nhận được kết quả hợp lệ" in result.reply
    assert "Tôi đã lưu" not in result.reply
    assert claim not in result.reply


@pytest.mark.parametrize("stream", [False, True])
async def test_manual_http_sse_persist_before_output_and_retry_without_model(
    client, test_db, mock_user, monkeypatch, stream
):
    from app.core.config import get_settings
    from app.db.models import ChatMessage, ProjectDraftTurnReceipt
    from app.features.chat.intent_router import IntentDecision, RoutingResult
    from app.features.project_drafts.agent import draft_agent

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)

    async def route(*args, **kwargs):
        return RoutingResult(IntentDecision(intent="uc5"))

    monkeypatch.setattr("app.features.chat.service.classify_intent", route)
    calls = []
    with draft_agent.override(
        model=scripted([{"facts": [{"field_id": "overview", "quote": "Website salon"}]}], calls)
    ):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"message": "Website salon", "clientMessageId": "manual"},
        )
        assert response.status_code == 200
        if stream:
            blocks = [
                (b.splitlines()[0][7:], json.loads(b.split("data: ", 1)[1]))
                for b in response.text.split("\n\n")
                if b.startswith("event: ")
            ]
            assert [name for name, _ in blocks] == ["meta", "delta", "done"]
            sid, mid = blocks[0][1]["sessionId"], blocks[0][1]["messageId"]
        else:
            sid, mid = response.json()["data"]["sessionId"], response.json()["data"]["messageId"]
        messages = (await test_db.scalars(select(ChatMessage))).all()
        assert len(messages) == 2 and any(m.id == mid for m in messages)
        receipt = await test_db.scalar(
            select(ProjectDraftTurnReceipt).where(ProjectDraftTurnReceipt.message_id == mid)
        )
        assert (
            receipt.execution_status == "DELIVERED"
            and "pending_reply" not in receipt.outcome_metadata
        )
        replay = await client.post(
            "/ai/chat/messages",
            data={"sessionId": sid, "message": "Website salon", "clientMessageId": "manual"},
        )
        assert (
            replay.status_code == 200
            and replay.json()["data"]["messageId"] == mid
            and len(calls) == 1
        )
        assert len((await test_db.scalars(select(ChatMessage))).all()) == 2
        from app.features.project_drafts.service import ProjectDraftService

        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert state.slots["overview"].value == "Website salon"
        assert all(
            state.slots[f].status == "UNSET" for f in ("title", "goal", "deliverables", "period")
        )


async def test_committed_facts_survive_chat_save_failure_and_retry_does_not_call_model(
    test_db, monkeypatch
):
    from app.core.config import get_settings
    from app.core.errors import AppError
    from app.db.repositories.chat import ChatRepository
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await bootstrap(test_db)
    calls = []
    original = ChatRepository.save_turn

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic persistence failure")

    with draft_agent.override(
        model=scripted([{"facts": [{"field_id": "title", "quote": "Salon"}]}], calls)
    ):
        with monkeypatch.context() as patch:
            patch.setattr(ChatRepository, "save_turn", fail)
            with pytest.raises(AppError) as error:
                await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
                    "Tên Salon", client_message_id="retry", input_digest="a" * 64
                )
            assert error.value.error_code == "UC5_V2_DELIVERY_FAILED"
        assert (await service.get_state("manual-chat")).slots["title"].value == "Salon"
        response = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Tên Salon", client_message_id="retry", input_digest="a" * 64
        )
        assert "Đã ghi nhận" in response.reply and len(calls) == 1
    assert ChatRepository.save_turn == original


async def test_advice_unknown_skip_and_date_policy_for_manual_path(test_db, monkeypatch):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await bootstrap(test_db)
    outputs = [
        {"mode": "advice", "advice": "Vue dễ bắt đầu cho MVP nhỏ; React có hệ sinh thái rộng hơn."},
        {"facts": [{"field_id": "audience", "quote": "chưa quyết định", "status": "UNKNOWN"}]},
        {"facts": [{"field_id": "audience", "status": "SKIPPED"}]},
        {"facts": [{"field_id": "goal", "status": "SKIPPED"}]},
        {"facts": [{"field_id": "due_date", "quote": "ngày mai"}]},
    ]
    calls = []
    with draft_agent.override(model=scripted(outputs, calls)):
        first = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Nên dùng Vue hay React?", client_message_id="advice", input_digest="a" * 64
        )
        assert "Vue" in first.reply and "React" in first.reply and "Bạn muốn" not in first.reply
        assert (await service.get_state("manual-chat")).revision == 1
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Đối tượng chưa quyết định", client_message_id="unknown", input_digest="b" * 64
        )
        assert (await service.get_state("manual-chat")).slots["audience"].status == "UNKNOWN"
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Bỏ qua đối tượng", client_message_id="skip", input_digest="c" * 64
        )
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Bỏ qua mục tiêu", client_message_id="required", input_digest="d" * 64
        )
        state = await service.get_state("manual-chat")
        assert state.slots["audience"].status == "SKIPPED" and state.slots["goal"].status == "UNSET"
        final = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Hạn ngày mai", client_message_id="date", input_digest="e" * 64
        )
        state = await service.get_state("manual-chat")
        assert state.slots["due_date"].status == "SET"
        assert state.slots["due_date"].raw_text == "Hạn ngày mai"
        assert "Chính sách ngày chưa" not in final.reply and len(calls) == 5


@pytest.mark.parametrize(
    "message", ['"Tôi chọn A"', "Nếu tôi chọn A thì sao?", "Tôi chọn A, nếu có thể."]
)
async def test_quoted_hypothetical_choice_has_no_acceptance(test_db, monkeypatch, message):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await bootstrap(test_db)
    calls = []
    outputs = [
        {"proposal": {"field_id": "goal", "options": [{"value": "Giảm thời gian trao đổi"}]}},
        {"mode": "advice", "advice": "Bạn có thể cân nhắc rồi chọn rõ khi sẵn sàng."},
    ]
    with draft_agent.override(model=scripted(outputs, calls)):
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Gợi ý mục tiêu", client_message_id="p", input_digest="a" * 64
        )
        before = await service.get_state("manual-chat")
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            message, client_message_id="q", input_digest="b" * 64
        )
    after = await service.get_state("manual-chat")
    assert after.slots["goal"].status == "UNSET" and after.revision == before.revision
    assert after.suggestions[0].status == "PROPOSED"


@pytest.mark.parametrize("stream", [False, True])
async def test_unmarked_old_cache_compatibility_does_not_enter_m3(
    client, test_db, mock_user, monkeypatch, stream
):
    from app.db.models import ChatSession
    from app.db.repositories.chat import ChatRepository
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    test_db.add(ChatSession(id="old-general", user_id=mock_user.user_id, title="Old"))
    await test_db.commit()
    _, assistant = await ChatRepository(test_db).save_turn(
        "old-general",
        mock_user.user_id,
        "Old input",
        "Old UC reply",
        [],
        [],
        client_message_id="same",
    )

    async def forbidden(*args, **kwargs):
        raise AssertionError("Non-enrolled legacy cache must not enter M3")

    monkeypatch.setattr(ProjectDraftOrchestrator, "handle", forbidden)
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "old-general", "clientMessageId": "same", "message": "Different input"},
    )
    assert response.status_code == 200 and "Old UC reply" in response.text
    assert assistant.id in response.text


@pytest.mark.parametrize("stream", [False, True])
async def test_delivery_failure_never_emits_saved_success(client, test_db, monkeypatch, stream):
    from app.core.config import get_settings
    from app.db.models import ProjectDraft
    from app.db.repositories.chat import ChatRepository
    from app.features.chat.intent_router import IntentDecision, RoutingResult
    from app.features.project_drafts.agent import draft_agent

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)

    async def route(*args, **kwargs):
        return RoutingResult(IntentDecision(intent="uc5"))

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic chat save failure")

    monkeypatch.setattr("app.features.chat.service.classify_intent", route)
    monkeypatch.setattr(ChatRepository, "save_turn", fail)
    with draft_agent.override(
        model=scripted([{"facts": [{"field_id": "title", "quote": "Salon"}]}], [])
    ):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"message": "Tên Salon", "clientMessageId": "failure"},
        )
    if stream:
        assert response.status_code == 200
        assert "event: error" in response.text and "event: delta" not in response.text
        assert "event: done" not in response.text
    else:
        assert response.status_code == 500
    assert "UC5_V2_DELIVERY_FAILED" in response.text
    row = await test_db.scalar(select(ProjectDraft))
    assert row.state["slots"]["title"]["value"] == "Salon"


async def test_stale_rejected_and_foreign_choices_cannot_authorize(test_db, monkeypatch):
    from app.core.config import get_settings
    from app.core.errors import AppError
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await bootstrap(test_db)
    calls = []
    proposal = {"proposal": {"field_id": "goal", "options": [{"value": "Giảm thời gian trao đổi"}]}}
    with draft_agent.override(
        model=scripted(
            [
                proposal,
                {"facts": [{"field_id": "title", "quote": "Salon"}]},
                lambda messages: choice(
                    messages, "goal", batch_id=proposal_state.suggestions[0].choice_batch_id
                ),
            ],
            calls,
        )
    ):
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Gợi ý mục tiêu", client_message_id="proposal", input_digest="a" * 64
        )
        proposal_state = await service.get_state("manual-chat")
        with pytest.raises(AppError):
            await ProjectDraftOrchestrator(
                test_db, CurrentUser(user_id="foreign", role="USER"), "manual-chat"
            ).handle("Tôi chọn A", client_message_id="foreign", input_digest="b" * 64)
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Tên Salon", client_message_id="title", input_digest="c" * 64
        )
        stale = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Tôi chọn A", client_message_id="stale", input_digest="d" * 64
        )
    state = await service.get_state("manual-chat")
    assert state.slots["goal"].status == "UNSET" and "còn hiệu lực" in stale.reply
    assert len(calls) == 3
    with draft_agent.override(
        model=scripted(
            [proposal, lambda messages: choice(messages, "goal", action="reject")], calls
        )
    ):
        await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Gợi ý mới", client_message_id="new", input_digest="e" * 64
        )
        rejected = await ProjectDraftOrchestrator(test_db, OWNER, "manual-chat").handle(
            "Không chọn phương án nào", client_message_id="reject", input_digest="f" * 64
        )
    state = await service.get_state("manual-chat")
    assert state.slots["goal"].status == "UNSET"
    assert state.suggestions[-1].status == "REJECTED" and "Bản nháp dự án" not in rejected.reply
