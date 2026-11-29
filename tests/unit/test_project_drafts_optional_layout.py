"""Optional-offer delivery and plaintext blocks; no eval/live model."""

import json

import pytest
from sqlalchemy import select

from app.features.project_drafts.conversation import render_reply
from app.features.project_drafts.schemas import DraftState, FactCandidate


@pytest.fixture(autouse=True)
def understanding_intents():
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel

    from app.features.project_drafts.agent import draft_agent

    async def response(messages, info):
        text = json.loads(
            next(
                p.content
                for m in reversed(messages)
                for p in m.parts
                if isinstance(p, UserPromptPart)
            )
        )["current_message"]
        output = (
            {"mode": "progress"}
            if text == "tiến độ"
            else {
                "mode": "advice",
                "optional_deferred": True,
                "advice": "Bạn có thể bổ sung sau; các mục chưa trả lời được giữ nguyên.",
            }
        )
        return ModelResponse(parts=[TextPart(json.dumps(output, ensure_ascii=False))])

    with draft_agent.override(model=FunctionModel(response)):
        yield


def test_advice_layout_separates_exchange_progress_and_no_empty_next_step():
    reply, questions = render_reply(
        DraftState.new("d", "s", "o"),
        [],
        {"mode": "advice", "advice": "Vue có thể phù hợp MVP nhỏ."},
        set(),
    )
    assert reply.startswith("Trao đổi\n")
    assert "\n\n────────────────────\n\nTiến độ bản nháp\n• " in reply
    assert "Bước tiếp theo" not in reply and not questions
    assert reply.count("Vue có thể phù hợp MVP nhỏ.") == 1


async def seed(db, user):
    from app.db.models import ChatSession
    from app.features.project_drafts.service import ProjectDraftService

    db.add(
        ChatSession(id="optional-chat", user_id=user.user_id, title="Synthetic", uc5_generation=2)
    )
    await db.commit()
    svc = ProjectDraftService(db, user)
    await svc.bootstrap("optional-chat", client_message_id=None, input_digest="a" * 64)
    await svc.apply(
        "optional-chat",
        1,
        [
            FactCandidate(field_id=f, value=v, raw_text=v)
            for f, v in {
                "title": "Giày",
                "period": "FIXED",
                "overview": "Website giới thiệu",
                "goal": "Tăng nhận diện",
                "deliverables": "Trang giới thiệu",
            }.items()
        ],
        client_message_id="seed",
        input_digest="b" * 64,
    )
    return svc


async def test_complete_required_advances_questions_without_mutating_optional_or_revision(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    svc = await seed(test_db, mock_user)
    before = await svc.get_state("optional-chat")
    result = await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
        "tiến độ", client_message_id="offer", input_digest="c" * 64
    )
    assert "không bắt buộc" in result.reply and "Bước tiếp theo" in result.reply
    after = await svc.get_state("optional-chat")
    assert after.revision == before.revision and not after.ready
    assert after.slots == before.slots
    second = await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
        "tiến độ", client_message_id="next", input_digest="d" * 64
    )
    assert "Nếu muốn, bạn có thể bổ sung mức kinh nghiệm" in second.reply
    assert "bổ sung giá khởi điểm" not in second.reply


@pytest.mark.parametrize("stream", [False, True])
async def test_offer_receipt_replay_and_new_revision_do_not_repeat(
    client, test_db, mock_user, monkeypatch, stream
):
    from app.core.config import get_settings
    from app.db.models import ProjectDraftTurnReceipt

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    svc = await seed(test_db, mock_user)
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "optional-chat", "message": "tiến độ", "clientMessageId": "offer"},
    )
    assert response.status_code == 200
    if stream:
        events = [
            (b.splitlines()[0][7:], json.loads(b.split("data: ", 1)[1]))
            for b in response.text.split("\n\n")
            if b.startswith("event: ")
        ]
        assert [e for e, _ in events] == ["meta", "delta", "done"]
        mid, reply = events[0][1]["messageId"], events[1][1]["text"]
    else:
        mid, reply = response.json()["data"]["messageId"], response.json()["data"]["reply"]
    assert "không bắt buộc" in reply
    receipt = await test_db.scalar(
        select(ProjectDraftTurnReceipt).where(ProjectDraftTurnReceipt.message_id == mid)
    )
    assert (
        receipt.execution_status == "DELIVERED"
        and receipt.outcome_metadata["optional_walk"]["version"] == 2
        and receipt.outcome_metadata["optional_walk"]["question"] == "start_price"
    )
    replay = await client.post(
        "/ai/chat/messages",
        data={"sessionId": "optional-chat", "message": "tiến độ", "clientMessageId": "offer"},
    )
    assert replay.json()["data"]["messageId"] == mid and replay.json()["data"]["reply"] == reply
    state = await svc.get_state("optional-chat")
    await svc.apply(
        "optional-chat",
        state.revision,
        [FactCandidate(field_id="start_price", value="1000000", raw_text="1000000")],
        client_message_id="price",
        input_digest="d" * 64,
    )
    latest = await client.post(
        "/ai/chat/messages",
        data={
            "sessionId": "optional-chat",
            "message": "tiến độ",
            "clientMessageId": "new-revision",
        },
    )
    assert (
        latest.status_code == 200
        and "bổ sung mức kinh nghiệm" in latest.json()["data"]["reply"]
        and "bổ sung giá khởi điểm" not in latest.json()["data"]["reply"]
    )


