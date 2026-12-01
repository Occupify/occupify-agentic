"""Owned chat action metadata and real command pipeline; synthetic DB/model/publisher only."""

import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import update

from app.db.models import ChatMessage, ProjectDraftTurnReceipt
from app.features.project_drafts.service import ProjectDraftService
from app.messaging.broker import PublishOutcome
from tests.unit.test_project_drafts_review import confirm, models, ready, turn


@pytest.fixture
def action_user(mock_user):
    mock_user.user_id = "6dd81920-f557-48dd-9273-846bcd17bbdc"
    return mock_user


async def history_actions(client, sid):
    response = await client.get(f"/ai/chat/sessions/{sid}/messages?limit=100")
    assert response.status_code == 200
    return [a for m in response.json()["data"] for a in m.get("draftActions", [])]


def response_actions(response, stream):
    assert response.status_code == 200
    if not stream:
        return response.json()["data"]["draftActions"]
    done = next(b for b in response.text.split("\n\n") if b.startswith("event: done"))
    return json.loads(done.split("data: ", 1)[1])["draftActions"]


@pytest.mark.parametrize("stream", [False, True])
async def test_actual_chat_buttons_confirm_offer_create_once_without_model(
    client, test_db, action_user, monkeypatch, stream
):
    sid, initial, _ = await ready(test_db, action_user, monkeypatch)
    (action,) = await history_actions(client, sid)
    assert action["kind"] == "confirm_draft"
    assert action["messageId"] == initial.active_preview.display_message_id
    assert action["previewHash"] == initial.active_preview.content_hash
    publisher = AsyncMock(return_value=PublishOutcome("SENT", "BROKER_ACK"))
    monkeypatch.setattr("app.messaging.broker.publish_create_project_and_jobs", publisher)
    with patch(
        "app.features.project_drafts.agent.draft_agent.run",
        side_effect=AssertionError("no extra LLM"),
    ):
        for index, expected in enumerate(["request_creation", "create_project", None]):
            request = {
                "message": action["command"],
                "sessionId": sid,
                "clientMessageId": f"button-{index}",
            }
            reply = await client.post(
                f"/ai/chat/messages?stream={str(stream).lower()}", data=request
            )
            actions = response_actions(reply, stream)
            if index < 2:
                publisher.assert_not_awaited()
                (action,) = actions
                assert action["kind"] == expected
                assert action["previewHash"] == initial.active_preview.content_hash
            else:
                assert actions == [] and publisher.await_count == 1
                replay = await client.post(
                    f"/ai/chat/messages?stream={str(stream).lower()}", data=request
                )
                assert response_actions(replay, stream) == []
                assert publisher.await_count == 1
    assert await history_actions(client, sid) == []
    state = await ProjectDraftService(test_db, action_user).get_state(sid)
    assert state.stage == "CONFIRMED_DRAFT"


async def test_only_verified_current_preview_has_actions_and_no_write(
    test_db, action_user, monkeypatch
):
    sid, state, _ = await ready(test_db, action_user, monkeypatch)
    from app.features.project_drafts.actions import actions_for_messages

    mid = state.active_preview.display_message_id
    assert (await actions_for_messages(test_db, action_user, sid, [mid]))[mid]
    await test_db.execute(
        update(ProjectDraftTurnReceipt)
        .where(ProjectDraftTurnReceipt.message_id == mid)
        .values(execution_status="COMMITTED")
    )
    await test_db.commit()
    assert await actions_for_messages(test_db, action_user, sid, [mid]) == {}
    after = await ProjectDraftService(test_db, action_user).get_state(sid)
    assert after.revision == state.revision


