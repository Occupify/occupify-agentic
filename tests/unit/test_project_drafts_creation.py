"""Explicit Core-create authorization with fake broker only, never a live producer."""

import asyncio
import json
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from pamqp.commands import Basic
from sqlalchemy import select, update

from app.db.models import ProjectDraftTurnReceipt
from app.features.project_drafts.service import ProjectDraftService
from app.messaging.broker import PublishOutcome
from tests.unit.test_project_drafts_review import FACTS, confirm, models, ready, turn


@pytest.fixture
def creator(mock_user, monkeypatch):
    monkeypatch.setattr(mock_user, "user_id", "6dd81920-f557-48dd-9273-846bcd17bbdc")
    return mock_user


async def creation_record(db, sid, user):
    state = await ProjectDraftService(db, user).get_state(sid)
    return await db.scalar(
        select(ProjectDraftTurnReceipt)
        .where(
            ProjectDraftTurnReceipt.draft_id == state.draft_id,
            ProjectDraftTurnReceipt.request_key.like("core-create:%"),
        )
        .execution_options(populate_existing=True)
    )


async def offered(db, user, monkeypatch, **kwargs):
    sid, state, _ = await ready(db, user, monkeypatch, **kwargs)
    await confirm(db, user, sid, state, policy=kwargs.get("policy"))
    result = await turn(
        db,
        user,
        sid,
        "YÊU CẦU TẠO PROJECT " + state.active_preview.confirmation_code,
        "offer",
        policy=kwargs.get("policy"),
    )
    row = await creation_record(db, sid, user)
    assert row and "TẠO PROJECT THẬT " in result.reply
    return sid, row.id, row.outcome_metadata["creation_code"]


async def test_confirmed_draft_only_offers_distinct_creation_and_publishes_exact_project_once(
    test_db, creator, monkeypatch
):
    from app.messaging import broker

    sent = []

    async def publish(payload, **kwargs):
        sent.append((payload, kwargs))
        return Basic.Ack(delivery_tag=1)

    fake = AsyncMock()
    fake.publish.side_effect = publish
    monkeypatch.setattr(broker, "is_broker_connected", lambda: True)
    monkeypatch.setattr(broker, "get_broker", lambda: fake)
    sid, request_id, code = await offered(
        test_db, creator, monkeypatch, values=FACTS | {"start_price": "9999999999.99"}
    )
    assert not sent
    before = await ProjectDraftService(test_db, creator).get_state(sid)
    first = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    again = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    repeated = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create-again")
    assert len(sent) == 1 and first.reply == again.reply
    payload, options = sent[0]
    event = json.loads(payload, parse_float=Decimal)
    assert event["eventId"] == request_id and event["userId"] == creator.user_id
    assert event["userEmail"] == creator.email and event["jobs"] == []
    assert event["project"]["startPrice"] == Decimal("9999999999.99")
    assert b'"startPrice":9999999999.99' in payload
    assert set(event["project"]) == {"title", "description", "period", "startPrice"}
    assert (
        options["routing_key"] == "agentic.project.create"
        and options["content_type"] == "application/json"
    )
    assert options["persist"] is True and options["message_id"] == request_id
    assert "Đã gửi yêu cầu" in first.reply and "Đã gửi yêu cầu" in repeated.reply
    row = await creation_record(test_db, sid, creator)
    assert row.outcome_metadata["core_status"] == "SENT"
    after = await ProjectDraftService(test_db, creator).get_state(sid)
    assert after.revision == before.revision and after.stage == "CONFIRMED_DRAFT"


@pytest.fixture
def publisher(monkeypatch):
    from app.messaging import broker

    fake = AsyncMock(return_value=PublishOutcome("SENT", "BROKER_ACK"))
    monkeypatch.setattr(broker, "publish_create_project_and_jobs", fake)
    return fake


@pytest.mark.parametrize(
    "message",
    [
        "đồng ý",
        '"TẠO PROJECT THẬT {code}"',
        "Nếu tôi nói TẠO PROJECT THẬT {code} thì sao?",
        "TẠO PROJECT THẬT {code} nhé",
        "XÁC NHẬN BẢN NHÁP {code}",
    ],
)
async def test_no_publish_from_view_agreement_quoted_or_embedded_creation_command(
    test_db, creator, monkeypatch, publisher, message
):
    from app.features.project_drafts.routing import DraftConflict

    sid, _, code = await offered(test_db, creator, monkeypatch)
    with models({"mode": "progress"}):
        try:
            result = await turn(test_db, creator, sid, message.format(code=code), "not-create")
            assert result.state["stage"] == "CONFIRMED_DRAFT"
        except DraftConflict:
            pass
    publisher.assert_not_awaited()