@pytest.mark.parametrize("stream", [False, True])
async def test_failed_delivery_reserves_offer_without_claiming_it_was_shown(
    client, test_db, mock_user, monkeypatch, stream
):
    from app.core.config import get_settings
    from app.db.repositories.chat import ChatRepository

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    svc = await seed(test_db, mock_user)

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic save failure")

    with monkeypatch.context() as p:
        p.setattr(ChatRepository, "save_turn", fail)
        failure = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"sessionId": "optional-chat", "message": "tiến độ", "clientMessageId": "retry"},
        )
    assert failure.status_code == (200 if stream else 500)
    assert "UC5_V2_DELIVERY_FAILED" in failure.text and "event: delta" not in failure.text
    assert (await svc.repo.optional_walk_context("optional-chat"))["status"] == "pending"
    new = await client.post(
        "/ai/chat/messages",
        data={"sessionId": "optional-chat", "message": "tiến độ", "clientMessageId": "other"},
    )
    assert "Nếu muốn, bạn có thể bổ sung" not in new.json()["data"]["reply"]
    retry = await client.post(
        "/ai/chat/messages",
        data={"sessionId": "optional-chat", "message": "tiến độ", "clientMessageId": "retry"},
    )
    assert retry.status_code == 200 and "không bắt buộc" in retry.json()["data"]["reply"]
    assert (await svc.repo.optional_walk_context("optional-chat"))["status"] == "delivered"
    assert (await svc.get_state("optional-chat")).revision == 2


def complete():
    from app.features.project_drafts.domain import DraftWorkflow

    w = DraftWorkflow(DraftState.new("d", "s", "o"))
    w.apply(
        [
            FactCandidate(field_id=f, value=v, raw_text=v)
            for f, v in {
                "title": "Giày",
                "period": "FIXED",
                "overview": "Website",
                "goal": "Nhận diện",
                "deliverables": "Trang giới thiệu",
            }.items()
        ],
        receipt_id="r",
        actor_id="o",
    )
    return w.state


@pytest.mark.parametrize("mode", ["advice", "explain"])
def test_no_generic_invitation_during_advice_or_explicit_optional_request(mode):
    from app.features.project_drafts.guidance import optional_offer_fields

    state = complete()
    assert optional_offer_fields(state, [], {"mode": mode}, "none") == []
    assert (
        optional_offer_fields(
            state, [], {"mode": "collect", "question_focus": ["start_price"]}, "none"
        )
        == []
    )
    reply, questions = render_reply(
        state, [], {"mode": "collect", "question_focus": ["start_price"]}, set()
    )
    assert questions == ["start_price"] and "không bắt buộc" in reply.lower()
    assert "Nếu muốn, bạn có thể bổ sung" not in reply


def test_incomplete_active_proposal_and_pending_dates_do_not_trigger_generic_offer():
    from app.features.project_drafts.conversation import plan_turn
    from app.features.project_drafts.guidance import optional_offer_fields
    from app.features.project_drafts.understanding import Understanding

    assert (
        optional_offer_fields(DraftState.new("d", "s", "o"), [], {"mode": "collect"}, "none") == []
    )
    state = complete()
    assert optional_offer_fields(state, [], {"mode": "progress"}, "pending") == []
    assert optional_offer_fields(state, [], {"mode": "progress"}, "delivered") == []
    proposed, _, _ = plan_turn(
        state,
        "Gợi ý đối tượng",
        Understanding.model_validate(
            {"proposal": {"field_id": "audience", "options": [{"value": "Học sinh"}]}}
        ),
        "new",
        False,
    )
    assert optional_offer_fields(proposed, [], {"mode": "progress"}, "none") == []
    pending, changes, presentation = plan_turn(
        state,
        "1/1/2099",
        Understanding.model_validate({"facts": [{"field_id": "start_date", "quote": "1/1/2099"}]}),
        "date",
        False,
    )
    assert optional_offer_fields(pending, changes, presentation, "none") == []
    reply, _ = render_reply(pending, changes, presentation, set())
    assert "Tiến độ bản nháp\n• " in reply and "Bước tiếp theo" in reply and "chưa có giờ" in reply
    assert "M4" not in reply and "DATE_TIME_REQUIRED" not in reply


