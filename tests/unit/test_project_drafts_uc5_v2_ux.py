"""End-to-end tests for the streamlined UC5 V2 UX, 12-field walk, skills, and 1-step Core creation."""

from unittest.mock import AsyncMock

import pytest

from app.agents.subagent import get_skill_registry
from app.features.project_drafts import agent as draft_agent_mod
from app.features.project_drafts import description as desc_agent_mod
from app.features.project_drafts.actions import actions_for_messages
from app.features.project_drafts.guidance import OPTIONAL_ORDER
from app.features.project_drafts.service import ProjectDraftService
from app.messaging.broker import PublishOutcome
from tests.unit.test_project_drafts_review import FACTS, facts, models, seed, turn


@pytest.fixture
def uuid_user(mock_user):
    mock_user.user_id = "6dd81920-f557-48dd-9273-846bcd17bbdc"
    return mock_user


def test_uc5_skills_are_registered_and_wired_into_agents():
    registry = get_skill_registry()
    understand = registry.get("understand-project-draft")
    compose = registry.get("compose-project-description")
    assert understand is not None and compose is not None
    assert draft_agent_mod.SKILL_NAME == "understand-project-draft"
    assert draft_agent_mod.SKILL_VERSION == understand.skill_version
    assert desc_agent_mod.SKILL_NAME == "compose-project-description"
    assert desc_agent_mod.SKILL_VERSION == compose.skill_version
    assert understand.prompt in draft_agent_mod.INSTRUCTIONS
    assert compose.prompt == desc_agent_mod.INSTRUCTIONS


async def test_no_draft_dump_during_collection_and_every_field_must_be_resolved(
    test_db, uuid_user, monkeypatch
):
    sid = await seed(test_db, uuid_user, monkeypatch)

    # Turn 1: partial required facts -> concise notice with recorded values + icons, no full draft.
    with models(facts({"title": "App đặt lịch nha khoa", "period": "FIXED"})):
        r1 = await turn(test_db, uuid_user, sid, "Làm app nha khoa, trả trọn gói", "t1")
    assert "✅ **Đã ghi nhận:**" in r1.reply
    assert "App đặt lịch nha khoa" in r1.reply and "Trọn gói" in r1.reply
    assert "Bản nháp dự án" not in r1.reply
    assert "Tiến độ bản nháp" not in r1.reply
    assert r1.state["active_preview"] is None

    # Turn 2: complete remaining required facts -> moves to first optional field (start_price).
    with models(
        facts(
            {
                "overview": "Web đặt lịch phòng khám",
                "goal": "Giảm tải cho lễ tân",
                "deliverables": "Trang đặt lịch và trang quản trị",
            }
        )
    ):
        r2 = await turn(test_db, uuid_user, sid, "Tổng quan, mục tiêu, bàn giao", "t2")
    assert "✅ **Đã ghi nhận:**" in r2.reply
    assert "Web đặt lịch phòng khám" in r2.reply
    assert "Bản nháp dự án" not in r2.reply
    assert "giá khởi điểm" in r2.reply.lower()

    # Turn 3: unrelated message without answering/skipping start_price must NOT skip past it.
    with models({}):
        r3 = await turn(test_db, uuid_user, sid, "Để mình suy nghĩ thêm đã", "t3")
    assert "giá khởi điểm" in r3.reply.lower()
    assert r3.state["slots"]["start_price"]["status"] == "UNSET"
    assert r3.state["active_preview"] is None

    # Turn 4: optional_deferred=True only skips the currently asked optional field (start_price),
    # never mass-skipping the remaining 6 optional fields.
    with models({"optional_deferred": True}):
        r4 = await turn(test_db, uuid_user, sid, "Bỏ qua", "t4")
    assert r4.state["slots"]["start_price"]["status"] == "SKIPPED"
    assert "⏭️ **Đã bỏ qua:** Giá khởi điểm." in r4.reply
    assert "mức kinh nghiệm" in r4.reply.lower()
    assert r4.state["active_preview"] is None

    # Resolve the remaining 6 optional fields one by one (mix of SET and SKIPPED).
    answers = {
        "experience_level": {
            "field_id": "experience_level",
            "value": "INTERMEDIATE",
            "status": "SET",
        },
        "start_date": {"field_id": "start_date", "status": "SKIPPED"},
        "end_date": {"field_id": "end_date", "status": "SKIPPED"},
        "due_date": {"field_id": "due_date", "status": "SKIPPED"},
        "audience": {"field_id": "audience", "value": "Khách khám và lễ tân", "status": "SET"},
        "exclusions": {"field_id": "exclusions", "status": "SKIPPED"},
    }
    last = r4
    for idx, field in enumerate(OPTIONAL_ORDER[1:], start=5):
        with models({"facts": [answers[field]]}):
            last = await turn(test_db, uuid_user, sid, f"Answer {field}", f"t{idx}")
        if field != OPTIONAL_ORDER[-1]:
            assert "Bản nháp dự án" not in last.reply
            assert last.state["active_preview"] is None

    # Once the 12th field is resolved -> auto-prints full draft and asks to create on Core!
    assert last.state["stage"] == "READY_FOR_REVIEW"
    assert last.state["active_preview"] is not None
    assert "Bản nháp dự án" in last.reply
    assert "Bạn có muốn tạo bản nháp dự án này lên hệ thống (Core) không?" in last.reply

    # UI exposes 1 single create_project button directly on the preview message.
    actions = await actions_for_messages(test_db, uuid_user, sid, [last.message_id])
    assert len(actions[last.message_id]) == 1
    assert actions[last.message_id][0].kind == "create_project"
    assert actions[last.message_id][0].label == "Tạo bản nháp lên Core"


