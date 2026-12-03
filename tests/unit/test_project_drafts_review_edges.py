"""M4 delivery/OCC/security boundaries; isolated tests, no evaluation runner."""

import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlalchemy import select, update

from app.core.errors import AppError
from app.core.security import CurrentUser
from app.db.models import ProjectDraftPreview
from app.db.repositories.project_draft_review import ProjectDraftReviewRepository
from app.db.repositories.project_drafts import ProjectDraftRepository
from app.features.project_drafts.conversation import active_choices
from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator
from app.features.project_drafts.service import ProjectDraftService
from tests.unit.test_project_drafts_review import FACTS, confirm, facts, models, ready, seed, turn


async def test_collect_complete_facts_asks_optional_without_view_or_composition(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    inputs = []
    with models(facts(), inputs=inputs):
        result = await turn(test_db, mock_user, sid)
    assert inputs == []
    assert result.state["stage"] == "COLLECTING"
    assert result.state["active_preview"] is None and result.state["description_candidate"] is None
    assert "Bạn có muốn xem bản nháp tổng hợp không?" not in result.reply
    assert "giá khởi điểm" in result.reply.lower() and "tùy chọn" in result.reply.lower()
    assert not (await test_db.scalars(select(ProjectDraftPreview))).all()


async def trace_detail(client, sid):
    runs = (await client.get("/ai/dev/uc5-traces", params={"sessionId": sid})).json()["data"][
        "runs"
    ]
    return (
        await client.get("/ai/dev/uc5-traces/" + runs[-1]["run_id"], params={"sessionId": sid})
    ).json()["data"]


async def test_failed_preview_link_commit_never_claims_display_linked(
    client, test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    deliver = ProjectDraftRepository.deliver_conversation

    async def fail_commit(*args, **kwargs):
        raise RuntimeError("synthetic delivery commit failure")

    async def failing_delivery(self, *args, **kwargs):
        with patch.object(self.db, "commit", fail_commit):
            return await deliver(self, *args, **kwargs)

    with (
        models(facts(view=True)),
        patch.object(ProjectDraftRepository, "deliver_conversation", failing_delivery),
        pytest.raises(AppError) as error,
    ):
        await turn(test_db, mock_user, sid)
    assert error.value.error_code == "UC5_V2_DELIVERY_FAILED"
    trace = await trace_detail(client, sid)
    events = [event["event"] for event in trace["events"]]
    assert "preview_created.committed" in events and "chat.saved" in events
    assert "chat.delivery_failed" in events
    assert "preview.display_linked" not in events and "receipt.linked" not in events
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.stage == "READY_FOR_REVIEW" and not state.active_preview.display_message_id
    with pytest.raises(AppError):
        await confirm(test_db, mock_user, sid, state)
    with models(facts(view=True)):
        result = await turn(test_db, mock_user, sid)
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.active_preview.display_message_id == result.message_id


@pytest.mark.parametrize("description", [" ", RuntimeError("synthetic provider error")])
async def test_composition_failure_trace_retains_actual_attempts_and_partial_commit(
    client, test_db, mock_user, monkeypatch, description
):
    from app.core.logging import get_recent_logs

    sid = await seed(test_db, mock_user, monkeypatch)
    inputs = []
    with models(facts(view=True), description=description, inputs=inputs):
        result = await turn(test_db, mock_user, sid)
    trace = await trace_detail(client, sid)
    assert trace["status"] == "composition_failed_partial_commit"
    attempts = [
        e
        for e in trace["events"]
        if e["event"] == "model.request.started" and e["payload"]["logical_run"] == "composition"
    ]
    assert len(attempts) == len(inputs) == (2 if isinstance(description, str) else 1)
    assert [e["payload"]["logical_attempt"] for e in attempts] == list(range(1, len(attempts) + 1))
    assert any(e["event"] == "description.failed" for e in trace["events"])
    assert not any(e["event"] == "preview_created.committed" for e in trace["events"])
    assert trace["persisted"]["message"]["text"] == result.reply
    assert trace["persisted"]["status"] == "DELIVERED"
    assert result.state["slots"]["title"]["value"] == FACTS["title"]
    assert result.state["active_preview"] is None
    assert FACTS["overview"] not in json.dumps(
        get_recent_logs(1000, session_id=sid), ensure_ascii=False
    )


async def test_rejected_final_command_observer_fault_does_not_change_business_error(
    test_db, mock_user, monkeypatch
):
    from app.features.chat.service import ChatService
    from app.features.project_drafts.trace import ExecutionTrace

    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    with (
        patch.object(ExecutionTrace, "publish", side_effect=RuntimeError("trace failed")),
        pytest.raises(AppError) as error,
    ):
        await ChatService(test_db)._guard_review_extras(
            mock_user,
            "XÁC NHẬN BẢN NHÁP " + state.active_preview.confirmation_code,
            "context",
            None,
            sid,
        )
    assert error.value.error_code == "UC5_V2_CONFLICT" and error.value.status_code == 409
    assert (await ProjectDraftService(test_db, mock_user).get_state(sid)).revision == state.revision


async def test_edit_between_facts_commit_and_review_start_rejects_stale_turn(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.schemas import FactCandidate

    sid = await seed(test_db, mock_user, monkeypatch)
    commit = ProjectDraftRepository.commit_conversation
    inputs = []

    async def interleave(self, *args, **kwargs):
        receipt = await commit(self, *args, **kwargs)
        service = ProjectDraftService(self.db, mock_user)
        state = await service.get_state(sid)
        await service.apply(
            sid,
            state.revision,
            [
                FactCandidate(
                    field_id="title", value="Concurrent before composition", raw_text="Concurrent"
                )
            ],
            client_message_id="concurrent-edit",
            input_digest="b" * 64,
        )
        return receipt

    with (
        models(facts(view=True), inputs=inputs),
        patch.object(ProjectDraftRepository, "commit_conversation", interleave),
        pytest.raises(AppError),
    ):
        await turn(test_db, mock_user, sid)
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert not inputs and state.active_preview is None
    assert state.slots["title"].value == "Concurrent before composition"


@pytest.mark.parametrize("stream", [False, True])
async def test_http_sse_complete_path_and_trace_have_actual_composition_and_no_confirm_model(
    client, test_db, mock_user, monkeypatch, stream
):
    sid = await seed(test_db, mock_user, monkeypatch)
    calls = []
    inputs = []
    with models(facts(view=True), calls=calls, inputs=inputs):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"sessionId": sid, "message": "Synthetic facts", "clientMessageId": "facts"},
        )
        assert response.status_code == 200 and (not stream or "event: delta" in response.text)
        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert state.stage == "READY_FOR_REVIEW" and state.active_preview.display_message_id
        trace = await trace_detail(client, sid)
        assert [
            e["payload"]["logical_run"]
            for e in trace["events"]
            if e["event"] == "model.request.completed"
        ] == ["understanding", "composition"]
        assert trace["persisted"]["preview"]["content_hash"] == state.active_preview.content_hash
        assert trace["persisted"]["status"] == "DELIVERED"
        assert [e["seq"] for e in trace["events"]] == list(range(1, len(trace["events"]) + 1))
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={
                "sessionId": sid,
                "message": "XÁC NHẬN BẢN NHÁP " + state.active_preview.confirmation_code,
                "clientMessageId": "confirm",
            },
        )
        assert response.status_code == 200
        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert state.stage == "CONFIRMED_DRAFT"
        trace = await trace_detail(client, sid)
        assert not any(e["event"].startswith("model.") for e in trace["events"])
        assert trace["persisted"]["preview"]["version"] == state.active_preview.version
        assert len(calls) == len(inputs) == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_context_cannot_authorize_confirmation_and_owner_is_checked_first(
    client, test_db, mock_user, monkeypatch, stream
):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={
            "sessionId": sid,
            "message": "XÁC NHẬN BẢN NHÁP " + state.active_preview.confirmation_code,
            "context": "Also change scope",
        },
    )
    assert response.status_code == (200 if stream else 409)
    assert (
        await ProjectDraftService(test_db, mock_user).get_state(sid)
    ).stage == "READY_FOR_REVIEW"
    if stream:
        assert "event: delta" not in response.text
    with pytest.raises(AppError) as denied:
        await ProjectDraftOrchestrator(test_db, CurrentUser(user_id="foreign"), sid).handle(
            "XUẤT PAYLOAD", client_message_id=None, input_digest=None
        )
    assert denied.value.status_code == 404


