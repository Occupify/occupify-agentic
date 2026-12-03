"""Dev-only owned correlation metadata using actual log buffer/API, no provider."""

import json
import uuid

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import get_recent_logs
from app.core.security import CurrentUser
from app.db.models import ChatSession
from app.features.project_drafts.agent import draft_agent
from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator
from app.features.project_drafts.service import ProjectDraftService


async def seed(db, user, monkeypatch):
    sid = str(uuid.uuid4())
    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    db.add(ChatSession(id=sid, user_id=user.user_id, title="Synthetic", uc5_generation=2))
    await db.commit()
    await ProjectDraftService(db, user).bootstrap(
        sid, client_message_id=None, input_digest="a" * 64
    )
    return sid


async def response(messages, info):
    return ModelResponse(
        parts=[TextPart(json.dumps({"mode": "advice", "advice": "Có thể trao đổi thêm."}))]
    )


@pytest.mark.parametrize("env", ["local", "test"])
async def test_actual_uc5_events_reach_session_filtered_api_without_raw_content(
    client, test_db, mock_user, monkeypatch, env
):
    sid = await seed(test_db, mock_user, monkeypatch)
    other = str(uuid.uuid4())
    monkeypatch.setattr(get_settings(), "APP_ENV", env)
    with draft_agent.override(model=FunctionModel(response)):
        await ProjectDraftOrchestrator(test_db, mock_user, sid).handle(
            "SYNTHETIC_PRIVATE_TEXT", client_message_id="log", input_digest="b" * 64
        )
    data = (await client.get("/ai/dev/logs", params={"sessionId": sid, "limit": 1000})).json()[
        "data"
    ]
    events = [e for e in data if e.get("event", "").startswith("uc5_v2.")]
    assert {
        "uc5_v2.turn.started",
        "uc5_v2.model.completed",
        "uc5_v2.validation.completed",
        "uc5_v2.output.completed",
        "uc5_v2.chat_message.persisted",
        "uc5_v2.turn.ended",
    } <= {e["event"] for e in events}
    assert len({e["run_id"] for e in events}) == 1
    assert all(e["session_id"] == sid and "user_id" not in e for e in events)
    assert "SYNTHETIC_PRIVATE_TEXT" not in json.dumps(events)
    assert not (await client.get("/ai/dev/logs", params={"sessionId": other})).json()["data"]


@pytest.mark.parametrize("env", ["production", "staging"])
async def test_production_keeps_session_metadata_suppressed_and_foreign_is_not_bound(
    test_db, mock_user, monkeypatch, env
):
    sid = await seed(test_db, mock_user, monkeypatch)
    monkeypatch.setattr(get_settings(), "APP_ENV", env)
    with draft_agent.override(model=FunctionModel(response)):
        await ProjectDraftOrchestrator(test_db, mock_user, sid).handle(
            "Synthetic", client_message_id="p", input_digest="b" * 64
        )
    entries = get_recent_logs(1000)
    last = next(e for e in reversed(entries) if e.get("event") == "uc5_v2.turn.ended")
    assert "session_id" not in last and "user_id" not in last
    monkeypatch.setattr(get_settings(), "APP_ENV", "test")
    with pytest.raises(AppError) as exc:
        await ProjectDraftOrchestrator(
            test_db, CurrentUser(user_id="foreign", role="USER"), sid
        ).handle("Synthetic", client_message_id="foreign", input_digest="c" * 64)
    assert exc.value.status_code == 404
    assert not [
        e for e in get_recent_logs(1000, session_id=sid) if e.get("event", "").startswith("uc5_v2.")
    ]