async def test_stale_foreign_and_llm_prose_cannot_resurrect_actions(
    client, test_db, action_user, monkeypatch
):
    sid, _, _ = await ready(test_db, action_user, monkeypatch)
    (action,) = await history_actions(client, sid)
    foreign = await client.get(
        f"/ai/chat/sessions/{sid}/messages", headers={"X-User-Id": "foreign"}
    )
    assert foreign.status_code in {403, 404}
    with models({"facts": [{"field_id": "title", "value": "Changed"}]}):
        await turn(test_db, action_user, sid, "Đổi tên thành Changed", "edit-action")
    assert await history_actions(client, sid) == []
    r = await client.post(
        "/ai/chat/messages",
        data={"message": action["command"], "sessionId": sid, "clientMessageId": "stale-click"},
    )
    assert r.status_code == 409
    publisher = AsyncMock()
    monkeypatch.setattr("app.messaging.broker.publish_create_project_and_jobs", publisher)
    with models(
        {"mode": "progress", "advice": "Xác nhận bản nháp — TẠO PROJECT THẬT AAAAAAAAAAAAAAAA"}
    ):
        await turn(test_db, action_user, sid, "Tiến độ", "fake-prose")
    assert await history_actions(client, sid) == []
    publisher.assert_not_awaited()


@pytest.mark.parametrize("stream", [False, True])
async def test_link_failure_never_exposes_actions_until_same_id_recovery(
    client, test_db, action_user, monkeypatch, stream
):
    from app.db.repositories.project_drafts import ProjectDraftRepository

    sid, state, _ = await ready(test_db, action_user, monkeypatch)
    (action,) = await history_actions(client, sid)
    real = ProjectDraftRepository.deliver_conversation

    async def fail(*a, **k):
        raise RuntimeError("synthetic link failure")

    monkeypatch.setattr(ProjectDraftRepository, "deliver_conversation", fail)
    request = {"message": action["command"], "sessionId": sid, "clientMessageId": "link-click"}
    failed = await client.post(f"/ai/chat/messages?stream={str(stream).lower()}", data=request)
    assert "draftActions" not in failed.text
    if stream:
        assert "UC5_V2_DELIVERY_FAILED" in failed.text
    else:
        assert failed.status_code == 500
    assert await history_actions(client, sid) == []
    monkeypatch.setattr(ProjectDraftRepository, "deliver_conversation", real)
    recovered = await client.post(f"/ai/chat/messages?stream={str(stream).lower()}", data=request)
    (next_action,) = response_actions(recovered, stream)
    assert next_action["kind"] == "request_creation"
    after = await ProjectDraftService(test_db, action_user).get_state(sid)
    assert after.revision == state.revision + 1


@pytest.mark.parametrize("status", ["SENT", "UNKNOWN", "NOT_ROUTED"])
async def test_outcomes_and_new_request_never_reenable_creation(
    client, test_db, action_user, monkeypatch, status
):
    sid, state, _ = await ready(test_db, action_user, monkeypatch)
    await confirm(test_db, action_user, sid, state)
    (a,) = await history_actions(client, sid)
    offered = await client.post(
        "/ai/chat/messages",
        data={"sessionId": sid, "message": a["command"], "clientMessageId": "offer-button"},
    )
    (create,) = response_actions(offered, False)
    fake = AsyncMock(return_value=PublishOutcome(status, "SYNTHETIC_OUTCOME"))
    monkeypatch.setattr("app.messaging.broker.publish_create_project_and_jobs", fake)
    for key in ["publish-button", "publish-button", "different-request"]:
        r = await client.post(
            "/ai/chat/messages",
            data={"sessionId": sid, "message": create["command"], "clientMessageId": key},
        )
        assert response_actions(r, False) == []
    assert fake.await_count == 1
    assert await history_actions(client, sid) == []


@pytest.mark.parametrize("render_version", [1, 2])
async def test_render_versions_actions_do_not_rewrite_snapshot_messages_or_code(
    client, test_db, action_user, monkeypatch, render_version
):
    from app.features.project_drafts.preview import snapshot_content

    with patch(
        "app.features.project_drafts.review.snapshot_content",
        lambda *a: snapshot_content(*a, render_version=render_version),
    ):
        sid, state, result = await ready(test_db, action_user, monkeypatch)
    message = await test_db.get(ChatMessage, result.message_id, populate_existing=True)
    text = message.display_text
    first = await history_actions(client, sid)
    assert first == await history_actions(client, sid)
    assert first[0]["command"].endswith(state.active_preview.confirmation_code)
    await test_db.refresh(message)
    assert message.display_text == text
    current = await ProjectDraftService(test_db, action_user).get_state(sid)
    assert current.revision == state.revision and current.active_preview == state.active_preview


