"""Real installed AMQP return/ack types, fake transport only; no broker connection."""

from unittest.mock import AsyncMock, Mock

import pytest
from aiormq.abc import DeliveredMessage
from pamqp.commands import Basic
from pamqp.header import ContentHeader

from tests.unit.test_project_drafts_creation import creation_record, offered
from tests.unit.test_project_drafts_creation import creator as creator
from tests.unit.test_project_drafts_review import models, turn


def no_route():
    return DeliveredMessage(
        delivery=Basic.Return(
            reply_code=312,
            reply_text="NO_ROUTE",
            exchange="occupify.core.exchange",
            routing_key="agentic.project.create",
        ),
        header=ContentHeader(properties=Basic.Properties(message_id="synthetic")),
        body=b"private synthetic returned body",
        channel=None,
    )


def fake_transport(monkeypatch, result):
    from app.messaging import broker

    fake = AsyncMock()
    if isinstance(result, Exception):
        fake.publish.side_effect = result
    else:
        fake.publish.return_value = result
    logs = Mock()
    monkeypatch.setattr(broker, "is_broker_connected", lambda: True)
    monkeypatch.setattr(broker, "get_broker", lambda: fake)
    monkeypatch.setattr(broker, "log_step", logs)
    return fake, logs


async def test_basic_return_is_not_published_for_legacy_boolean_caller(monkeypatch):
    from app.messaging import broker

    fake, logs = fake_transport(monkeypatch, no_route())
    assert await broker.publish_event("agentic.project.create", {"project": {}}) is False
    fake.publish.assert_awaited_once()
    assert "job_sync.producer_published" not in [c.args[0] for c in logs.call_args_list]
    assert "private synthetic returned body" not in str(logs.call_args_list)


async def test_actual_return_propagates_to_receipt_chat_trace_and_never_republishes(
    client, test_db, creator, monkeypatch
):
    fake, logs = fake_transport(monkeypatch, no_route())
    sid, rid, code = await offered(test_db, creator, monkeypatch)
    before = await creation_record(test_db, sid, creator)
    revision = before.revision_after
    first = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    replay = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    again = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "new-id")
    row = await creation_record(test_db, sid, creator)
    assert row.id == rid and row.outcome_metadata["core_status"] == "NOT_ROUTED"
    assert (
        row.outcome_metadata["publish_reason"] == "BASIC_RETURN"
        and row.outcome_metadata["broker_reply_code"] == 312
    )
    assert row.outcome_metadata["core_result"] is None and row.revision_after == revision
    assert first.reply == replay.reply
    for result in (first, replay, again):
        assert "không có tuyến nhận" in result.reply and "Đã gửi yêu cầu" not in result.reply
    with models({"mode": "create_project"}):
        reoffer = await turn(test_db, creator, sid, "Cấp code khác để gửi lại", "new-offer")
    assert "không có tuyến nhận" in reoffer.reply and "TẠO PROJECT THẬT " not in reoffer.reply
    assert (await creation_record(test_db, sid, creator)).outcome_metadata["creation_code"] == code
    from app.features.project_drafts.routing import DraftConflict

    other_code = "A" * 16 if code != "A" * 16 else "B" * 16
    with pytest.raises(DraftConflict):
        await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + other_code, "new-code")
    fake.publish.assert_awaited_once()
    assert "job_sync.producer_published" not in [c.args[0] for c in logs.call_args_list]
    runs = (await client.get("/ai/dev/uc5-traces", params={"sessionId": sid})).json()["data"][
        "runs"
    ]
    original_run = fake.publish.call_args.kwargs["correlation_id"]
    detail = (
        await client.get("/ai/dev/uc5-traces/" + original_run, params={"sessionId": sid})
    ).json()["data"]
    event = next(e for e in detail["events"] if e["event"] == "core_create.publish_returned")
    assert event["status"] == "not_routed" and event["payload"]["reason_code"] == "BASIC_RETURN"
    assert event["payload"]["reply_code"] == 312
    assert detail["persisted"]["core_creation"]["core_status"] == "NOT_ROUTED"
    for run in runs:
        if run["run_id"] == original_run:
            continue
        replay_trace = (
            await client.get("/ai/dev/uc5-traces/" + run["run_id"], params={"sessionId": sid})
        ).json()["data"]
        assert "core_create.publish_started" not in [e["event"] for e in replay_trace["events"]]


