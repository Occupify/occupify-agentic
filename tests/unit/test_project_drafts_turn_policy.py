"""Owner-approved current view, optional walk and clean immutable preview boundaries."""

import json
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.db.models import ProjectDraftPreview, ProjectDraftTurnReceipt
from app.db.repositories.chat import ChatRepository
from app.features.project_drafts.service import ProjectDraftService
from tests.unit.test_project_drafts_review import facts, models, seed, turn

ORDER = [
    "start_price",
    "experience_level",
    "start_date",
    "end_date",
    "due_date",
    "audience",
    "exclusions",
]
INVITATION = "Bạn có muốn xem bản nháp tổng hợp không?"


async def collected(db, user, monkeypatch):
    sid = await seed(db, user, monkeypatch)
    with models(facts()):
        result = await turn(db, user, sid)
    return sid, result


async def latest(db, sid, user):
    state = await ProjectDraftService(db, user).get_state(sid)
    rows = (
        await db.scalars(
            select(ProjectDraftTurnReceipt)
            .where(ProjectDraftTurnReceipt.draft_id == state.draft_id)
            .order_by(ProjectDraftTurnReceipt.created_at.desc())
        )
    ).all()
    return next(r for r in rows if r.outcome_metadata.get("run_id"))


async def test_required_then_optional_walk_all_seven_then_auto_preview(
    test_db, mock_user, monkeypatch
):
    sid, first = await collected(test_db, mock_user, monkeypatch)
    assert "Bản nháp dự án" not in first.reply
    seen = []
    result = first
    for n in range(7):
        receipt = await latest(test_db, sid, mock_user)
        walk = receipt.outcome_metadata["optional_walk"]
        seen.append(walk["question"])
        assert walk["question"] == ORDER[n]
        assert "tùy chọn" in (first.reply if n == 0 else result.reply).lower()
        with models({"facts": [{"field_id": ORDER[n], "status": "SKIPPED"}]}):
            result = await turn(test_db, mock_user, sid, f"Bỏ qua {ORDER[n]}", f"skip-{n}")
    assert seen == ORDER
    assert result.state["stage"] == "READY_FOR_REVIEW"
    assert result.state["active_preview"] is not None
    assert (
        "Bản nháp dự án" in result.reply
        and "Bạn có muốn tạo bản nháp dự án này lên hệ thống (Core) không?" in result.reply
    )
    assert all(result.state["slots"][f]["status"] == "SKIPPED" for f in ORDER)


async def test_price_answer_after_old_view_and_dual_offer_never_carries_legacy_view_flag(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    with models({"mode": "preview"}):
        await turn(test_db, mock_user, sid, "Cho tôi xem preview", "old-view")
    with models(facts()):
        await turn(test_db, mock_user, sid, "Thông tin chính", "required")
    compositions = []
    # An unscoped historical boolean cannot substitute a current-turn structured intent.
    with models(
        {"facts": [{"field_id": "start_price", "value": "10000000"}], "view_requested": True},
        inputs=compositions,
    ):
        result = await turn(
            test_db,
            mock_user,
            sid,
            "Giá khởi điểm của project là 10 triệu việt nam đồng nhé.",
            "price",
        )
    assert not compositions and result.state["active_preview"] is None
    assert result.state["slots"]["start_price"]["value"] == "10000000"
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["optional_walk"][
        "question"
    ] == "experience_level"


@pytest.mark.parametrize("stream", [False, True])
async def test_explicit_current_view_http_sse_clean_preview_and_mixed_update(
    test_db, mock_user, monkeypatch, client, stream
):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    calls = []
    inputs = []
    with models(
        {"facts": [{"field_id": "start_price", "value": "10000000"}], "view_action": "request_now"},
        calls=calls,
        inputs=inputs,
    ):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={
                "sessionId": sid,
                "message": "Giá10triệu, gửi tôi bản tổng hợp luôn nhé",
                "clientMessageId": "view",
            },
        )
    assert response.status_code == 200 and len(calls) == len(inputs) == 1
    if stream:
        assert "event: error" not in response.text
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.stage == "READY_FOR_REVIEW" and state.active_confirmation is None
    row = await test_db.get(ProjectDraftPreview, (state.draft_id, 1))
    assert row.snapshot["content"]["render_version"] == 2
    message = await latest(test_db, sid, mock_user)
    assert message.outcome_metadata["view_decision"]["enabled"] is True
    body = json.loads(row.snapshot["content"]["body_json"])
    assert body["startPrice"] == 10000000 and body["period"] == "FIXED"