@pytest.mark.parametrize("sent", [False, True])
async def test_no_blind_retry_after_broker_return_or_chat_save_failure(
    test_db, creator, monkeypatch, publisher, sent
):
    from app.core.errors import AppError
    from app.db.repositories.chat import ChatRepository

    sid, _, code = await offered(test_db, creator, monkeypatch)
    publisher.return_value = (
        PublishOutcome("SENT", "BROKER_ACK")
        if sent
        else PublishOutcome("UNKNOWN", "PUBLISH_NOT_CONFIRMED")
    )
    original = ChatRepository.save_turn

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic chat persistence failure")

    monkeypatch.setattr(ChatRepository, "save_turn", fail)
    with pytest.raises(AppError) as failure:
        await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    assert failure.value.error_code == "UC5_V2_DELIVERY_FAILED"
    monkeypatch.setattr(ChatRepository, "save_turn", original)
    replay = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    repeat = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "again")
    assert publisher.await_count == 1
    assert ("Đã gửi yêu cầu" in replay.reply) == sent
    assert ("Đã gửi yêu cầu" in repeat.reply) if sent else ("chưa rõ" in repeat.reply)


async def test_provider_independent_command_exception_is_unknown_and_never_republished(
    test_db, creator, monkeypatch, publisher
):
    sid, _, code = await offered(test_db, creator, monkeypatch)
    publisher.side_effect = RuntimeError("synthetic publish exception")
    with pytest.raises(RuntimeError, match="synthetic publish exception"):
        await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    replay = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    assert "chưa rõ" in replay.reply
    assert publisher.await_count == 1
    assert (await creation_record(test_db, sid, creator)).outcome_metadata[
        "core_status"
    ] == "UNKNOWN"


async def test_preview_must_be_displayed_and_current_before_claim(
    test_db, creator, monkeypatch, publisher
):
    from app.features.project_drafts.creation import CreationRepository
    from app.features.project_drafts.routing import DraftConflict

    sid, _, code = await offered(test_db, creator, monkeypatch)
    state = await ProjectDraftService(test_db, creator).get_state(sid)
    preview_receipt = await test_db.scalar(
        select(ProjectDraftTurnReceipt).where(
            ProjectDraftTurnReceipt.draft_id == state.draft_id,
            ProjectDraftTurnReceipt.message_id == state.active_preview.display_message_id,
        )
    )
    preview_receipt_id = preview_receipt.id
    original_hash = preview_receipt.render_hash
    preview_receipt.render_hash = "0" * 64
    await test_db.commit()
    with pytest.raises(DraftConflict):
        await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "not-displayed")
    await test_db.rollback()
    publisher.assert_not_awaited()
    await test_db.execute(
        update(ProjectDraftTurnReceipt)
        .where(ProjectDraftTurnReceipt.id == preview_receipt_id)
        .values(render_hash=original_hash)
    )
    await test_db.commit()
    with models({"facts": [{"field_id": "title", "value": "Changed title"}]}):
        await turn(test_db, creator, sid, "Đổi tên", "edit")
    with pytest.raises(DraftConflict):
        await CreationRepository(test_db, creator).claim(sid, code, "not-current")
    publisher.assert_not_awaited()


async def test_no_core_identity_or_current_draft_confirmation_no_offer(
    test_db, mock_user, monkeypatch, publisher
):
    from app.features.project_drafts.routing import DraftConflict

    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    with models({"mode": "create_project"}), pytest.raises(DraftConflict, match="UUID"):
        await turn(test_db, mock_user, sid, "Tạo thật", "no-identity-1")
    await test_db.rollback()
    await confirm(test_db, mock_user, sid, state)
    with models({"mode": "create_project"}), pytest.raises(DraftConflict, match="UUID"):
        await turn(test_db, mock_user, sid, "Tạo thật", "no-identity")
    assert await creation_record(test_db, sid, mock_user) is None
    publisher.assert_not_awaited()