async def test_natural_language_agreement_creates_project_on_core_once(
    test_db, uuid_user, monkeypatch
):
    sid = await seed(test_db, uuid_user, monkeypatch)
    all_fields = [
        *({"field_id": k, "value": v, "status": "SET"} for k, v in FACTS.items()),
        *({"field_id": f, "status": "SKIPPED"} for f in OPTIONAL_ORDER),
    ]
    with models({"facts": all_fields}):
        preview_turn = await turn(test_db, uuid_user, sid, "Đủ hết 12 trường", "all-12")
    assert preview_turn.state["stage"] == "READY_FOR_REVIEW"
    assert "Bản nháp dự án" in preview_turn.reply

    publisher = AsyncMock(return_value=PublishOutcome("SENT", "BROKER_ACK"))
    monkeypatch.setattr("app.messaging.broker.publish_create_project_and_jobs", publisher)

    # Natural agreement ("Đồng ý, tạo lên Core đi") publishes directly to Core once.
    with models({"mode": "create_project"}):
        created = await turn(test_db, uuid_user, sid, "Đồng ý, tạo bản nháp lên Core đi", "agree-1")
        again = await turn(test_db, uuid_user, sid, "Tạo đi nhé", "agree-2")

    assert publisher.await_count == 1
    assert "Đã gửi yêu cầu tạo bản nháp dự án lên Core" in created.reply
    assert "Đã gửi yêu cầu tạo bản nháp dự án lên Core" in again.reply
    state = await ProjectDraftService(test_db, uuid_user).get_state(sid)
    assert state.stage == "CONFIRMED_DRAFT"
    assert await actions_for_messages(test_db, uuid_user, sid, [preview_turn.message_id]) == {}


async def test_select_all_and_echoed_facts_do_not_crash_or_reject_choices(
    test_db, uuid_user, monkeypatch
):
    sid = await seed(test_db, uuid_user, monkeypatch)
    options = [
        "Trang chủ giới thiệu thương hiệu",
        "Trang sản phẩm chi tiết",
        "Trang liên hệ và đăng ký ưu đãi",
    ]
    with models(
        {"proposal": {"field_id": "deliverables", "options": [{"value": v} for v in options]}}
    ):
        proposed = await turn(test_db, uuid_user, sid, "Gợi ý cho tôi đi nhé", "prop")
    batch_id = proposed.state["suggestions"][0]["choice_batch_id"]

    # Model sends all=True + labels=["A","B","C"] AND redundantly echoes chosen option text into facts.
    with models(
        {
            "mode": "select",
            "facts": [
                {
                    "field_id": "deliverables",
                    "value": ", ".join(options),
                    "status": "SET",
                    "kind": "update",
                }
            ],
            "selection": {
                "action": "choose",
                "field_id": "deliverables",
                "batch_id": batch_id,
                "labels": ["A", "B", "C"],
                "all": True,
                "expected_count": 3,
            },
        }
    ):
        chosen = await turn(test_db, uuid_user, sid, "Tôi chọn cả 3 đề xuất của bạn nhé.", "choose")

    assert chosen.state["slots"]["deliverables"]["status"] == "SET"
    assert chosen.state["slots"]["deliverables"]["provenance"] == "AI_SUGGESTED"
    assert "✅ **Đã ghi nhận:**" in chosen.reply and "⚠️" not in chosen.reply


def test_space_separated_budget_is_not_redacted_as_phone_number():
    from app.privacy.gate import clean

    for sample in ("10 000 000 nhé.", "15.000.000", "20,000,000", "10000000"):
        cleaned, counts = clean(sample, source="project draft message", is_file=False)
        assert "[PHONE]" not in cleaned
        assert counts.get("phone", 0) == 0
    # Real Vietnamese phone numbers are still redacted.
    phone_cleaned, phone_counts = clean(
        "091 234 56 78", source="project draft message", is_file=False
    )
    assert "[PHONE]" in phone_cleaned and phone_counts["phone"] == 1