async def test_explicit_preview_request_works_on_demand_even_before_all_optional_done(
    test_db, mock_user, monkeypatch
):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    with models({"view_action": "request_now"}):
        shown = await turn(test_db, mock_user, sid, "Cho tôi xem bản nháp luôn nhé", "view-now")
    assert shown.state["active_preview"] is not None
    assert "Bản nháp dự án" in shown.reply


@pytest.mark.parametrize("bad_id", ["foreign-offer", "stale-offer"])
async def test_forged_view_offer_does_not_compose(test_db, mock_user, monkeypatch, bad_id):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    inputs = []
    with models({"view_action": "accept_offer", "view_offer_receipt_id": bad_id}, inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Ừ", "bad-offer")
    assert not inputs and result.state["active_preview"] is None
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["view_decision"][
        "enabled"
    ] is False


async def test_delivery_failure_does_not_advance_walk_replay_has_no_extra_model(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    calls = []

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic delivery error")

    with models(facts(), calls=calls):
        with patch.object(ChatRepository, "save_turn", fail), pytest.raises(AppError):
            await turn(test_db, mock_user, sid)
        receipt = await latest(test_db, sid, mock_user)
        assert receipt.outcome_metadata["optional_walk"]["question"] == "start_price"
        result = await turn(test_db, mock_user, sid)
    assert len(calls) == 1 and result.state["active_preview"] is None
    assert (await latest(test_db, sid, mock_user)).execution_status == "DELIVERED"


async def test_no_implicit_period_or_unaccepted_ai_detail_but_broad_user_facts_survive(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    output = {
        "facts": [
            {"field_id": "title", "value": "Landing page"},
            {"field_id": "overview", "value": "Landing page quảng bá sản phẩm"},
            {"field_id": "period", "value": "FIXED", "kind": "inferred"},
            {"field_id": "deliverables", "value": "Landing page quảng bá sản phẩm"},
            {"field_id": "audience", "value": "Khách thể thao", "kind": "suggestion"},
        ],
        "proposal": {
            "field_id": "deliverables",
            "options": [{"value": "Hero, bộ sưu tập, liên hệ"}],
        },
    }
    with models(output):
        result = await turn(
            test_db,
            mock_user,
            sid,
            "Tôi muốn landing page quảng bá sản phẩm; gợi ý chi tiết giúp tôi",
            "scope",
        )
    assert result.state["slots"]["period"]["status"] == "UNSET"
    assert result.state["slots"]["audience"]["status"] == "UNSET"
    assert result.state["slots"]["deliverables"]["value"] == "Landing page quảng bá sản phẩm"
    assert "Đề xuất cho Sản phẩm bàn giao" in result.reply


async def test_clean_preview_preserves_exact_description_and_hides_internal_sources(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    description = "Landing page quảng bá; không bán hàng hoặc thanh toán."
    with models(facts(), description=description):
        await turn(test_db, mock_user, sid)
    with models({"mode": "preview"}, description=description):
        shown = await turn(test_db, mock_user, sid, "Gửi tôi bản tổng hợp", "preview")
    assert description in shown.reply and "Cách tính giá:** Trọn gói" in shown.reply
    assert shown.reply.count("Tên dự án:") == 1
    for internal in [
        "Hash:",
        "revision ",
        "Nguồn đã ghi nhận",
        "Nguyên văn nguồn",
        "startPrice:",
        "dueDate:",
    ]:
        assert internal not in shown.reply
    assert "Tạo bản nháp lên Core" in shown.reply
    row = await test_db.get(ProjectDraftPreview, (shown.state["draft_id"], 1))
    assert json.loads(row.snapshot["content"]["body_json"])["description"] == description


async def test_legacy_preview_render_display_confirm_export_and_replay_remain_compatible(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.preview import snapshot_content
    from tests.unit.test_project_drafts_review import confirm

    sid = await seed(test_db, mock_user, monkeypatch)

    def legacy_content(*args):
        return snapshot_content(*args, render_version=1)

    with models(facts(), description="Legacy description"):
        await turn(test_db, mock_user, sid)
    with (
        models({"mode": "preview"}, description="Legacy description"),
        patch("app.features.project_drafts.review.snapshot_content", legacy_content),
    ):
        shown = await turn(test_db, mock_user, sid, "Gửi bản tổng hợp", "legacy-view")
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert "Hash:" in shown.reply and "Nguyên văn nguồn" in shown.reply
    row = await test_db.get(ProjectDraftPreview, (state.draft_id, 1))
    assert "render_version" not in row.snapshot["content"]
    await confirm(test_db, mock_user, sid, state)
    exported = await ProjectDraftService(test_db, mock_user).export_confirmed_payload(sid)
    assert exported.request_body_json == row.snapshot["content"]["body_json"]


def test_filtered_inference_and_unaccepted_detail_are_ignored_in_trace(monkeypatch):
    from app.features.project_drafts.schemas import DraftState
    from app.features.project_drafts.trace import ExecutionTrace, observe_validation, trace_scope
    from app.features.project_drafts.understanding import Understanding

    events = []
    monkeypatch.setattr(
        "app.features.project_drafts.trace.trace_event",
        lambda name, **data: events.append((name, data)),
    )
    state = DraftState.new("d", "s", "o")
    output = Understanding(facts=[{"field_id": "period", "value": "FIXED", "kind": "inferred"}])
    with trace_scope(ExecutionTrace("o", "s")):
        observe_validation(state, state, output, [], {})
    assert events[0][1]["candidates"][0]["outcome"] == "ignored"


async def test_partial_answer_then_defer_keeps_price_and_continues_asking_remaining(
    test_db, mock_user, monkeypatch
):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    with models(
        {"facts": [{"field_id": "start_price", "value": "10000000"}], "optional_deferred": True}
    ):
        result = await turn(
            test_db, mock_user, sid, "Giá10triệu, phần bổ sung còn lại để sau nhé", "partial-defer"
        )
    assert result.state["slots"]["start_price"]["value"] == "10000000"
    assert all(result.state["slots"][f]["status"] == "UNSET" for f in ORDER[1:])
    assert result.state["active_preview"] is None
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["optional_walk"][
        "question"
    ] == "experience_level"


async def test_multiple_optional_values_skip_set_and_preserve_pending_date_until_resolved(
    test_db, mock_user, monkeypatch
):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    with models(
        {
            "facts": [
                {"field_id": "start_price", "value": "10000000"},
                {"field_id": "experience_level", "value": "EXPERT"},
                {"field_id": "start_date", "value": "1/1/2027"},
            ]
        }
    ):
        result = await turn(
            test_db, mock_user, sid, "Giá10triệu, chuyên gia, bắt đầu1/1/2027", "multi"
        )
    assert result.state["slots"]["start_date"]["pending_date"]["day"] == "2027-01-01"
    assert result.state["slots"]["start_date"]["status"] == "UNSET"
    # Pending start_date stays unresolved and is asked for time/skip before moving on.
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["optional_walk"][
        "question"
    ] == "start_date"
    with models({"facts": [{"field_id": "start_date", "value": "1/1/2027 10:30"}]}):
        returned = await turn(test_db, mock_user, sid, "Bổ sung bắt đầu1/1/2027 10:30", "return")
    assert returned.state["slots"]["start_date"]["value"] == "2027-01-01T10:30:00"
    assert returned.state["slots"]["start_date"]["pending_date"] is None
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["optional_walk"][
        "question"
    ] == "end_date"


async def test_empty_turn_does_not_advance_or_mark_future_fields_asked(
    test_db, mock_user, monkeypatch
):
    sid, first = await collected(test_db, mock_user, monkeypatch)
    with models({}):
        empty = await turn(test_db, mock_user, sid, "   ", "empty")
    walk = (await latest(test_db, sid, mock_user)).outcome_metadata["optional_walk"]
    assert walk["question"] is None and walk["completed"] == []
    assert (
        walk["retained_question"] == "start_price" and empty.state["slots"] == first.state["slots"]
    )
    with models({"facts": [{"field_id": "start_price", "status": "SKIPPED"}]}):
        await turn(test_db, mock_user, sid, "Bỏ qua giá khởi điểm", "continue")
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["optional_walk"][
        "question"
    ] == "experience_level"


async def test_explicit_skip_only_changes_named_field(test_db, mock_user, monkeypatch):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    with models({"facts": [{"field_id": "start_price", "status": "SKIPPED"}]}):
        result = await turn(test_db, mock_user, sid, "Bỏ qua giá khởi điểm nhé", "skip-price")
    assert result.state["slots"]["start_price"]["status"] == "SKIPPED"
    assert all(result.state["slots"][f]["status"] == "UNSET" for f in ORDER[1:])
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["optional_walk"][
        "question"
    ] == "experience_level"


async def test_prior_view_offer_after_fact_edit_cannot_authorize_acceptance(
    test_db, mock_user, monkeypatch
):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    with models({"optional_deferred": True}):
        await turn(test_db, mock_user, sid, "Bổ sung để sau", "defer")
    old = await latest(test_db, sid, mock_user)
    with models(facts({"title": "Updated title"})):
        await turn(test_db, mock_user, sid, "Sửa tên thành Updated title", "edit")
    inputs = []
    with models(
        {"mode": "preview", "view_action": "accept_offer", "view_offer_receipt_id": old.id},
        inputs=inputs,
    ):
        result = await turn(test_db, mock_user, sid, "Ừ", "stale-accept")
    assert not inputs and result.state["active_preview"] is None
    assert result.state["slots"]["title"]["value"] == "Updated title"


async def test_pending_question_stays_reserved_across_other_request_and_recovery(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic missing chat save")

    calls = []
    with models(facts(), calls=calls):
        with patch.object(ChatRepository, "save_turn", fail), pytest.raises(AppError):
            await turn(test_db, mock_user, sid)
    with models({}):
        other = await turn(test_db, mock_user, sid, "Tiến độ hiện tại", "other")
    assert "Nếu muốn, bạn có thể bổ sung" not in other.reply
    from app.db.repositories.project_drafts import ProjectDraftRepository

    repo = ProjectDraftRepository(test_db, mock_user)
    assert (await repo.optional_walk_context(sid))["status"] == "pending"
    with models(facts(), calls=calls):
        recovered = await turn(test_db, mock_user, sid)
    assert len(calls) == 1 and "giá khởi điểm" in recovered.reply.lower()
    context = await repo.optional_walk_context(sid)
    assert context["status"] == "delivered" and context["question"] == "start_price"
    with models({"facts": [{"field_id": "start_price", "status": "SKIPPED"}]}):
        await turn(test_db, mock_user, sid, "Bỏ qua giá khởi điểm", "after-recovery")
    assert (await repo.optional_walk_context(sid))["question"] == "experience_level"


async def test_raw_interpretation_and_backend_view_decision_stay_distinct_in_trace(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.trace import owned_runs

    sid, _ = await collected(test_db, mock_user, monkeypatch)
    with models(
        {"view_requested": True, "facts": [{"field_id": "start_price", "value": "10000000"}]}
    ):
        result = await turn(test_db, mock_user, sid, "Giá10triệu", "trace-price")
    receipt = await latest(test_db, sid, mock_user)
    detail = owned_runs(mock_user.user_id, sid, receipt.outcome_metadata["run_id"])[0]
    raw = next(e for e in detail["events"] if e["event"] == "understanding.completed")
    resolved = next(e for e in detail["events"] if e["event"] == "view.intent_resolved")
    assert raw["payload"]["output"]["view_requested"] is True
    assert resolved["payload"]["enabled"] is False
    assert result.state["active_preview"] is None


async def test_offer_acceptance_after_intervening_advice_is_not_last_delivered_offer(
    test_db, mock_user, monkeypatch
):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    with models({"optional_deferred": True}):
        await turn(test_db, mock_user, sid, "Phần bổ sung để sau", "defer-view")
    offer = await latest(test_db, sid, mock_user)
    with models({"mode": "advice", "advice": "Hình ảnh rõ nét giúp giới thiệu sản phẩm."}):
        await turn(test_db, mock_user, sid, "Tư vấn ảnh sản phẩm nhé", "advice-between")
    inputs = []
    with models({"view_action": "accept_offer", "view_offer_receipt_id": offer.id}, inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Ừ", "ambiguous-yes")
    assert not inputs and result.state["active_preview"] is None
    assert (await latest(test_db, sid, mock_user)).outcome_metadata["view_decision"][
        "reason"
    ] == "offer_not_current_or_delivered"


async def test_unreleased_view_offer_is_not_authority_to_view(test_db, mock_user, monkeypatch):
    sid, _ = await collected(test_db, mock_user, monkeypatch)

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic view offer save failure")

    with (
        models({"optional_deferred": True}),
        patch.object(ChatRepository, "save_turn", fail),
        pytest.raises(AppError),
    ):
        await turn(test_db, mock_user, sid, "Bổ sung để sau", "pending-view")
    offer = await latest(test_db, sid, mock_user)
    assert offer.execution_status == "COMMITTED" and offer.message_id is None
    inputs = []
    with models({"view_action": "accept_offer", "view_offer_receipt_id": offer.id}, inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Ừ", "pending-accept")
    assert not inputs and result.state["active_preview"] is None

    receipt = await latest(test_db, sid, mock_user)
    assert receipt.outcome_metadata["optional_walk"]["transition"] is None


def test_unknown_preview_render_version_is_not_silently_interpreted_as_legacy():
    from app.features.project_drafts.preview import render_preview

    with pytest.raises(ValueError, match="UNKNOWN_PREVIEW_RENDER_VERSION"):
        render_preview({"render_version": 99}, 1, 2, "a" * 64, "A" * 16)