async def test_progress_and_old_replay_after_send_are_truthful(
    test_db, creator, monkeypatch, publisher
):
    sid, _, code = await offered(test_db, creator, monkeypatch)
    await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    with models({"mode": "progress"}):
        progress = await turn(test_db, creator, sid, "Xem tiến độ", "progress")
    # No current-state assertion that Core has never been called after a send.
    assert "Đã gửi yêu cầu" in progress.reply
    assert "chưa tạo Project/Job trên Core" not in progress.reply
    state = await ProjectDraftService(test_db, creator).get_state(sid)
    old = await turn(
        test_db,
        creator,
        sid,
        "YÊU CẦU TẠO PROJECT " + state.active_preview.confirmation_code,
        "offer",
    )
    assert "Kết quả lịch sử" in old.reply and "Đã gửi yêu cầu" in old.reply
    publisher.assert_awaited_once()


@pytest.mark.parametrize("phase", ["claim_direct", "outcome"])
async def test_durable_claim_survives_failed_result_write_without_republish(
    test_db, creator, monkeypatch, publisher, phase
):
    from app.features.project_drafts.creation import CreationRepository

    sid, _, code = await offered(test_db, creator, monkeypatch)
    original = getattr(CreationRepository, phase)
    if phase == "claim_direct":

        async def fail(self, *args):
            with patch.object(self.db, "commit", side_effect=RuntimeError("claim DB failed")):
                return await original(self, *args)
    else:

        async def fail(self, *args):
            raise RuntimeError("outcome DB failed")

    monkeypatch.setattr(CreationRepository, phase, fail)
    with pytest.raises(RuntimeError):
        await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    row = await creation_record(test_db, sid, creator)
    assert row.outcome_metadata["core_status"] == (
        "OFFERED" if phase == "claim_direct" else "ATTEMPTING"
    )
    monkeypatch.setattr(CreationRepository, phase, original)
    result = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    assert publisher.await_count == (0 if phase == "claim_direct" else 1)
    assert "Đã gửi yêu cầu" not in result.reply


@pytest.mark.parametrize("stream", [False, True])
async def test_http_sse_creation_guard_and_owned_trace_details(
    client, test_db, creator, monkeypatch, publisher, stream
):
    sid, rid, code = await offered(test_db, creator, monkeypatch)
    # Context/file side paths cannot turn the exact command into authorization.
    bad = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": sid, "message": "TẠO PROJECT THẬT " + code, "context": "extra"},
    )
    assert bad.status_code == (200 if stream else 409)
    if stream:
        assert "event: error" in bad.text and "event: delta" not in bad.text
    publisher.assert_not_awaited()
    denied = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        headers={"X-User-Id": "foreign"},
        data={"sessionId": sid, "message": "TẠO PROJECT THẬT " + code},
    )
    assert denied.status_code == (200 if stream else 404)
    publisher.assert_not_awaited()
    result = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": sid, "message": "TẠO PROJECT THẬT " + code, "clientMessageId": "create"},
    )
    decoded = (
        "\n".join(
            str(json.loads(line[6:]))
            for line in result.text.splitlines()
            if line.startswith("data: ")
        )
        if stream
        else result.text
    )
    assert result.status_code == 200 and "Đã gửi yêu cầu" in decoded
    publisher.assert_awaited_once()
    trace_list = (await client.get("/ai/dev/uc5-traces", params={"sessionId": sid})).json()["data"][
        "runs"
    ]
    run = trace_list[-1]["run_id"]
    details = (await client.get("/ai/dev/uc5-traces/" + run, params={"sessionId": sid})).json()[
        "data"
    ]
    events = [e["event"] for e in details["events"]]
    assert (
        events.index("core_create.claimed")
        < events.index("core_create.publish_started")
        < events.index("core_create.publish_returned")
        < events.index("chat.saved")
    )
    assert "model.request.started" not in events
    record = details["persisted"]["core_creation"]
    assert (
        record["creation_id"] == rid
        and record["core_status"] == "SENT"
        and record["core_result"] is None
    )
    assert "creation_code" not in record
    foreign = await client.get(
        "/ai/dev/uc5-traces/" + run, params={"sessionId": sid}, headers={"X-User-Id": "foreign"}
    )
    assert foreign.status_code == 404 and rid not in foreign.text


