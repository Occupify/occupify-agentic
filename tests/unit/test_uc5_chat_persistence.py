"""Chat persistence contracts without a provider or database server."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest
from sqlalchemy.exc import DBAPIError

from app.core.errors import AppError
from app.core.security import CurrentUser
from app.db.models import ChatMessage
from app.features.chat.service import ChatService
from app.features.project_drafts.routing import WorkflowKind


@pytest.fixture
def uc5_chat(monkeypatch):
    service = ChatService(MagicMock())
    service._prepare_turn = AsyncMock(
        return_value=("chat-session", True, "idea", [], [], datetime.now(UTC), [], [])
    )
    service._workflow_kind = AsyncMock(return_value=WorkflowKind.LEGACY)
    service.chat_repo.get_session = AsyncMock(return_value=object())
    service.chat_repo.clear_busy = AsyncMock()
    handler = AsyncMock(return_value="What is your budget?")
    monkeypatch.setattr("app.features.chat.service.UC5Orchestrator.handle", handler)
    return service


@pytest.mark.parametrize("stream", [False, True])
async def test_uc5_reply_can_be_saved_with_existing_run_id_column(uc5_chat, stream):
    saved = []

    async def save_turn(**turn):
        # SQLite doesn't enforce VARCHAR lengths; emulate PostgreSQL at this boundary.
        if len(turn["run_id"]) > ChatMessage.__table__.c.run_id.type.length:
            raise DBAPIError("INSERT INTO chat_messages", None, ValueError("run_id too long"))
        saved.append(turn)
        return SimpleNamespace(id="user-message"), SimpleNamespace(id="assistant-message")

    uc5_chat.chat_repo.save_turn = save_turn
    user = CurrentUser(user_id="dev-user-1", role="ROLE_USER")
    if stream:
        chunks = [chunk async for chunk in uc5_chat.stream_chat_turn(user, "idea")]
        assert not any("event: error" in chunk for chunk in chunks)
        assert any("event: done" in chunk for chunk in chunks)
    else:
        result = await uc5_chat.send_message(user, "idea")
        assert result.reply == "What is your budget?"
    assert len(saved) == 1
    assert str(UUID(saved[0]["run_id"])) == saved[0]["run_id"]
    assert saved[0]["assistant_display_text"] == "What is your budget?"


@pytest.mark.parametrize("stream", [False, True])
async def test_database_failure_is_not_reported_as_model_unavailable(uc5_chat, stream):
    uc5_chat.chat_repo.save_turn = AsyncMock(
        side_effect=DBAPIError("INSERT INTO chat_messages", None, ValueError("storage failure"))
    )
    user = CurrentUser(user_id="dev-user-1", role="ROLE_USER")
    if stream:
        chunks = [chunk async for chunk in uc5_chat.stream_chat_turn(user, "idea")]
        errors = [chunk for chunk in chunks if chunk.startswith("event: error")]
        assert len(errors) == 1
        payload = json.loads(errors[0].split("data: ", 1)[1])
        assert payload["errorCode"] == "CHAT_PERSISTENCE_FAILED"
        assert not any("event: done" in chunk for chunk in chunks)
    else:
        with pytest.raises(AppError) as error:
            await uc5_chat.send_message(user, "idea")
        assert error.value.error_code == "CHAT_PERSISTENCE_FAILED"
