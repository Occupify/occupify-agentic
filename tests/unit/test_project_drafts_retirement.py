"""Retirement boundaries on synthetic SQL/SDK only; never archival evaluation."""

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select, text

from app.core.errors import AppError
from app.core.security import CurrentUser
from app.db.models import Base, ChatMessage, ChatSession, CvImprovementSession
from app.features.project_drafts.routing import SessionWorkflowResolver, WorkflowKind
from app.features.project_drafts.service import ProjectDraftService
from tests.legacy_metadata import seed_legacy_metadata


def test_active_metadata_keeps_v2_and_main_cv_without_registering_legacy_tables():
    from app.db import models

    assert {
        "project_drafts",
        "project_draft_changes",
        "project_draft_previews",
        "project_draft_turn_receipts",
        "cv_improvement_sessions",
    } <= set(Base.metadata.tables)
    assert not {
        "uc5_requirement_sessions",
        "uc5_requirement_changes",
        "uc5_specification_versions",
    } & set(Base.metadata.tables)
    assert not any(
        hasattr(models, name)
        for name in ("UC5RequirementSession", "UC5RequirementChange", "UC5SpecificationVersion")
    )


async def test_cv_model_roundtrip_preserves_main_fields_and_step_property(test_db):
    row = CvImprovementSession(
        user_id="synthetic-owner", original_cv_text="Synthetic CV", target_jd_text="Synthetic JD"
    )
    test_db.add(row)
    await test_db.commit()
    assert row.step == "INIT"
    row.step = "WAITING_USER_REVIEW"
    await test_db.commit()
    await test_db.refresh(row)
    assert row.status == "WAITING_USER_REVIEW" and row.original_cv_text == "Synthetic CV"


async def test_fresh_database_needs_no_legacy_tables_and_unmarked_is_not_enrollment(test_db):
    test_db.add(ChatSession(id="old", user_id="owner", title="Historical general"))
    await test_db.commit()
    assert await SessionWorkflowResolver(test_db, "owner").resolve("old") == WorkflowKind.UNMARKED
    with pytest.raises(AppError) as error:
        await ProjectDraftService(test_db, CurrentUser(user_id="owner")).bootstrap(
            "old", client_message_id=None, input_digest="a" * 64
        )
    assert error.value.status_code == 409


@pytest.mark.parametrize("legacy_owner", ["owner", "foreign", ""])
async def test_legacy_guard_reads_only_metadata_without_deserializing_or_mutating_state(
    test_db, legacy_owner
):
    test_db.add(ChatSession(id="history", user_id="owner", title="History"))
    await test_db.commit()
    await seed_legacy_metadata(test_db, "history", legacy_owner, revision=7)
    await test_db.execute(text("UPDATE uc5_requirement_sessions SET state='not-json-opaque'"))
    await test_db.commit()
    before = (
        await test_db.execute(text("SELECT user_id,state,revision FROM uc5_requirement_sessions"))
    ).all()
    if legacy_owner == "owner":
        assert (
            await SessionWorkflowResolver(test_db, "owner").resolve("history")
            == WorkflowKind.LEGACY
        )
    else:
        with pytest.raises(AppError) as rejected:
            await SessionWorkflowResolver(test_db, "owner").resolve("history")
        assert rejected.value.status_code == 409
    assert (
        await test_db.execute(text("SELECT user_id,state,revision FROM uc5_requirement_sessions"))
    ).all() == before


async def test_foreign_session_denied_before_legacy_metadata_read(test_db):
    test_db.add(ChatSession(id="private", user_id="owner", title="Private"))
    await test_db.commit()
    read = AsyncMock(side_effect=AssertionError("Must not read foreign workflow metadata"))
    with (
        patch("app.features.project_drafts.routing.legacy_session_owner", read),
        pytest.raises(AppError) as error,
    ):
        await SessionWorkflowResolver(test_db, "foreign").resolve("private")
    assert error.value.status_code == 404
    read.assert_not_awaited()


@pytest.mark.parametrize("marked", [False, True])
async def test_legacy_session_cannot_bootstrap_or_be_retrofitted(test_db, monkeypatch, marked):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    test_db.add(
        ChatSession(id="v1", user_id="owner", title="History", uc5_generation=2 if marked else None)
    )
    await test_db.commit()
    await seed_legacy_metadata(test_db, "v1", "owner")
    with pytest.raises(AppError) as error:
        await ProjectDraftService(test_db, CurrentUser(user_id="owner")).bootstrap(
            "v1", client_message_id=None, input_digest="a" * 64
        )
    assert error.value.status_code == 409
    chat = await test_db.get(ChatSession, "v1", populate_existing=True)
    assert chat.uc5_binding is None
    assert await test_db.scalar(text("SELECT revision FROM uc5_requirement_sessions")) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("has_client_id", [False, True])
async def test_http_sse_retired_session_rejects_execution_and_old_cached_success(
    client, test_db, mock_user, monkeypatch, stream, has_client_id
):
    from app.db.repositories.chat import ChatRepository

    test_db.add(ChatSession(id="v1-cached", user_id=mock_user.user_id, title="Historical"))
    await test_db.commit()
    await seed_legacy_metadata(test_db, "v1-cached", mock_user.user_id, revision=7)
    await ChatRepository(test_db).save_turn(
        "v1-cached",
        mock_user.user_id,
        "Old",
        "Historical saved/approved claim",
        [],
        [],
        client_message_id="old",
    )
    forbidden = AsyncMock(side_effect=AssertionError("Retired workflow must not invoke models"))
    for name in ("classify_intent", "run_agent", "stream_agent"):
        monkeypatch.setattr("app.features.chat.service." + name, forbidden)
    body = {"sessionId": "v1-cached", "message": "Continue"}
    if has_client_id:
        body["clientMessageId"] = "old"
    response = await client.post(f"/ai/chat/messages?stream={str(stream).lower()}", data=body)
    assert response.status_code == (200 if stream else 410)
    assert (
        "UC5_V1_RETIRED" in response.text and "Historical saved/approved claim" not in response.text
    )
    assert "event: delta" not in response.text
    assert await test_db.scalar(select(func.count()).select_from(ChatMessage)) == 2
    assert await test_db.scalar(text("SELECT revision FROM uc5_requirement_sessions")) == 7
    forbidden.assert_not_awaited()
    history = await client.get("/ai/chat/sessions/v1-cached/messages")
    assert history.status_code == 200 and "Historical saved/approved claim" in history.text


async def test_old_specification_approval_endpoint_is_no_longer_registered(client):
    response = await client.post(
        "/ai/chat/specifications/approve", json={"session_id": "historical"}
    )
    assert response.status_code == 404
