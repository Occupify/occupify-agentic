"""M4 production boundaries with synthetic models/DB, never an evaluation dataset."""

import hashlib
import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.models import ChatSession, ProjectDraftPreview
from app.features.project_drafts.agent import draft_agent
from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator
from app.features.project_drafts.service import ProjectDraftService

FACTS = {
    "title": "Shoe Brand",
    "period": "FIXED",
    "overview": "Chỉ quảng bá giày, không bán hàng",
    "goal": "Tăng nhận diện",
    "deliverables": "Home, Product, About, Contact, Blog",
}
DESCRIPTION = "Website quảng bá giày nhằm tăng nhận diện thương hiệu. Bàn giao Home, Product, About, Contact, Blog. Không bán hàng."


async def seed(db, user, monkeypatch):
    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    sid = str(uuid.uuid4())
    db.add(ChatSession(id=sid, user_id=user.user_id, title="Synthetic", uc5_generation=2))
    await db.commit()
    await ProjectDraftService(db, user).bootstrap(
        sid, client_message_id=None, input_digest="a" * 64
    )
    return sid


def understanding(output, calls=None):
    async def respond(messages, info):
        if calls is not None:
            calls.append(messages)
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    return FunctionModel(respond)


async def turn(db, user, sid, text="Synthetic facts", key="facts", policy=None):
    return await ProjectDraftOrchestrator(db, user, sid, date_policy=policy).handle(
        text, client_message_id=key, input_digest=hashlib.sha256(text.encode()).hexdigest()
    )