async def test_competing_requests_claim_before_side_effect_without_fact_revision_changes(
    tmp_path, creator, monkeypatch, publisher
):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///" + str(tmp_path / "creation.db"))
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            sid, _, code = await offered(db, creator, monkeypatch)
            before = await ProjectDraftService(db, creator).get_state(sid)
        started, release = asyncio.Event(), asyncio.Event()

        async def blocked_publish(*args, **kwargs):
            started.set()
            await asyncio.wait_for(release.wait(), timeout=5)
            return PublishOutcome("SENT", "BROKER_ACK")

        publisher.side_effect = blocked_publish

        async def send(key):
            async with maker() as db:
                return await turn(db, creator, sid, "TẠO PROJECT THẬT " + code, key)

        first = asyncio.create_task(send("first"))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            second = await send("second")
            assert "chưa rõ" in second.reply
        finally:
            release.set()
        result = await first
        assert "Đã gửi yêu cầu" in result.reply and publisher.await_count == 1
        async with maker() as db:
            after = await ProjectDraftService(db, creator).get_state(sid)
            assert (
                after.revision == before.revision
                and after.active_confirmation == before.active_confirmation
            )
    finally:
        await engine.dispose()


async def test_observer_failure_cannot_authorize_or_mask_publish_result(
    test_db, creator, monkeypatch, publisher
):
    from app.features.project_drafts import creation

    sid, _, code = await offered(test_db, creator, monkeypatch)

    def fail(*a, **kw):
        raise RuntimeError("observer down")

    monkeypatch.setattr(creation, "trace_event", fail)
    result = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    assert "Đã gửi yêu cầu" in result.reply
    publisher.assert_awaited_once()


async def test_existing_producer_dictionary_callers_and_actual_json_wire_encoding(monkeypatch):
    from faststream.rabbit.parser import AioPikaParser

    from app.messaging import broker

    fake = AsyncMock()
    monkeypatch.setattr(broker, "is_broker_connected", lambda: True)
    monkeypatch.setattr(broker, "get_broker", lambda: fake)
    assert await broker.publish_create_project_and_jobs(
        "existing-user", "", {"title": "Old caller"}
    )
    assert isinstance(fake.publish.call_args.args[0], dict)
    assert "persist" not in fake.publish.call_args.kwargs
    body = '{"title":"X","description":"Y","period":"FIXED","startPrice":9999999999.99}'
    project = json.loads(body, parse_float=Decimal)
    assert await broker.publish_create_project_and_jobs(
        "uuid", "", project, [], "trace", event_id="stable", project_json=body
    )
    wire = fake.publish.call_args.args[0]
    encoded = await AioPikaParser.encode_message(
        wire, content_type="application/json", persist=True, message_id="stable"
    )
    assert (
        encoded.body == wire and json.loads(encoded.body, parse_float=Decimal)["project"] == project
    )
    assert (
        encoded.content_type == "application/json"
        and encoded.message_id == "stable"
        and encoded.delivery_mode == 2
    )
    monkeypatch.setattr(broker, "is_broker_connected", lambda: False)
    fake.reset_mock()
    assert not await broker.publish_create_project_and_jobs("uuid", "", project, project_json=body)
    fake.publish.assert_not_awaited()


async def test_edit_after_durable_claim_does_not_rebase_published_snapshot(
    test_db, creator, monkeypatch, publisher
):
    from app.features.project_drafts.service import ProjectDraftService

    sid, _, code = await offered(test_db, creator, monkeypatch)
    before = await ProjectDraftService(test_db, creator).get_state(sid)
    original_title = before.slots["title"].value

    async def send_then_edit(*args, **kwargs):
        assert args[2]["title"] == original_title
        assert (await creation_record(test_db, sid, creator)).outcome_metadata[
            "core_status"
        ] == "ATTEMPTING"
        with models({"facts": [{"field_id": "title", "value": "New title after claim"}]}):
            await turn(test_db, creator, sid, "Đổi tên", "edit-inflight")
        return PublishOutcome("SENT", "BROKER_ACK")

    publisher.side_effect = send_then_edit
    result = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    after = await ProjectDraftService(test_db, creator).get_state(sid)
    assert after.slots["title"].value == "New title after claim"
    assert after.active_confirmation is None and after.revision == before.revision + 1
    assert "Kết quả lịch sử" in result.reply and "Đã gửi yêu cầu" in result.reply
    assert publisher.await_count == 1
    from app.features.project_drafts.routing import DraftConflict

    with pytest.raises(DraftConflict):
        await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "stale-code")
    publisher.assert_awaited_once()