@pytest.mark.parametrize("tamper", ["body", "hash"])
async def test_export_checks_fresh_persisted_snapshot_not_cached_identity(
    test_db, mock_user, monkeypatch, tamper
):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    await confirm(test_db, mock_user, sid, state)
    cached = await test_db.get(ProjectDraftPreview, (state.draft_id, 1))
    snapshot = json.loads(json.dumps(cached.snapshot))
    snapshot["content"]["body_json"] = '{"title":"FORGED"}'
    values = {"snapshot": snapshot} if tamper == "body" else {"content_hash": "0" * 64}
    await test_db.execute(
        update(ProjectDraftPreview)
        .where(ProjectDraftPreview.draft_id == state.draft_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await test_db.commit()
    with pytest.raises(AppError):
        await ProjectDraftService(test_db, mock_user).export_confirmed_payload(sid)


async def test_pending_optional_date_and_unknown_are_omitted_without_default_time(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.dates import DatePolicy

    policy = DatePolicy(lambda: datetime(2026, 11, 28, tzinfo=UTC))
    sid = await seed(test_db, mock_user, monkeypatch)
    output = facts(
        FACTS
        | {
            "start_date": "1/1/2027",
            "end_date": "1/3/2027 10:00",
            "due_date": "5 ngày sau ngày kết thúc",
        },
        view=True,
    )
    output["facts"].append({"field_id": "start_price", "status": "UNKNOWN"})
    with models(output):
        result = await turn(
            test_db,
            mock_user,
            sid,
            "1/1/2027 đến 1/3/2027 10:00; hạn 5 ngày sau ngày kết thúc",
            policy=policy,
        )
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert (
        state.slots["start_date"].status == "UNSET"
        and state.slots["start_date"].pending_date.day == "2027-01-01"
    )
    assert "2027-01-01" in result.reply
    await confirm(test_db, mock_user, sid, state, policy=policy)
    export = await ProjectDraftService(
        test_db, mock_user, date_policy=policy
    ).export_confirmed_payload(sid)
    assert "startDate" not in export.request_body and "startPrice" not in export.request_body
    assert (
        export.request_body["dueDate"] == "2027-03-06"
        and export.request_body["endDate"] == "2027-03-01T10:00:00"
    )


async def test_proposal_is_not_composition_input_and_remains_selectable_after_preview(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    inputs = []
    output = facts(view=True)
    output["proposal"] = {
        "field_id": "audience",
        "options": [{"value": "Students"}, {"value": "Athletes"}],
    }
    with models(output, inputs=inputs):
        first = await turn(test_db, mock_user, sid)
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    choices = active_choices(state)
    assert len(choices) == 2 and choices[0].display_message_id == first.message_id
    assert "audience" not in inputs[0]["persisted_slots"]
    with models(
        {
            "mode": "select",
            "view_action": "request_now",
            "selection": {
                "action": "choose",
                "field_id": "audience",
                "batch_id": choices[0].choice_batch_id,
                "labels": ["A"],
            },
        },
        inputs=inputs,
    ):
        result = await turn(test_db, mock_user, sid, "A nhé", "selected")
    assert (
        result.state["slots"]["audience"]["value"] == "Students"
        and result.state["slots"]["audience"]["provenance"] == "AI_SUGGESTED"
    )
    assert inputs[-1]["persisted_slots"]["audience"]["value"] == "Students"


@pytest.mark.parametrize("boundary", ["save", "link"])
async def test_confirmation_commit_survives_response_failure_and_retry(
    test_db, mock_user, monkeypatch, boundary
):
    from app.db.repositories.chat import ChatRepository

    sid, state, _ = await ready(test_db, mock_user, monkeypatch)

    async def fail(*a, **kw):
        raise RuntimeError("delivery")

    target, method = (
        (ChatRepository, "save_turn")
        if boundary == "save"
        else (ProjectDraftRepository, "deliver_conversation")
    )
    with patch.object(target, method, fail), pytest.raises(AppError):
        await confirm(test_db, mock_user, sid, state)
    committed = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert committed.stage == "CONFIRMED_DRAFT"
    await confirm(test_db, mock_user, sid, state)
    assert (
        await ProjectDraftService(test_db, mock_user).get_state(sid)
    ).revision == committed.revision
    assert await ProjectDraftService(test_db, mock_user).export_confirmed_payload(sid)


@pytest.mark.parametrize("edit_before_retry", [False, True])
async def test_interrupted_composition_phase_replay_does_not_repeat_model(
    test_db, mock_user, monkeypatch, edit_before_retry
):
    from app.db.models import ProjectDraftTurnReceipt
    from app.features.project_drafts.schemas import FactCandidate

    sid = await seed(test_db, mock_user, monkeypatch)
    calls = []
    inputs = []
    original = ProjectDraftReviewRepository.claim

    async def interrupted(self, *a):
        await original(self, *a)
        raise RuntimeError("crash after durable claim")

    with models(facts(view=True), calls=calls, inputs=inputs):
        with (
            patch.object(ProjectDraftReviewRepository, "claim", interrupted),
            pytest.raises(RuntimeError),
        ):
            await turn(test_db, mock_user, sid)
        if edit_before_retry:
            service = ProjectDraftService(test_db, mock_user)
            before = await service.get_state(sid)
            await service.apply(
                sid,
                before.revision,
                [
                    FactCandidate(
                        field_id="title", value="Edited after interruption", raw_text="Edited"
                    )
                ],
                client_message_id="edit",
                input_digest="c" * 64,
            )
            with pytest.raises(AppError):
                await turn(test_db, mock_user, sid)
            receipt = await test_db.scalar(
                select(ProjectDraftTurnReceipt).where(
                    ProjectDraftTurnReceipt.draft_id == before.draft_id,
                    ProjectDraftTurnReceipt.request_key == "client:facts",
                )
            )
            assert receipt.revision_after == before.revision and receipt.message_id is None
            assert (await service.get_state(sid)).slots[
                "title"
            ].value == "Edited after interruption"
        else:
            retry = await turn(test_db, mock_user, sid)
            assert retry.state["stage"] == "COLLECTING" and "Không tự gọi model lại" in retry.reply
    assert len(calls) == 1 and inputs == []


async def test_preview_db_failure_keeps_facts_without_false_ready(test_db, mock_user, monkeypatch):
    sid = await seed(test_db, mock_user, monkeypatch)
    original = ProjectDraftReviewRepository.finish

    async def failed(self, *args, **kwargs):
        async def no_commit():
            raise RuntimeError("preview DB commit failed")

        if kwargs.get("preview"):
            with patch.object(self.db, "commit", no_commit):
                return await original(self, *args, **kwargs)
        return await original(self, *args, **kwargs)

    with models(facts(view=True)), patch.object(ProjectDraftReviewRepository, "finish", failed):
        result = await turn(test_db, mock_user, sid)
    assert (
        result.state["slots"]["title"]["value"] == FACTS["title"]
        and result.state["stage"] == "COLLECTING"
    )
    assert not (await test_db.scalars(select(ProjectDraftPreview))).all()


async def test_confirmation_cas_race_rejects_stale_snapshot_and_keeps_concurrent_edit(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.schemas import FactCandidate

    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    original = ProjectDraftRepository.commit_conversation

    async def race(self, before, after, changes, *args, **kwargs):
        await ProjectDraftService(test_db, mock_user).apply(
            sid,
            before.revision,
            [FactCandidate(field_id="title", value="Concurrent", raw_text="Concurrent")],
            client_message_id="race",
            input_digest="f" * 64,
        )
        return await original(self, before, after, changes, *args, **kwargs)

    with patch.object(ProjectDraftRepository, "commit_conversation", race), pytest.raises(AppError):
        await confirm(test_db, mock_user, sid, state)
    current = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert current.slots["title"].value == "Concurrent" and current.active_confirmation is None


async def test_rewrite_failure_removes_current_confirmation_without_claiming_success(
    test_db, mock_user, monkeypatch
):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    await confirm(test_db, mock_user, sid, state)
    with models({"mode": "rewrite"}, description=RuntimeError("composition failed")):
        result = await turn(test_db, mock_user, sid, "Viết lại", "rewrite")
    assert result.state["stage"] == "COLLECTING" and result.state["active_confirmation"] is None
    assert (
        "Đã xác nhận" not in result.reply
        and result.state["slots"]["title"]["value"] == FACTS["title"]
    )


@pytest.mark.parametrize("gate", ["preview", "confirm", "export"])
async def test_expired_due_date_blocks_each_review_gate(test_db, mock_user, monkeypatch, gate):
    from app.features.project_drafts.dates import DatePolicy

    now = [datetime(2026, 11, 27, 18, tzinfo=UTC)]
    policy = DatePolicy(lambda: now[0])
    sid, state, _ = await ready(
        test_db, mock_user, monkeypatch, FACTS | {"due_date": "2026-11-28"}, policy
    )
    if gate == "export":
        await confirm(test_db, mock_user, sid, state, policy=policy)
    now[0] = datetime(2026, 11, 28, 18, tzinfo=UTC)
    with models({"mode": "preview"}):
        if gate == "preview":
            result = await turn(test_db, mock_user, sid, "Xem lại", "later", policy)
        elif gate == "confirm":
            result = await confirm(test_db, mock_user, sid, state, policy=policy)
        else:
            result = await turn(test_db, mock_user, sid, "XUẤT PAYLOAD", "later", policy)
    assert result.state["stage"] == "COLLECTING" and result.state["active_preview"] is None
    assert "quá ngày" in result.reply


async def test_historical_confirmation_replay_does_not_resurrect_current_approval(
    test_db, mock_user, monkeypatch
):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    await confirm(test_db, mock_user, sid, state)
    with models(
        {"view_action": "request_now", "facts": [{"field_id": "title", "value": "Edited"}]}
    ):
        await turn(test_db, mock_user, sid, "Sửa tên", "edit")
    result = await confirm(test_db, mock_user, sid, state)
    assert (
        "Kết quả lịch sử" in result.reply
        and result.state["stage"] == "READY_FOR_REVIEW"
        and result.state["active_confirmation"] is None
    )


async def test_valid_current_description_is_reused_when_only_preview_is_missing(
    test_db, mock_user, monkeypatch
):
    from app.db.models import ProjectDraft
    from app.features.project_drafts.schemas import DescriptionCandidate, FactCandidate

    sid = await seed(test_db, mock_user, monkeypatch)
    svc = ProjectDraftService(test_db, mock_user)
    before = await svc.get_state(sid)
    result = await svc.apply(
        sid,
        before.revision,
        [FactCandidate(field_id=k, value=v, raw_text=v) for k, v in FACTS.items()],
        client_message_id="seed-facts",
        input_digest="f" * 64,
    )
    data = result.state.model_dump(mode="json")
    candidate = DescriptionCandidate(
        version=9,
        text="Existing description",
        input_revision=result.state.revision,
        input_hash=result.state.input_hash(),
        run_id="old",
    )
    data.update(description_candidate=candidate.model_dump(mode="json"), stage="READY_FOR_REVIEW")
    await test_db.execute(
        update(ProjectDraft)
        .where(ProjectDraft.session_id == sid)
        .values(state=data)
        .execution_options(synchronize_session=False)
    )
    await test_db.commit()
    inputs = []
    with models({"mode": "preview"}, description=RuntimeError("must not call"), inputs=inputs):
        result = await turn(test_db, mock_user, sid, "Xem bản nháp", "preview")
    assert (
        inputs == []
        and result.state["description_candidate"]["version"] == 9
        and result.state["active_preview"]["version"] == 1
    )


async def test_model_confirmation_flag_is_not_authority(test_db, mock_user, monkeypatch):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    calls = []
    with models({"mode": "confirm", "confirmed": True}, calls=calls):
        result = await turn(test_db, mock_user, sid, "Đồng ý", "malicious-output")
    assert (
        len(calls) == 2
        and result.state["stage"] == "READY_FOR_REVIEW"
        and result.state["active_confirmation"] is None
    )


@pytest.mark.parametrize("stream", [False, True])
async def test_final_command_with_file_is_rejected_before_upload_processing(
    client, test_db, mock_user, monkeypatch, stream
):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)

    async def forbidden(*a, **kw):
        raise AssertionError("M4 command must not process a file")

    monkeypatch.setattr("app.features.chat.service.prepare_cv_text", forbidden)
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={
            "sessionId": sid,
            "message": "XÁC NHẬN BẢN NHÁP " + state.active_preview.confirmation_code,
        },
        files={"files": ("not-a-real.pdf", b"synthetic invalid PDF", "application/pdf")},
    )
    assert response.status_code == (200 if stream else 409)
    if stream:
        assert "UC5_V2_CONFLICT" in response.text and "event: delta" not in response.text