async def test_required_facts_create_current_full_preview_after_commit(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.description import description_agent

    sid = await seed(test_db, mock_user, monkeypatch)

    async def compose(messages, info):
        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert not state.missing_required
        return ModelResponse(parts=[TextPart(DESCRIPTION)])

    with (
        description_agent.override(model=FunctionModel(compose)),
        draft_agent.override(
            model=understanding(
                {
                    "view_action": "request_now",
                    "facts": [{"field_id": k, "value": v} for k, v in FACTS.items()],
                }
            )
        ),
    ):
        await turn(test_db, mock_user, sid)
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.ready and state.active_preview and state.stage == "READY_FOR_REVIEW"


@contextmanager
def models(output, *, description=DESCRIPTION, inputs=None, calls=None):
    from pydantic_ai.messages import UserPromptPart

    from app.features.project_drafts.description import description_agent

    async def compose(messages, info):
        if inputs is not None:
            inputs.append(
                json.loads(
                    next(
                        p.content
                        for m in reversed(messages)
                        for p in m.parts
                        if isinstance(p, UserPromptPart)
                        and isinstance(p.content, str)
                        and p.content.startswith('{"persisted_slots"')
                    )
                )
            )
        if isinstance(description, Exception):
            raise description
        return ModelResponse(parts=[TextPart(description)])

    with (
        draft_agent.override(model=understanding(output, calls)),
        description_agent.override(model=FunctionModel(compose)),
    ):
        yield


def facts(values=None, *, view=False):
    return {
        "view_action": "request_now" if view else "none",
        "facts": [{"field_id": k, "value": v} for k, v in (values or FACTS).items()],
    }


async def ready(db, user, monkeypatch, values=None, policy=None):
    sid = await seed(db, user, monkeypatch)
    with models(facts(values, view=True)):
        result = await turn(db, user, sid, policy=policy)
    state = await ProjectDraftService(db, user).get_state(sid)
    assert state.stage == "READY_FOR_REVIEW"
    return sid, state, result


async def confirm(db, user, sid, state, key="confirm", policy=None):
    return await turn(
        db, user, sid, "XÁC NHẬN BẢN NHÁP " + state.active_preview.confirmation_code, key, policy
    )


async def test_full_preview_confirmation_and_exact_decimal_export_have_no_extra_calls(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.preview import canonical_json, digest

    inputs = []
    calls = []
    sid = await seed(test_db, mock_user, monkeypatch)
    values = FACTS | {
        "start_price": "9999999999.99",
        "audience": "Người yêu thể thao",
        "exclusions": "Không giỏ hàng",
    }
    with models(facts(values, view=True), inputs=inputs, calls=calls):
        first = await turn(test_db, mock_user, sid)
        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        row = await test_db.get(ProjectDraftPreview, (state.draft_id, state.active_preview.version))
        assert row.bound_revision == 3 and row.source_revision == 2
        assert (
            state.description_candidate.input_revision == 2
            and state.active_preview.display_message_id == first.message_id
        )
        assert (
            DESCRIPTION in first.reply
            and "9999999999.99" in first.reply
            and "Hạn bàn giao:** chưa cung cấp" in first.reply
        )
        assert digest(row.snapshot["content"]) == row.content_hash
        assert '"startPrice":9999999999.99' in row.snapshot["content"]["body_json"]
        confirmed = await confirm(test_db, mock_user, sid, state)
        final = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert final.stage == "CONFIRMED_DRAFT" and final.revision == 4
        assert (
            final.active_confirmation.confirmed_from_revision == 3
            and final.active_confirmation.confirmed_at_revision == 4
        )
        assert (
            final.active_confirmation.actor_id == mock_user.user_id
            and final.active_confirmation.confirmed_at
        )
        exported = await ProjectDraftService(test_db, mock_user).export_confirmed_payload(sid)
        assert exported.request_body["startPrice"] == Decimal("9999999999.99")
        assert (
            canonical_json(exported.request_body)
            == exported.request_body_json
            == row.snapshot["content"]["body_json"]
        )
        assert set(exported.request_body) == {"title", "period", "description", "startPrice"}
        repeated = await confirm(test_db, mock_user, sid, final, key="confirm-again")
        assert repeated.state["revision"] == 4
        payload = await turn(test_db, mock_user, sid, "XUẤT PAYLOAD", "export")
        again = await turn(test_db, mock_user, sid, "XUẤT PAYLOAD", "export")
        assert payload.reply == again.reply and exported.request_body_json in payload.reply
        assert len(calls) == 1 and len(inputs) == 1
        assert "Đã xác nhận" in confirmed.reply
    assert inputs[0]["persisted_slots"]["exclusions"]["value"] == "Không giỏ hàng"
    assert (
        "suggestions" not in inputs[0]
        and len((await test_db.scalars(select(ProjectDraftPreview))).all()) == 1
    )


async def test_missing_required_and_readonly_noop_do_not_compose_or_invalidate(
    test_db, mock_user, monkeypatch
):
    sid = await seed(test_db, mock_user, monkeypatch)
    inputs = []
    with models(facts({"title": "Only title"}, view=True), inputs=inputs):
        await turn(test_db, mock_user, sid)
    assert inputs == []
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    with models(
        {"mode": "progress", "facts": [{"field_id": "title", "value": "Historical hallucination"}]},
        inputs=inputs,
    ):
        progress = await turn(test_db, mock_user, sid, "Xem tiến độ", "progress")
    assert (
        progress.state["revision"] == state.revision
        and progress.state["active_preview"]["content_hash"] == state.active_preview.content_hash
    )
    assert progress.state["slots"]["title"]["value"] == FACTS["title"] and inputs == []


@pytest.mark.parametrize(
    "description",
    [" ", "😀" * 2501, RuntimeError("provider unavailable")],
    ids=["blank", "utf16", "provider"],
)
async def test_description_failure_keeps_committed_facts_and_replay_is_not_retry(
    test_db, mock_user, monkeypatch, description
):
    sid = await seed(test_db, mock_user, monkeypatch)
    inputs = []
    calls = []
    with models(facts(view=True), description=description, inputs=inputs, calls=calls):
        failed = await turn(test_db, mock_user, sid)
        retried = await turn(test_db, mock_user, sid)
    assert failed.state["slots"]["title"]["value"] == FACTS["title"]
    assert failed.state["stage"] == "COLLECTING" and failed.state["description_candidate"] is None
    assert "chưa có mô tả/Preview hợp lệ" in failed.reply
    assert (
        retried.reply == failed.reply
        and len(calls) == 1
        and len(inputs) == (1 if isinstance(description, Exception) else 2)
    )


@pytest.mark.parametrize(
    "message",
    [
        "đồng ý",
        '"XÁC NHẬN BẢN NHÁP {code}"',
        "Nếu tôi nói XÁC NHẬN BẢN NHÁP {code} thì sao?",
        "XÁC NHẬN BẢN NHÁP {code} thêm scope",
    ],
)
async def test_nonexact_approval_never_confirms(test_db, mock_user, monkeypatch, message):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    with models({"mode": "progress"}):
        result = await turn(
            test_db,
            mock_user,
            sid,
            message.format(code=state.active_preview.confirmation_code),
            "not-confirm",
        )
    assert (
        result.state["stage"] == "READY_FOR_REVIEW" and result.state["active_confirmation"] is None
    )


async def test_edit_rewrite_reject_invalidate_codes_but_keep_immutable_history(
    test_db, mock_user, monkeypatch
):
    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    await confirm(test_db, mock_user, sid, state)
    old = state.active_preview
    with models({"mode": "rewrite"}, description=DESCRIPTION + " Phong cách ngắn gọn."):
        rewritten = await turn(test_db, mock_user, sid, "Viết lại ngắn gọn", "rewrite")
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.active_preview.version == 2 and state.active_confirmation is None
    assert (
        state.active_preview.confirmation_code != old.confirmation_code
        and state.slots["overview"].value == FACTS["overview"]
    )
    with pytest.raises(AppError):
        await turn(test_db, mock_user, sid, "XÁC NHẬN BẢN NHÁP " + old.confirmation_code, "stale")
    with models(
        {"view_action": "request_now", "facts": [{"field_id": "title", "value": "New Title"}]}
    ):
        await turn(test_db, mock_user, sid, "Sửa tên", "edit")
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.active_preview.version == 3 and state.active_confirmation is None
    with models({"mode": "reject_preview"}):
        rejected = await turn(test_db, mock_user, sid, "Chưa đồng ý bản này", "reject")
    assert rejected.state["active_preview"] is None and rejected.state["stage"] == "COLLECTING"
    rows = (await test_db.scalars(select(ProjectDraftPreview))).all()
    assert len(rows) == 3 and all(r.content_hash for r in rows) and DESCRIPTION in rewritten.reply


@pytest.mark.parametrize("boundary", ["save", "link"])
async def test_preview_delivery_failure_is_unconfirmable_then_recoverable_without_model(
    test_db, mock_user, monkeypatch, boundary
):
    from app.db.repositories.chat import ChatRepository
    from app.db.repositories.project_drafts import ProjectDraftRepository

    sid = await seed(test_db, mock_user, monkeypatch)
    inputs = []
    calls = []

    async def fail(*a, **kw):
        raise RuntimeError("synthetic delivery")

    target, method = (
        (ChatRepository, "save_turn")
        if boundary == "save"
        else (ProjectDraftRepository, "deliver_conversation")
    )
    with models(facts(view=True), inputs=inputs, calls=calls):
        with patch.object(target, method, fail), pytest.raises(AppError):
            await turn(test_db, mock_user, sid)
        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert state.active_preview and not state.active_preview.display_message_id
        with pytest.raises(AppError):
            await confirm(test_db, mock_user, sid, state)
        await turn(test_db, mock_user, sid)
        state = await ProjectDraftService(test_db, mock_user).get_state(sid)
        assert state.active_preview.display_message_id
        await confirm(test_db, mock_user, sid, state)
    assert len(inputs) == len(calls) == 1


async def test_due_expiration_invalidates_confirmation_without_modifying_snapshot(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.dates import DatePolicy

    now = [datetime(2026, 11, 27, 18, tzinfo=UTC)]
    policy = DatePolicy(lambda: now[0])
    sid, state, _ = await ready(
        test_db,
        mock_user,
        monkeypatch,
        FACTS | {"due_date": "2026-11-28", "end_date": "2027-03-01T10:00:00"},
        policy,
    )
    await confirm(test_db, mock_user, sid, state, policy=policy)
    row = await test_db.get(ProjectDraftPreview, (state.draft_id, 1))
    saved = json.dumps(row.snapshot, sort_keys=True)
    now[0] = datetime(2026, 11, 28, 18, tzinfo=UTC)
    with pytest.raises(AppError):
        await ProjectDraftService(test_db, mock_user, date_policy=policy).export_confirmed_payload(
            sid
        )
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert (
        state.stage == "COLLECTING"
        and state.active_confirmation is None
        and state.active_preview is None
    )
    assert (
        json.dumps(
            (await test_db.get(ProjectDraftPreview, (state.draft_id, 1))).snapshot, sort_keys=True
        )
        == saved
    )


async def test_composition_race_cannot_attach_stale_description(test_db, mock_user, monkeypatch):
    from app.features.project_drafts.description import description_agent
    from app.features.project_drafts.schemas import FactCandidate

    sid = await seed(test_db, mock_user, monkeypatch)

    async def race(messages, info):
        svc = ProjectDraftService(test_db, mock_user)
        state = await svc.get_state(sid)
        await svc.apply(
            sid,
            state.revision,
            [
                FactCandidate(
                    field_id="title", value="Concurrent Title", raw_text="Concurrent Title"
                )
            ],
            client_message_id="concurrent",
            input_digest="f" * 64,
        )
        return ModelResponse(parts=[TextPart(DESCRIPTION)])

    with (
        draft_agent.override(model=understanding(facts(view=True))),
        description_agent.override(model=FunctionModel(race)),
        pytest.raises(AppError),
    ):
        await turn(test_db, mock_user, sid)
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    assert state.slots["title"].value == "Concurrent Title" and state.description_candidate is None


async def test_confirmation_without_its_persisted_receipt_cannot_export(
    test_db, mock_user, monkeypatch
):
    from sqlalchemy import delete

    from app.db.models import ProjectDraftTurnReceipt

    sid, state, _ = await ready(test_db, mock_user, monkeypatch)
    await confirm(test_db, mock_user, sid, state)
    state = await ProjectDraftService(test_db, mock_user).get_state(sid)
    await test_db.execute(
        delete(ProjectDraftTurnReceipt).where(
            ProjectDraftTurnReceipt.id == state.active_confirmation.receipt_id
        )
    )
    await test_db.commit()
    with pytest.raises(AppError):
        await ProjectDraftService(test_db, mock_user).export_confirmed_payload(sid)
