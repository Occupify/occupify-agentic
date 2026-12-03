"""View intent is separate from final approval; isolated M4 regression boundaries."""

import json
from unittest.mock import patch

import pytest
from pydantic_ai.messages import UserPromptPart

from app.core.errors import AppError
from app.db.repositories.chat import ChatRepository
from app.db.repositories.project_draft_review import ProjectDraftReviewRepository
from app.features.project_drafts.service import ProjectDraftService
from tests.unit.test_project_drafts_review import FACTS, facts, models, ready, seed, turn

INVITATION = "Bạn có muốn xem bản nháp tổng hợp không?"


async def collected(db, user, monkeypatch):
    sid = await seed(db, user, monkeypatch)
    with models(facts()):
        result = await turn(db, user, sid)
    return sid, result


async def test_offer_replay_and_new_readonly_turn_do_not_repeat_or_compose(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    calls, compositions = [], []
    with models(facts(), calls=calls, inputs=compositions):
        first = await turn(test_db, mock_user, sid)
        replay = await turn(test_db, mock_user, sid)
    assert first.reply == replay.reply and len(calls) == 1 and not compositions
    assert INVITATION not in first.reply and first.state["stage"] == "COLLECTING"
    assert "giá khởi điểm" in first.reply.lower() and "tùy chọn" in first.reply.lower()
    assert all(first.state["slots"][f]["status"] == "SET" for f in FACTS)
    with models({"mode": "progress"}, inputs=compositions):
        progress = await turn(test_db, mock_user, sid, "Cho tôi xem tiến độ", "progress")
    assert INVITATION not in progress.reply and not compositions
    assert "giá khởi điểm" in progress.reply.lower() and "tùy chọn" in progress.reply.lower()
    assert progress.state["revision"] == first.state["revision"]
    assert FACTS["title"] in progress.reply and progress.state["active_preview"] is None


@pytest.mark.parametrize("mode", ["advice", "explain"])
async def test_question_answer_is_preserved_without_unrequested_preview(
    test_db, mock_user, monkeypatch, mode
):
    sid, _ = await collected(test_db, mock_user, monkeypatch)
    inputs = []
    with models({"mode": mode, "advice": "Có thể dùng hình ảnh sản phẩm rõ nét."}, inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Tư vấn hình ảnh giúp tôi", mode)
    assert "Có thể dùng hình ảnh sản phẩm rõ nét." in result.reply
    assert not inputs and result.state["description_candidate"] is None
    assert result.state["active_confirmation"] is None


@pytest.mark.parametrize(
    "message",
    [
        "Cho tôi xem bản xem trước",
        "Gửi tôi bản tổng hợp",
        "Xem lại dự án",
        "Được",
        "Ừ xem đi",
        "Gửi tôi xem nhé",
    ],
)
async def test_model_interpreted_natural_view_request_uses_committed_facts_not_final_approval(
    test_db, mock_user, monkeypatch, message
):
    sid, before = await collected(test_db, mock_user, monkeypatch)
    calls, compositions = [], []
    with models({"mode": "preview", "view_requested": True}, calls=calls, inputs=compositions):
        result = await turn(test_db, mock_user, sid, message, "view")
        replay = await turn(test_db, mock_user, sid, message, "view")
    assert len(calls) == len(compositions) == 1 and result.reply == replay.reply
    payload = json.loads(
        next(p.content for p in calls[0][-1].parts if isinstance(p, UserPromptPart))
    )
    assert payload["current_message"] == message
    assert (
        result.state["stage"] == "READY_FOR_REVIEW" and result.state["active_confirmation"] is None
    )
    assert result.state["revision"] == before.state["revision"] + 1
    assert "Mô tả đầy đủ:" in result.reply and "Tạo bản nháp lên Core" in result.reply


async def test_view_deferred_preserves_unset_optional_and_allows_explicit_view_later(
    test_db, mock_user, monkeypatch
):
    sid, before = await collected(test_db, mock_user, monkeypatch)
    inputs = []
    with models({"view_deferred": True}, inputs=inputs):
        deferred = await turn(test_db, mock_user, sid, "Để sau nhé", "defer")
    assert deferred.state["slots"] == before.state["slots"] and not inputs
    assert deferred.state["revision"] == before.state["revision"]
    assert deferred.state["slots"]["start_price"]["status"] == "UNSET"
    with models({"mode": "progress"}, inputs=inputs):
        progress = await turn(test_db, mock_user, sid, "Tiến độ", "progress")
    assert INVITATION not in progress.reply and not inputs
    with models({"mode": "preview"}, inputs=inputs):
        shown = await turn(test_db, mock_user, sid, "Bây giờ gửi bản tổng hợp", "view")
    assert shown.state["stage"] == "READY_FOR_REVIEW" and len(inputs) == 1


async def test_explicit_view_with_missing_required_is_progress_not_composition(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    inputs = []
    with models(facts({"title": "Only title"}, view=True), inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Tên Only title, cho tôi xem", "view")
    assert not inputs and result.state["active_preview"] is None
    assert "còn thiếu" in result.reply.lower() and "Only title" in result.reply


async def test_delivery_failure_reserves_offer_but_does_not_claim_delivered_or_retry_model(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    calls, inputs = [], []

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic save failure")

    with models(facts(), calls=calls, inputs=inputs):
        with patch.object(ChatRepository, "save_turn", fail), pytest.raises(AppError):
            await turn(test_db, mock_user, sid)
        repo = ProjectDraftReviewRepository(test_db, mock_user)
        state = await repo.get(sid)
        assert (await repo.optional_walk_context(sid))["status"] == "pending"
        assert await repo.view_offer_status(state) == "none"
        result = await turn(test_db, mock_user, sid)
        assert INVITATION not in result.reply and len(calls) == 1 and not inputs
        assert "giá khởi điểm" in result.reply.lower() and "tùy chọn" in result.reply.lower()
        assert (await repo.optional_walk_context(sid))["status"] == "delivered"


async def test_fact_edit_invalidates_preview_and_reasks_unset_optional_without_composing(
    test_db, mock_user, monkeypatch
):
    sid, old, _ = await ready(test_db, mock_user, monkeypatch)
    inputs = []
    with models(facts({"title": "New shoe site"}), inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Sửa tên thành New shoe site", "edit")
    assert not inputs and result.state["stage"] == "COLLECTING"
    assert result.state["active_preview"] is None and result.state["description_candidate"] is None
    assert result.state["revision"] == old.revision + 1
    assert "✅ **Đã ghi nhận:** Tên dự án — New shoe site" in result.reply
    with pytest.raises(AppError):
        await turn(
            test_db,
            mock_user,
            sid,
            "XÁC NHẬN BẢN NHÁP " + old.active_preview.confirmation_code,
            "stale",
        )
    assert (
        await ProjectDraftService(test_db, mock_user).get_state(sid)
    ).active_confirmation is None


async def test_existing_preview_progress_does_not_reprint_full_draft_unless_requested(
    test_db, mock_user, monkeypatch
):
    sid, old, _ = await ready(test_db, mock_user, monkeypatch)
    inputs = []
    with models({"mode": "progress"}, inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Cho tôi xem tiến độ", "progress")
    assert not inputs and result.state["revision"] == old.revision
    assert result.state["active_preview"]["content_hash"] == old.active_preview.content_hash
    assert "Thông tin hiện tại:" in result.reply and "Mô tả đầy đủ:" not in result.reply


@pytest.mark.parametrize("stream", [False, True])
async def test_http_sse_invite_then_natural_view_does_not_confirm(
    client, test_db, mock_user, monkeypatch, stream
):
    sid = await seed(test_db, mock_user, monkeypatch)
    calls, inputs = [], []
    with models(facts(), calls=calls, inputs=inputs):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={
                "sessionId": sid,
                "message": "Thông tin chính của dự án",
                "clientMessageId": "facts",
            },
        )
    assert response.status_code == 200 and len(calls) == 1 and not inputs
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.stage == "COLLECTING" and state.active_preview is None
    with models({"mode": "preview", "view_requested": True}, calls=calls, inputs=inputs):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"sessionId": sid, "message": "Ừ gửi tôi xem nhé", "clientMessageId": "view"},
        )
    assert response.status_code == 200 and len(calls) == 2 and len(inputs) == 1
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.stage == "READY_FOR_REVIEW" and state.active_preview.display_message_id
    assert state.active_confirmation is None
    if stream:
        assert "event: delta" in response.text and "event: error" not in response.text