def test_rejected_input_is_a_progress_bullet_without_a_fake_success_block():
    change = {"field_id": "start_price", "issue": {"code": "INVALID_PRICE"}}
    reply, _ = render_reply(DraftState.new("d", "s", "o"), [change], {"mode": "progress"}, set())
    assert reply.startswith("Tiến độ bản nháp\n• ") and "• Chưa cập nhật Giá khởi điểm" in reply
    assert "Trao đổi" not in reply and "Bước tiếp theo" not in reply
    assert "INVALID_PRICE" not in reply


async def test_optional_deferral_preserves_unset_and_cannot_accept_proposals(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    svc = await seed(test_db, mock_user)
    await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
        "tiến độ", client_message_id="offer", input_digest="c" * 64
    )
    before = await svc.get_state("optional-chat")
    result = await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
        "Bỏ qua phần bổ sung", client_message_id="defer", input_digest="d" * 64
    )
    after = await svc.get_state("optional-chat")
    assert after.slots == before.slots and after.revision == before.revision
    assert (
        "bổ sung sau" in result.reply and "Bạn có muốn xem bản nháp tổng hợp không?" in result.reply
    )
    assert "Nếu muốn, bạn có thể bổ sung" not in result.reply
    assert result.state["active_preview"] is None


async def test_offer_delivery_proof_cannot_be_forged_or_read_across_owner(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.core.errors import AppError
    from app.core.security import CurrentUser
    from app.db.models import ChatMessage
    from app.db.repositories.project_drafts import ProjectDraftRepository
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    svc = await seed(test_db, mock_user)
    result = await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
        "tiến độ", client_message_id="offer", input_digest="c" * 64
    )
    with pytest.raises(AppError) as foreign:
        await ProjectDraftRepository(
            test_db, CurrentUser(user_id="foreign", role="USER")
        ).optional_walk_context("optional-chat")
    assert foreign.value.status_code == 404
    row = await test_db.get(ChatMessage, result.message_id)
    row.display_text = "synthetic tamper"
    await test_db.commit()
    with pytest.raises(AppError) as tamper:
        await svc.repo.optional_walk_context("optional-chat")
    assert tamper.value.status_code == 409


async def test_existing_plaintext_receipt_is_replayed_without_reformatting(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.db.repositories.chat import ChatRepository
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    svc = await seed(test_db, mock_user)
    state = await svc.get_state("optional-chat")
    old = "Old plain response, preserved exactly."
    receipt = await svc.repo.commit_conversation(
        state,
        state,
        [],
        "old-receipt",
        "old",
        "c" * 64,
        {"run_id": "old-run", "pending_reply": old, "cleaned_message": "tiến độ"},
    )
    _, message = await ChatRepository(test_db).save_turn(
        "optional-chat",
        mock_user.user_id,
        "tiến độ",
        old,
        [],
        [],
        client_message_id="old",
        run_id="old-run",
    )
    await svc.repo.deliver_conversation("optional-chat", receipt.id, message.id)
    result = await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
        "tiến độ", client_message_id="old", input_digest="c" * 64
    )
    assert result.reply == old and result.message_id == message.id


async def test_failure_after_chat_commit_reconciles_offer_without_duplicate_messages(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.core.errors import AppError
    from app.db.models import ChatMessage
    from app.db.repositories.project_drafts import ProjectDraftRepository
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    svc = await seed(test_db, mock_user)

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic link failure")

    with monkeypatch.context() as p:
        p.setattr(ProjectDraftRepository, "deliver_conversation", fail)
        with pytest.raises(AppError):
            await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
                "tiến độ", client_message_id="offer", input_digest="c" * 64
            )
    assert (await svc.repo.optional_walk_context("optional-chat"))["status"] == "pending"
    result = await ProjectDraftOrchestrator(test_db, mock_user, "optional-chat").handle(
        "tiến độ", client_message_id="offer", input_digest="c" * 64
    )
    assert "không bắt buộc" in result.reply
    assert len((await test_db.scalars(select(ChatMessage))).all()) == 2
    assert (await svc.repo.optional_walk_context("optional-chat"))["status"] == "delivered"
