"""Guidance plumbing/rendering tests; no eval harness or live model."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from app.features.project_drafts.conversation import plan_turn, render_reply
from app.features.project_drafts.schemas import DraftState, FactCandidate, FieldId
from app.features.project_drafts.understanding import Understanding


async def seed(db, owner, facts=None):
    from app.core.config import get_settings
    from app.db.models import ChatSession
    from app.features.project_drafts.service import ProjectDraftService

    db.add(
        ChatSession(id="guidance-chat", user_id=owner.user_id, title="Synthetic", uc5_generation=2)
    )
    await db.commit()
    service = ProjectDraftService(db, owner)
    # Only the test caller controls rollout, never a user/model field.
    assert get_settings().UC5_V2_ENROLLMENT_ENABLED
    await service.bootstrap("guidance-chat", client_message_id=None, input_digest="a" * 64)
    if facts:
        await service.apply(
            "guidance-chat",
            1,
            [FactCandidate(field_id=k, value=v, raw_text=v) for k, v in facts.items()],
            client_message_id="seed",
            input_digest="b" * 64,
        )
    return service


def scripted(outputs, calls):
    count = 0

    async def response(messages, info):
        nonlocal count
        calls.append((messages, info))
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


def request_payload(messages):
    return next(
        json.loads(p.content)
        for m in messages
        for p in m.parts
        if isinstance(p, UserPromptPart)
        and isinstance(p.content, str)
        and p.content.startswith("{")
    )


def test_collect_overview_explains_the_field_before_asking_for_it():
    state = DraftState.new("draft", "session", "owner")
    reply, questions = render_reply(
        state, [], {"mode": "collect", "question_focus": ["overview"]}, set()
    )
    assert questions == ["overview"]
    assert "dự án gì" in reply.lower()
    assert reply.lower().index("dự án gì") < reply.index("?")


def test_catalogue_distinguishes_outcome_scope_and_fee_method_from_amount():
    from app.features.project_drafts.guidance import FIELD_GUIDANCE, question_help

    assert set(FIELD_GUIDANCE) == set(FieldId)
    overview, goal, deliverables = (
        question_help(f).lower() for f in (FieldId.OVERVIEW, FieldId.GOAL, FieldId.DELIVERABLES)
    )
    assert "dự án gì" in overview and "kết quả" in goal and "bàn giao" in deliverables
    period = question_help(FieldId.PERIOD).lower()
    assert all(word in period for word in ("trọn gói", "giờ", "ngày", "tuần", "tháng"))
    assert "số tiền" in period and "khác" in period
    assert "không bắt buộc" in question_help(FieldId.START_PRICE).lower()
    assert "giờ việt nam" in question_help(FieldId.START_DATE).lower()


async def test_same_understanding_request_contains_guidance_facts_and_raw_constraints(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await seed(
        test_db,
        mock_user,
        {
            "title": "Giày thể thao",
            "goal": "Tăng nhận diện, không bán hàng",
            "exclusions": "Không bán hàng; không thanh toán",
        },
    )
    text = "Tổng quan dự án: Bạn hãy dựa vào thông tin tôi đã cung cấp để viết giúp tôi."
    suggestion = "Xây dựng website giới thiệu giày thể thao và thương hiệu, không bán hàng, không thanh toán."
    calls = []
    output = {
        "proposal": {"field_id": "overview", "options": [{"value": suggestion}]},
        "question_focus": ["overview"],
    }
    before = await service.get_state("guidance-chat")
    with draft_agent.override(model=scripted([output], calls)):
        result = await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
            text, client_message_id="write", input_digest="c" * 64
        )
        replay = await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
            text, client_message_id="write", input_digest="c" * 64
        )
    payload = request_payload(calls[0][0])
    # Catalogue moved into stable instructions, still at the prepared model boundary.
    assert "field_guidance" not in payload
    catalogue = json.loads(
        calls[0][1].instructions.split("field_guidance:\n", 1)[1].split("\n\n", 1)[0]
    )
    assert catalogue["overview"]["explanation"]
    assert "số tiền" in catalogue["period"]["explanation"].lower()
    assert payload["state"]["slots"]["exclusions"]["raw_text"] == "Không bán hàng; không thanh toán"
    assert payload["state"]["slots"]["goal"]["value"] == "Tăng nhận diện, không bán hàng"
    assert payload["current_message"] == text
    assert payload["business_date"]["zone"] == "Asia/Ho_Chi_Minh"
    assert "yêu cầu nhờ viết" in calls[0][1].instructions.lower()
    assert "proposal" in calls[0][1].instructions.lower()
    assert len(calls) == 1 and replay.message_id == result.message_id
    after = await service.get_state("guidance-chat")
    assert after.slots["overview"].status == "UNSET"
    assert (
        after.slots["goal"] == before.slots["goal"]
        and after.slots["exclusions"] == before.slots["exclusions"]
    )
    assert after.suggestions[0].value == suggestion and after.suggestions[0].status == "PROPOSED"
    assert "chưa chọn" in result.reply and "không thanh toán" in result.reply


def test_goal_proposal_explains_choices_without_saving_or_skipping_it():
    state, changes, presentation = plan_turn(
        DraftState.new("d", "s", "o"),
        "Gợi ý mục tiêu",
        Understanding.model_validate(
            {
                "proposal": {
                    "field_id": "goal",
                    "options": [
                        {"value": "Tăng nhận diện thương hiệu"},
                        {"value": "Giúp khách tìm hiểu sản phẩm"},
                    ],
                }
            }
        ),
        "r",
        False,
    )
    reply, questions = render_reply(state, changes, presentation, set())
    assert state.slots["goal"].status == "UNSET" and not questions
    assert "kết quả" in reply.lower() and reply.lower().index("kết quả") < reply.index("A.")
    assert (
        "chưa chọn" in reply
        and "chỉnh sửa" in reply.lower()
        and "Không chọn phương án nào" in reply
    )


@pytest.mark.parametrize(
    "focus,want",
    [
        (["title", "period"], ["title"]),
        (["overview", "goal"], ["overview", "goal"]),
        ([], ["title"]),
    ],
)
def test_collect_prioritizes_one_group_or_two_related_groups(focus, want):
    _, questions = render_reply(
        DraftState.new("d", "s", "o"), [], {"mode": "collect", "question_focus": focus}, set()
    )
    assert questions == want


def test_explain_answers_before_status_and_does_not_add_unrelated_questions():
    advice = "Bạn có thể chọn trọn gói hoặc theo giờ; đây là cách tính phí, khác số tiền."
    reply, questions = render_reply(
        DraftState.new("d", "s", "o"),
        [],
        {"mode": "explain", "advice": advice, "question_focus": ["title", "overview"]},
        set(),
    )
    assert not questions and "Bạn muốn" not in reply
    assert reply.startswith("Trao đổi\nTư vấn tham khảo:\n" + advice)
    assert reply.index(advice) < reply.index("Còn thiếu")


def test_set_skipped_and_previously_asked_fields_are_not_requested_again():
    from app.features.project_drafts.domain import DraftWorkflow

    w = DraftWorkflow(DraftState.new("d", "s", "o"))
    w.apply(
        [
            FactCandidate(field_id="title", value="Giày", raw_text="Giày"),
            FactCandidate(field_id="audience", status="SKIPPED", raw_text="bỏ qua"),
        ],
        receipt_id="r",
        actor_id="o",
    )
    _, questions = render_reply(
        w.state, w.changes, {"mode": "collect", "question_focus": ["title", "audience"]}, set()
    )
    assert questions == ["period"]  # Advance; never re-ask SET/SKIPPED.
    _, questions = render_reply(
        w.state, [], {"mode": "collect", "question_focus": ["overview", "goal"]}, {"overview"}
    )
    assert questions == ["goal"]


def test_empty_explanation_uses_field_help_without_requesting_an_amount_or_dates():
    reply, questions = render_reply(
        DraftState.new("d", "s", "o"), [], {"mode": "explain", "question_focus": ["period"]}, set()
    )
    assert not questions
    assert "hình thức tính phí" in reply and "khác số tiền" in reply
    assert "Bạn muốn" not in reply


@pytest.mark.parametrize("stream", [False, True])
async def test_contextual_goal_choice_is_delivered_then_accepted_with_tail_fact(
    client,
    test_db,
    mock_user,
    monkeypatch,
    stream,
):
    from app.core.config import get_settings
    from app.db.models import ProjectDraftTurnReceipt
    from app.features.project_drafts.agent import draft_agent

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await seed(
        test_db,
        mock_user,
        {"overview": "Website giới thiệu giày, không bán hàng", "exclusions": "Không thanh toán"},
    )
    proposal = {
        "proposal": {
            "field_id": "goal",
            "options": [
                {"value": "Tăng nhận diện thương hiệu giày, không bán hàng"},
                {"value": "Giúp khách tìm hiểu sản phẩm, không thanh toán"},
            ],
        }
    }
    calls = []
    with draft_agent.override(
        model=scripted(
            [
                proposal,
                lambda messages: (
                    choice(messages, "goal")
                    | {"facts": [{"field_id": "audience", "value": "chủ yếu dành cho học sinh"}]}
                ),
            ],
            calls,
        )
    ):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={
                "sessionId": "guidance-chat",
                "message": "Viết giúp tôi mục tiêu dựa trên thông tin đã có",
                "clientMessageId": "suggest",
            },
        )
        assert response.status_code == 200
        if stream:
            events = [
                (b.splitlines()[0][7:], json.loads(b.split("data: ", 1)[1]))
                for b in response.text.split("\n\n")
                if b.startswith("event: ")
            ]
            assert [name for name, _ in events] == ["meta", "delta", "done"]
            mid, reply = events[0][1]["messageId"], events[1][1]["text"]
        else:
            mid, reply = response.json()["data"]["messageId"], response.json()["data"]["reply"]
        assert "kết quả" in reply.lower() and "chỉnh sửa" in reply.lower()
        before = await service.get_state("guidance-chat")
        assert (
            before.slots["goal"].status == "UNSET"
            and before.suggestions[0].display_message_id == mid
        )
        receipt = await test_db.scalar(
            select(ProjectDraftTurnReceipt).where(ProjectDraftTurnReceipt.message_id == mid)
        )
        assert receipt.execution_status == "DELIVERED"
        chosen = await client.post(
            "/ai/chat/messages",
            data={
                "sessionId": "guidance-chat",
                "message": "Tôi chọn A, chủ yếu dành cho học sinh.",
                "clientMessageId": "choose",
            },
        )
        assert chosen.status_code == 200
        after = await service.get_state("guidance-chat")
        assert after.revision == before.revision + 1
        assert after.slots["goal"].value == "Tăng nhận diện thương hiệu giày, không bán hàng"
        assert after.slots["goal"].provenance == "AI_SUGGESTED"
        assert after.slots["goal"].acceptance.display_message_id == mid
        assert after.slots["audience"].value == "chủ yếu dành cho học sinh"
        assert after.slots["audience"].provenance == "USER_PROVIDED"
        assert after.slots["audience"].source.receipt_id == after.slots["goal"].source.receipt_id
        assert after.slots["exclusions"].value == "Không thanh toán" and len(calls) == 2


async def test_multi_facts_are_kept_even_when_guidance_focuses_on_only_overview(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await seed(test_db, mock_user)
    calls = []
    output = {
        "facts": [
            {"field_id": "goal", "quote": "tăng nhận diện, không bán hàng"},
            {"field_id": "audience", "quote": "chủ yếu là học sinh"},
        ],
        "question_focus": ["overview"],
    }
    with draft_agent.override(model=scripted([output], calls)):
        result = await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
            "Mục tiêu tăng nhận diện, không bán hàng; đối tượng chủ yếu là học sinh.",
            client_message_id="facts",
            input_digest="d" * 64,
        )
    state = await service.get_state("guidance-chat")
    assert state.slots["goal"].value == "tăng nhận diện, không bán hàng"
    assert state.slots["audience"].value == "chủ yếu là học sinh"
    assert "dự án gì" in result.reply.lower() and len(calls) == 1


async def test_generic_agreement_does_not_accept_and_none_does_not_skip(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await seed(test_db, mock_user)
    calls = []
    outputs = [
        {
            "proposal": {
                "field_id": "overview",
                "options": [{"value": "Website giới thiệu thương hiệu"}],
            }
        },
        {"mode": "advice", "advice": "Bạn có thể chọn A nếu muốn dùng phương án này."},
        lambda messages: choice(messages, "overview", action="reject"),
    ]
    with draft_agent.override(model=scripted(outputs, calls)):
        for text, key, digest in [("Viết giúp tổng quan", "p", "a"), ("Được, đồng ý", "yes", "b")]:
            await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
                text, client_message_id=key, input_digest=digest * 64
            )
        state = await service.get_state("guidance-chat")
        assert (
            state.slots["overview"].status == "UNSET" and state.suggestions[0].status == "PROPOSED"
        )
        await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
            "Không chọn phương án nào", client_message_id="none", input_digest="c" * 64
        )
    state = await service.get_state("guidance-chat")
    assert state.slots["overview"].status == "UNSET" and state.suggestions[0].status == "REJECTED"
    assert len(calls) == 3


async def test_employer_edit_uses_current_source_and_stales_the_old_proposal(
    test_db, mock_user, monkeypatch
):
    from app.core.config import get_settings
    from app.features.project_drafts.agent import draft_agent
    from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    service = await seed(test_db, mock_user)
    calls = []
    edited = "Website giới thiệu giày và thương hiệu, không bán hàng"
    outputs = [
        {"proposal": {"field_id": "overview", "options": [{"value": "Website giới thiệu giày"}]}},
        {"facts": [{"field_id": "overview", "quote": edited}]},
        lambda messages: choice(
            messages, "overview", batch_id=before.suggestions[0].choice_batch_id
        ),
    ]
    with draft_agent.override(model=scripted(outputs, calls)):
        await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
            "Gợi ý tổng quan", client_message_id="propose", input_digest="a" * 64
        )
        await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
            "Tôi sửa tổng quan thành: " + edited, client_message_id="edit", input_digest="b" * 64
        )
        before = await service.get_state("guidance-chat")
        stale = await ProjectDraftOrchestrator(test_db, mock_user, "guidance-chat").handle(
            "Tôi chọn A", client_message_id="old-label", input_digest="c" * 64
        )
    state = await service.get_state("guidance-chat")
    assert (
        state.slots["overview"].value == edited
        and state.slots["overview"].provenance == "USER_PROVIDED"
    )
    assert (
        state.slots["overview"].acceptance is None
        and state.slots["overview"] == before.slots["overview"]
    )
    assert state.suggestions[0].status == "PROPOSED" and "còn hiệu lực" in stale.reply
    assert len(calls) == 3