@pytest.mark.parametrize(
    "raw,status,reason,legacy_ok",
    [
        (Basic.Ack(delivery_tag=1), "SENT", "BROKER_ACK", True),
        (None, "UNKNOWN", "PUBLISH_UNCONFIRMED", True),
        (False, "UNKNOWN", "PUBLISH_FALSE", False),
        (Basic.Nack(delivery_tag=1), "UNKNOWN", "BROKER_NACK", False),
        (Basic.Reject(delivery_tag=1), "UNKNOWN", "BROKER_NACK", False),
        (RuntimeError("private exception, never logged"), "UNKNOWN", "PUBLISH_EXCEPTION", False),
        (no_route(), "NOT_ROUTED", "BASIC_RETURN", False),
    ],
)
async def test_real_sdk_result_classification_and_compatible_boolean_default(
    monkeypatch, raw, status, reason, legacy_ok
):
    from app.messaging import broker

    fake, logs = fake_transport(monkeypatch, raw)
    outcome = await broker.publish_event("agentic.project.create", {}, return_outcome=True)
    assert outcome.status == status and outcome.reason_code == reason
    assert outcome.reply_code == (312 if status == "NOT_ROUTED" else None)
    assert (await broker.publish_event("agentic.project.create", {})) is legacy_ok
    assert fake.publish.await_count == 2
    names = [c.args[0] for c in logs.call_args_list]
    assert ("job_sync.producer_published" in names) == (status == "SENT")
    assert "private" not in str(logs.call_args_list)


@pytest.mark.parametrize(
    "raw,status,reason",
    [
        (Basic.Ack(delivery_tag=1), "SENT", "BROKER_ACK"),
        (None, "UNKNOWN", "PUBLISH_UNCONFIRMED"),
        (False, "UNKNOWN", "PUBLISH_FALSE"),
        (RuntimeError("synthetic transport failure"), "UNKNOWN", "PUBLISH_EXCEPTION"),
    ],
)
async def test_other_actual_transport_outcomes_reach_receipt_and_replay(
    test_db, creator, monkeypatch, raw, status, reason
):
    fake, _ = fake_transport(monkeypatch, raw)
    sid, _, code = await offered(test_db, creator, monkeypatch)
    first = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    replay = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    again = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "new-id")
    meta = (await creation_record(test_db, sid, creator)).outcome_metadata
    assert meta["core_status"] == status and meta["publish_reason"] == reason
    assert ("Đã gửi yêu cầu" in first.reply) == (status == "SENT")
    assert first.reply == replay.reply and ("Đã gửi yêu cầu" in again.reply) == (status == "SENT")
    assert meta["core_result"] is None
    fake.publish.assert_awaited_once()


async def test_disconnected_rich_outcome_is_unknown_without_transport_or_retry(
    test_db, creator, monkeypatch
):
    from app.messaging import broker

    fake, _ = fake_transport(monkeypatch, None)
    monkeypatch.setattr(broker, "is_broker_connected", lambda: False)
    sid, _, code = await offered(test_db, creator, monkeypatch)
    result = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "new-id")
    meta = (await creation_record(test_db, sid, creator)).outcome_metadata
    assert meta["core_status"] == "UNKNOWN" and meta["publish_reason"] == "BROKER_DISCONNECTED"
    assert "Đã gửi yêu cầu" not in result.reply
    fake.publish.assert_not_awaited()


async def test_uc5_detailed_path_does_not_promote_unstructured_true_to_ack(
    test_db, creator, monkeypatch
):
    from app.messaging import broker

    publisher = AsyncMock(return_value=True)  # Not a structured AMQP confirmation.
    monkeypatch.setattr(broker, "publish_create_project_and_jobs", publisher)
    sid, _, code = await offered(test_db, creator, monkeypatch)
    result = await turn(test_db, creator, sid, "TẠO PROJECT THẬT " + code, "create")
    meta = (await creation_record(test_db, sid, creator)).outcome_metadata
    assert meta["core_status"] == "UNKNOWN" and "Đã gửi yêu cầu" not in result.reply