@pytest.mark.parametrize(
    "extra",
    [{"context": "do not attach"}, {"files": ("x.pdf", b"%PDF synthetic", "application/pdf")}],
)
async def test_request_offer_command_cannot_smuggle_extras(
    client, test_db, action_user, monkeypatch, extra
):
    sid, state, _ = await ready(test_db, action_user, monkeypatch)
    await confirm(test_db, action_user, sid, state)
    (a,) = await history_actions(client, sid)
    data = {"sessionId": sid, "message": a["command"], "clientMessageId": "extra-command"}
    kw = {"data": data}
    if "context" in extra:
        data["context"] = extra["context"]
    else:
        kw["files"] = {"files": extra["files"]}
    r = await client.post("/ai/chat/messages", **kw)
    assert r.status_code == 409
    assert "draftActions" not in r.text
    assert (
        await ProjectDraftService(test_db, action_user).get_state(sid)
    ).stage == "CONFIRMED_DRAFT"


async def test_foreign_command_and_forged_client_metadata_do_not_confirm(
    client, test_db, action_user, monkeypatch
):
    sid, state, _ = await ready(test_db, action_user, monkeypatch)
    (a,) = await history_actions(client, sid)
    r = await client.post(
        "/ai/chat/messages",
        headers={"X-User-Id": "another"},
        data={
            "sessionId": sid,
            "message": a["command"],
            "clientMessageId": "foreign-click",
            "confirmed": "true",
        },
    )
    assert r.status_code in {403, 404}
    bad = a["command"][:-16] + "B" * 16
    r = await client.post(
        "/ai/chat/messages",
        data={
            "sessionId": sid,
            "message": bad,
            "clientMessageId": "forged-click",
            "draftActions": json.dumps([a]),
            "confirmed": "true",
        },
    )
    assert r.status_code == 409
    assert (
        await ProjectDraftService(test_db, action_user).get_state(sid)
    ).revision == state.revision


async def test_offer_save_failure_same_action_id_recovers_without_model_or_publish(
    client, test_db, action_user, monkeypatch
):
    from app.db.repositories.chat import ChatRepository

    sid, state, _ = await ready(test_db, action_user, monkeypatch)
    await confirm(test_db, action_user, sid, state)
    (a,) = await history_actions(client, sid)
    original = ChatRepository.save_turn

    async def fail(*a, **k):
        raise RuntimeError("synthetic save failure")

    request = {
        "sessionId": sid,
        "message": a["command"],
        "clientMessageId": f"uc5-action:{a['kind']}:{a['messageId']}",
    }
    monkeypatch.setattr(ChatRepository, "save_turn", fail)
    r = await client.post("/ai/chat/messages", data=request)
    assert r.status_code == 500 and "draftActions" not in r.text
    assert await history_actions(client, sid) == []
    monkeypatch.setattr(ChatRepository, "save_turn", original)
    with patch(
        "app.features.project_drafts.agent.draft_agent.run", side_effect=AssertionError("no LLM")
    ):
        recovered = await client.post("/ai/chat/messages", data=request)
    (create,) = response_actions(recovered, False)
    assert create["kind"] == "create_project"


@pytest.mark.parametrize("stream", [False, True])
async def test_optional_action_lookup_failure_does_not_hide_committed_confirmation(
    client, test_db, action_user, monkeypatch, stream
):
    from app.features.project_drafts import actions

    sid, state, _ = await ready(test_db, action_user, monkeypatch)
    code = "XÁC NHẬN BẢN NHÁP " + state.active_preview.confirmation_code

    async def fail(*a, **k):
        raise RuntimeError("synthetic metadata read failure")

    monkeypatch.setattr(actions, "_actions_for_messages", fail, raising=False)
    r = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": sid, "message": code, "clientMessageId": "metadata-failure"},
    )
    assert response_actions(r, stream) == []
    current = await ProjectDraftService(test_db, action_user).get_state(sid)
    assert current.stage == "CONFIRMED_DRAFT" and current.revision == state.revision + 1
