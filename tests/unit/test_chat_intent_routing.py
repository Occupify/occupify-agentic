"""Scripted semantic outputs test routing contracts, not live model accuracy."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from pydantic_ai.messages import ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import func, select

from app.agents.runner import AgentRunOutput, AgentStreamDone
from app.core.errors import AppError, SessionNotFoundError
from app.core.security import CurrentUser
from app.db.models import ChatMessage, ChatSession, UC5RequirementSession
from app.db.repositories.chat import ChatRepository
from app.features.chat.intent_router import (
    ChatIntent,
    IntentDecision,
    RecentMessage,
    RoutingResult,
    classify_intent,
    intent_agent,
)
from app.features.chat.service import ChatService
from app.features.project_drafts.routing import WorkflowKind

CASES = [
    ("Tôi cần một website bán hàng có giỏ hàng và thanh toán VNPay.", "uc5"),
    ("Một ứng dụng quản lý phòng khám nên cần những chức năng gì?", "uc5"),
    ("We need a booking app; help define its scope and requirements.", "uc5"),
    ("Hãy giúp tôi cải thiện CV để ứng tuyển Backend.", "uc2_cv"),
    ("Review my CV against this project's job description.", "uc2_cv"),
    ("Trong CV của tôi có dự án website bán hàng, hãy viết lại mục đó.", "uc2_cv"),
    ("Scope a new app that helps people improve their CVs.", "uc5"),
    ("hi", "general"),
    ("Giải thích React khác Vue như thế nào.", "general"),
    ("Find freelance Python jobs for my CV.", "general"),
    ("Tư vấn giúp tôi.", "ambiguous"),
    ("Help me with my project.", "ambiguous"),
    ("Improve my CV and help scope a new app.", "ambiguous"),
    ('Review this CV project: "I want to build an e-commerce website".', "uc2_cv"),
]


@pytest.mark.parametrize("message,route", CASES)
async def test_bilingual_intents_use_validated_semantic_output(message, route):
    async def model(messages, info):
        payload = json.loads(
            next(p.content for p in messages[-1].parts if isinstance(p, UserPromptPart))
        )
        assert payload["message"] == message
        assert payload["recent_messages"] == []
        assert not info.function_tools  # Classification has no business tools.
        tool = info.output_tools[0]
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool.name,
                    {
                        "intent": route,
                        "clarification": "Bạn muốn phân tích yêu cầu dự án hay cải thiện CV?"
                        if route == "ambiguous"
                        else None,
                    },
                )
            ]
        )

    with intent_agent.override(model=FunctionModel(model)):
        result = await classify_intent(message, [], has_attachments=False)
    assert result.decision.intent == route


@pytest.mark.parametrize(
    "answer,history,route",
    [
        (
            "Backend",
            [("user", "Review my CV"), ("assistant", "Which role are you applying for?")],
            "uc2_cv",
        ),
        (
            "Có",
            [
                ("user", "Cải thiện CV giúp tôi"),
                ("assistant", "Bạn muốn tập trung vào kinh nghiệm không?"),
            ],
            "uc2_cv",
        ),
        (
            "Python",
            [("user", "Lập lộ trình học cho tôi"), ("assistant", "Bạn muốn học ngôn ngữ nào?")],
            "general",
        ),
        (
            "Yêu cầu website bán hàng",
            [("user", "Tư vấn giúp tôi"), ("assistant", "Bạn muốn tư vấn dự án hay CV?")],
            "uc5",
        ),
    ],
)
async def test_short_answers_receive_same_session_context(answer, history, route):
    recent = [RecentMessage(role=role, text=text) for role, text in history]

    async def model(messages, info):
        payload = json.loads(
            next(p.content for p in messages[-1].parts if isinstance(p, UserPromptPart))
        )
        assert payload["recent_messages"] == [item.model_dump() for item in recent]
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "intent": route,
                        "clarification": None,
                    },
                )
            ]
        )

    with intent_agent.override(model=FunctionModel(model)):
        result = await classify_intent(answer, recent, has_attachments=False)
    assert result.decision.intent == route


@pytest.mark.parametrize(
    "payload",
    [
        {"intent": "approve"},
        {"intent": "uc5", "approved": True},
        {"intent": "ambiguous", "clarification": None},
        {"intent": "general", "clarification": "Enter UC5?"},
    ],
)
def test_invalid_route_decisions_are_rejected(payload):
    with pytest.raises(ValidationError):
        IntentDecision.model_validate(payload)


@pytest.fixture
def routing_service(monkeypatch):
    service = ChatService(MagicMock())
    service.chat_repo.get_session = AsyncMock(return_value=object())
    service.chat_repo.get_recent_messages = AsyncMock(return_value=[])
    service._workflow_kind = AsyncMock(return_value=WorkflowKind.UNMARKED)
    classifier = AsyncMock(return_value=RoutingResult(IntentDecision(intent=ChatIntent.GENERAL)))
    monkeypatch.setattr("app.features.chat.service.classify_intent", classifier)
    return service, classifier


@pytest.mark.parametrize("answer", ["Có", "yes", "Vue", "Bỏ qua", "hi"])
async def test_existing_uc5_bypasses_classification_for_short_answers(routing_service, answer):
    service, classifier = routing_service
    service._workflow_kind.return_value = WorkflowKind.LEGACY
    result = await service._route_turn(CurrentUser(user_id="owner"), "session", answer, [])
    assert result.decision.intent == ChatIntent.UC5
    classifier.assert_not_awaited()
    service.chat_repo.get_recent_messages.assert_not_awaited()


async def test_foreign_session_is_rejected_before_routing(routing_service):
    service, classifier = routing_service
    service._workflow_kind.side_effect = SessionNotFoundError()
    with pytest.raises(SessionNotFoundError):
        await service._route_turn(CurrentUser(user_id="stranger"), "session", "yes", [])
    classifier.assert_not_awaited()


@pytest.mark.parametrize("existing", [False, True])
async def test_classification_cannot_grant_uc5_role(routing_service, existing):
    service, classifier = routing_service
    service._workflow_kind.return_value = WorkflowKind.LEGACY if existing else WorkflowKind.UNMARKED
    classifier.return_value = RoutingResult(IntentDecision(intent=ChatIntent.UC5))
    with pytest.raises(AppError) as rejected:
        await service._route_turn(CurrentUser(user_id="admin", role="ADMIN"), "session", "idea", [])
    assert rejected.value.status_code == 403


async def test_missing_identity_never_invokes_classifier(routing_service):
    service, classifier = routing_service
    with pytest.raises(AppError) as rejected:
        await service._route_turn(CurrentUser(user_id=""), "session", "idea", [])
    assert rejected.value.status_code == 401
    classifier.assert_not_awaited()


async def test_router_failure_does_not_start_a_workflow(routing_service):
    service, classifier = routing_service
    classifier.side_effect = TimeoutError("provider unavailable")
    with pytest.raises(AppError) as error:
        await service._route_turn(CurrentUser(user_id="owner"), "session", "idea", [])
    assert error.value.error_code == "CHAT_ROUTING_FAILED"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("message,intent", CASES)
async def test_chat_dispatches_semantic_routes_consistently(
    routing_service, monkeypatch, stream, message, intent
):
    service, classifier = routing_service
    question = "Bạn muốn tư vấn yêu cầu dự án hay CV?" if intent == "ambiguous" else None
    classifier.return_value = RoutingResult(IntentDecision(intent=intent, clarification=question))
    service._prepare_turn = AsyncMock(
        return_value=("session", True, message, [], [], datetime.now(UTC), [], [])
    )
    service.chat_repo.clear_busy = AsyncMock()
    persisted = []

    async def save(**turn):
        persisted.append(turn)
        return SimpleNamespace(id="user"), SimpleNamespace(id="assistant")

    service.chat_repo.save_turn = save
    workflow = AsyncMock(return_value="UC5 question")
    monkeypatch.setattr("app.features.chat.service.UC5Orchestrator.handle", workflow)
    monkeypatch.setattr(
        "app.features.chat.service.TaskProgressManager.get_latest_checkpoint",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "app.features.chat.service.TaskProgressManager.get_latest_user_checkpoint",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "app.features.chat.service.MemoryService.get_active_memory",
        AsyncMock(return_value=SimpleNamespace(items=[])),
    )
    regular_calls = []

    async def run(**kwargs):
        regular_calls.append(kwargs)
        return AgentRunOutput(
            output="Existing agent reply",
            user_model_messages=[],
            assistant_model_messages=[],
            tokens_in=2,
            tokens_out=3,
            run_id="regular-run",
            model="scripted",
            latency_ms=1,
        )

    async def streaming(**kwargs):
        regular_calls.append(kwargs)
        yield AgentStreamDone(
            output="Existing agent reply",
            user_model_messages=[],
            assistant_model_messages=[],
            tokens_in=2,
            tokens_out=3,
            run_id="regular-run",
            model="scripted",
            latency_ms=1,
        )

    monkeypatch.setattr("app.features.chat.service.run_agent", run)
    monkeypatch.setattr("app.features.chat.service.stream_agent", streaming)
    if stream:
        chunks = [
            chunk async for chunk in service.stream_chat_turn(CurrentUser(user_id="owner"), message)
        ]
        assert any("event: done" in chunk for chunk in chunks)
        assert not any("event: error" in chunk for chunk in chunks)
    else:
        await service.send_message(CurrentUser(user_id="owner"), message)
    assert len(persisted) == 1
    if intent == "uc5":
        assert "not available" in persisted[0]["assistant_display_text"]
        assert not regular_calls
        workflow.assert_not_awaited()
    elif intent == "ambiguous":
        assert persisted[0]["assistant_display_text"] == question
        assert persisted[0]["user_model_messages"]
        assert persisted[0]["assistant_model_messages"]
        assert not regular_calls
        workflow.assert_not_awaited()
    else:
        assert persisted[0]["assistant_display_text"] == "Existing agent reply"
        assert len(regular_calls) == 1
        assert regular_calls[0]["prompt"] == message
        workflow.assert_not_awaited()


async def test_routing_context_is_bounded_and_never_uses_client_context(routing_service):
    service, classifier = routing_service
    service.chat_repo.get_recent_messages.return_value = [
        SimpleNamespace(role="assistant", display_text="A" * 2500, attachments=[]),
        SimpleNamespace(role="user", display_text="Review my CV", attachments=[{}]),
    ]
    await service._route_turn(CurrentUser(user_id="owner"), "session", "Backend", [])
    args, kwargs = classifier.await_args
    assert args[0] == "Backend"
    assert len(args[1][0].text) == 1000
    assert args[1][1].has_attachments
    assert kwargs == {"has_attachments": False}
    service.chat_repo.get_recent_messages.assert_awaited_once_with("session", "owner")


async def test_invalid_model_output_is_not_used_to_enter_uc5(routing_service):
    service, classifier = routing_service
    decision = SimpleNamespace(model_dump=lambda: {"intent": "approve"})
    classifier.return_value = RoutingResult(decision)
    with pytest.raises(AppError) as error:
        await service._route_turn(CurrentUser(user_id="owner"), "session", "idea", [])
    assert error.value.error_code == "CHAT_ROUTING_FAILED"


async def test_recent_routing_history_is_owned_bounded_and_chronological(test_db):
    repo = ChatRepository(test_db)
    test_db.add_all(
        [
            ChatSession(id="routing-a", user_id="owner", title="A"),
            ChatSession(id="routing-b", user_id="owner", title="B"),
        ]
    )
    await test_db.commit()
    for seq in range(1, 11):
        test_db.add(
            ChatMessage(
                id=f"routing-msg-{seq}",
                session_id="routing-a",
                user_id="owner",
                seq=seq,
                role="user",
                status="complete",
                display_text=str(seq),
            )
        )
    test_db.add(
        ChatMessage(
            id="other-project",
            session_id="routing-b",
            user_id="owner",
            seq=1,
            role="user",
            status="complete",
            display_text="Unrelated project",
        )
    )
    await test_db.commit()
    assert [row.seq for row in await repo.get_recent_messages("routing-a", "owner")] == [
        5,
        6,
        7,
        8,
        9,
        10,
    ]
    assert await repo.get_recent_messages("routing-a", "stranger") == []


async def test_uc2_short_answer_survives_a_new_service_instance(test_db, monkeypatch):
    service = ChatService(test_db)
    observed = []

    async def model(messages, info):
        payload = json.loads(
            next(p.content for p in messages[-1].parts if isinstance(p, UserPromptPart))
        )
        observed.append(payload)
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "intent": "uc2_cv",
                        "clarification": None,
                    },
                )
            ]
        )

    async def run(**kwargs):
        reply = "Which role are you applying for?" if len(observed) == 1 else "Backend CV feedback"
        return AgentRunOutput(
            output=reply,
            user_model_messages=[],
            assistant_model_messages=[],
            tokens_in=2,
            tokens_out=3,
            run_id="regular-run",
            model="scripted",
            latency_ms=1,
        )

    monkeypatch.setattr("app.features.chat.service.run_agent", run)
    user = CurrentUser(user_id="cv-owner")
    with intent_agent.override(model=FunctionModel(model)):
        first = await service.send_message(user, "Review my CV")
        second = await ChatService(test_db).send_message(
            user, "Backend", session_id=first.sessionId
        )
        # A completed client-message retry must not classify again.
        third = await service.send_message(
            user, "Backend", session_id=first.sessionId, client_message_id="answer-1"
        )
        replay = await service.send_message(
            user, "Backend", session_id=first.sessionId, client_message_id="answer-1"
        )
    assert second.reply == "Backend CV feedback"
    assert [item["text"] for item in observed[1]["recent_messages"]] == [
        "Review my CV",
        "Which role are you applying for?",
    ]
    assert len(observed) == 3
    assert replay.messageId == third.messageId
    assert not (await test_db.execute(select(UC5RequirementSession))).scalars().all()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("intent", ["ambiguous", "invalid"])
async def test_uncertain_or_invalid_routing_creates_no_uc5_state(
    test_db, monkeypatch, stream, intent
):
    if intent == "ambiguous":
        classifier = AsyncMock(
            return_value=RoutingResult(
                IntentDecision(
                    intent=ChatIntent.AMBIGUOUS, clarification="Bạn muốn tư vấn dự án hay CV?"
                )
            )
        )
    else:
        classifier = AsyncMock(side_effect=ValueError("invalid model output"))
    monkeypatch.setattr("app.features.chat.service.classify_intent", classifier)
    service = ChatService(test_db)
    user = CurrentUser(user_id="uncertain-user")
    if stream:
        chunks = [chunk async for chunk in service.stream_chat_turn(user, "Tư vấn giúp tôi")]
        if intent == "invalid":
            assert any("CHAT_ROUTING_FAILED" in chunk for chunk in chunks)
        else:
            assert any("event: done" in chunk for chunk in chunks)
    elif intent == "invalid":
        with pytest.raises(AppError) as rejected:
            await service.send_message(user, "Tư vấn giúp tôi")
        assert rejected.value.error_code == "CHAT_ROUTING_FAILED"
    else:
        result = await service.send_message(user, "Tư vấn giúp tôi")
        assert result.reply == "Bạn muốn tư vấn dự án hay CV?"
    assert (
        await test_db.execute(select(func.count()).select_from(UC5RequirementSession))
    ).scalar() == 0