async def test_due_date_expiry_after_offer_invalidates_before_publication(
    test_db, creator, monkeypatch, publisher
):
    from datetime import UTC, datetime

    from app.features.project_drafts.dates import DatePolicy

    class Clock:
        def now(self):
            return datetime(2027, 1, 1, 16, 59, tzinfo=UTC)

    clock = Clock()
    policy = DatePolicy(clock=lambda: clock.now())
    sid, state, _ = await ready(
        test_db, creator, monkeypatch, values=FACTS | {"due_date": "2027-01-01"}, policy=policy
    )
    await confirm(test_db, creator, sid, state, policy=policy)
    await turn(
        test_db,
        creator,
        sid,
        "YÊU CẦU TẠO PROJECT " + state.active_preview.confirmation_code,
        "offer",
        policy=policy,
    )
    code = (await creation_record(test_db, sid, creator)).outcome_metadata["creation_code"]
    monkeypatch.setattr(clock, "now", lambda: datetime(2027, 1, 1, 17, 1, tzinfo=UTC))
    expired = await turn(
        test_db, creator, sid, "TẠO PROJECT THẬT " + code, "expired", policy=policy
    )
    assert "quá ngày hiện tại" in expired.reply
    state = await ProjectDraftService(test_db, creator).get_state(sid)
    assert not state.active_confirmation and state.slots["due_date"].value == "2027-01-01"
    publisher.assert_not_awaited()


async def test_preview_reuse_after_send_is_labeled_review_time_not_current_core_status(
    test_db, creator, monkeypatch, publisher
):
    sid, _, code = await offered(test_db, creator, monkeypatch)
    await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    with models({"mode": "preview"}):
        preview = await turn(test_db, creator, sid, "Xem lại bản đã duyệt", "review-again")
    assert "Bản nháp lưu tại thời điểm duyệt" in preview.reply
    assert "Đã gửi yêu cầu" in preview.reply
    payload = await turn(test_db, creator, sid, "XUẤT PAYLOAD", "export")
    assert (
        "Thao tác xem payload này không gửi" in payload.reply and "Đã gửi yêu cầu" in payload.reply
    )
    publisher.assert_awaited_once()


async def test_interrupted_offer_preparation_replay_finishes_without_model_or_publish(
    test_db, creator, monkeypatch, publisher
):
    from app.features.project_drafts.creation import CreationRepository

    sid, state, _ = await ready(test_db, creator, monkeypatch)
    await confirm(test_db, creator, sid, state)
    offer_cmd = "YÊU CẦU TẠO PROJECT " + state.active_preview.confirmation_code
    original = CreationRepository.finish

    async def fail(*args, **kwargs):
        raise RuntimeError("offer commit failed")

    monkeypatch.setattr(CreationRepository, "finish", fail)
    with pytest.raises(RuntimeError, match="offer commit failed"):
        await turn(test_db, creator, sid, offer_cmd, "offer")
    monkeypatch.setattr(CreationRepository, "finish", original)
    result = await turn(test_db, creator, sid, offer_cmd, "offer")
    assert "TẠO PROJECT THẬT " in result.reply
    assert (await creation_record(test_db, sid, creator)).outcome_metadata[
        "core_status"
    ] == "OFFERED"
    publisher.assert_not_awaited()


async def test_partial_link_recovery_keeps_exact_saved_unknown_response_then_shows_current_status(
    test_db, creator, monkeypatch, publisher
):
    from app.core.errors import AppError
    from app.db.models import ChatMessage
    from app.db.repositories.project_drafts import ProjectDraftRepository

    sid, _, code = await offered(test_db, creator, monkeypatch)

    async def fail_link(*a, **kw):
        raise RuntimeError("synthetic link failure")

    async def send(*a, **kw):
        with (
            patch.object(ProjectDraftRepository, "deliver_conversation", fail_link),
            pytest.raises(AppError),
        ):
            await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "second")
        return PublishOutcome("SENT", "BROKER_ACK")

    publisher.side_effect = send
    await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "first")
    row = await ProjectDraftService(test_db, creator).receipt(sid, "second")
    original = await test_db.scalar(
        select(ChatMessage).where(
            ChatMessage.session_id == sid,
            ChatMessage.run_id == row.outcome_metadata["run_id"],
            ChatMessage.role == "assistant",
        )
    )
    original_id, original_text = original.id, original.display_text
    assert "chưa rõ" in original_text
    replay = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "second")
    assert replay.message_id == original_id and "Đã gửi yêu cầu" in replay.reply
    assert "Kết quả lịch sử" in replay.reply
    await test_db.refresh(original)
    assert original.display_text == original_text
    publisher.assert_awaited_once()
