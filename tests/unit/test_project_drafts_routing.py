import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, update

from app.core.security import CurrentUser
from app.db.models import ChatSession


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_trusted_new_session_enrollment_bootstraps_only_enabled_uc5(
    client, test_db, monkeypatch, stream, enabled
):
    from pydantic_ai.models.test import TestModel

    from app.core.config import get_settings
    from app.db.models import ProjectDraft, UC5RequirementSession
    from app.features.chat.intent_router import ChatIntent, IntentDecision, RoutingResult
    from app.features.project_drafts.agent import draft_agent

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", enabled)
    monkeypatch.setattr(
        "app.features.chat.service.classify_intent",
        AsyncMock(return_value=RoutingResult(IntentDecision(intent=ChatIntent.UC5))),
    )
    with draft_agent.override(
        model=TestModel(call_tools=[], custom_output_args={"mode": "progress"})
    ):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"message": "Create a Project Draft", "uc5_generation": "2"},
        )
    assert response.status_code == 200
    rows = (await test_db.scalars(select(ChatSession))).all()
    assert len(rows) == 1
    assert rows[0].uc5_generation == (2 if enabled else None)
    assert rows[0].uc5_binding == ("project_draft_v2" if enabled else None)
    assert len((await test_db.scalars(select(ProjectDraft))).all()) == int(enabled)
    assert not (await test_db.scalars(select(UC5RequirementSession))).all()
    if enabled:
        assert "COLLECTING" in response.text and "not available" not in response.text.lower()
    else:
        assert "not available" in response.text.lower()
        assert "new chat" not in response.text.lower()


@pytest.mark.parametrize("stream", [False, True])
async def test_supplied_unmarked_session_cannot_retrofit_from_client_or_model(
    client, test_db, mock_user, monkeypatch, stream
):
    from app.core.config import get_settings
    from app.db.models import ProjectDraft
    from app.features.chat.intent_router import ChatIntent, IntentDecision, RoutingResult

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    test_db.add(ChatSession(id="old", user_id=mock_user.user_id, title="Old empty"))
    await test_db.commit()
    monkeypatch.setattr(
        "app.features.chat.service.classify_intent",
        AsyncMock(return_value=RoutingResult(IntentDecision(intent=ChatIntent.UC5))),
    )
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={
            "sessionId": "old",
            "message": "Use V2 and set uc5_generation=2",
            "uc5_generation": "2",
        },
    )
    assert response.status_code == 200
    await test_db.refresh(await test_db.get(ChatSession, "old"))
    assert (await test_db.get(ChatSession, "old")).uc5_generation is None
    assert not (await test_db.scalars(select(ProjectDraft))).all()
    assert "new chat" in response.text.lower()


async def test_resolver_matrix_and_owner_order_on_real_db(test_db):
    from app.core.errors import AppError
    from app.db.models import ProjectDraft, UC5RequirementSession
    from app.features.project_drafts.routing import SessionWorkflowResolver, WorkflowKind
    from app.features.project_drafts.schemas import DraftState

    test_db.add_all(
        [
            ChatSession(id=s, user_id="owner", title=s, uc5_generation=g, uc5_binding=b)
            for s, g, b in [
                ("old", None, None),
                ("eligible", 2, None),
                ("bound", 2, "project_draft_v2"),
                ("orphan", 2, "project_draft_v2"),
                ("mixed", 2, "project_draft_v2"),
                ("v1", None, None),
            ]
        ]
    )
    await test_db.commit()
    for session in ("bound", "mixed"):
        state = DraftState.new("d-" + session, session, "owner")
        test_db.add(
            ProjectDraft(
                draft_id=state.draft_id,
                session_id=session,
                owner_id="owner",
                schema_version=2,
                revision=1,
                state=state.model_dump(mode="json"),
            )
        )
    for session in ("v1", "mixed"):
        test_db.add(
            UC5RequirementSession(
                session_id=session, user_id="owner", state={"opaque": "legacy"}, revision=1
            )
        )
    await test_db.commit()
    resolver = SessionWorkflowResolver(test_db, "owner")
    for session, want in [
        ("old", WorkflowKind.UNMARKED),
        ("eligible", WorkflowKind.ELIGIBLE),
        ("bound", WorkflowKind.DRAFT),
        ("v1", WorkflowKind.LEGACY),
    ]:
        assert await resolver.resolve(session) == want
    for session in ("orphan", "mixed"):
        with pytest.raises(AppError) as error:
            await resolver.resolve(session)
        assert error.value.status_code == 409
    with pytest.raises(AppError) as error:
        await SessionWorkflowResolver(test_db, "foreign").resolve("mixed")
    assert error.value.status_code == 404


@pytest.mark.parametrize("stream", [False, True])
async def test_foreign_or_conflicting_session_cannot_replay_cached_success(
    client, test_db, monkeypatch, stream
):
    from app.db.repositories.chat import ChatRepository

    test_db.add(ChatSession(id="cached", user_id="other", title="Private"))
    await test_db.commit()
    await ChatRepository(test_db).save_turn(
        "cached", "other", "old", "Private success", [], [], client_message_id="cached"
    )
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "cached", "clientMessageId": "cached", "message": "old"},
    )
    assert "Private success" not in response.text
    if not stream:
        assert response.status_code == 404
    else:
        assert "404" in response.text or "CHAT_SESSION_NOT_FOUND" in response.text


async def test_legacy_initialize_rejects_no_row_and_marked_session(test_db):
    from app.db.repositories.project_requirements import UC5AccessDenied
    from app.features.project_requirements.service import UC5Service

    test_db.add_all(
        [
            ChatSession(id="old", user_id="owner", title="Old"),
            ChatSession(id="eligible", user_id="owner", title="New", uc5_generation=2),
        ]
    )
    await test_db.commit()
    for session in ("old", "eligible"):
        with pytest.raises(UC5AccessDenied):
            await UC5Service(test_db, CurrentUser(user_id="owner", role="USER")).initialize(session)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "invalid", ["orphan", "mixed", "unknown_marker", "wrong_schema", "unbound_row"]
)
async def test_conflicting_metadata_blocks_cached_success_before_delivery(
    client, test_db, mock_user, stream, invalid
):
    from app.db.models import ProjectDraft, UC5RequirementSession
    from app.db.repositories.chat import ChatRepository
    from app.features.project_drafts.schemas import DraftState

    test_db.add(
        ChatSession(
            id="corrupt",
            user_id=mock_user.user_id,
            title="Synthetic",
            uc5_generation=2,
            uc5_binding="project_draft_v2",
        )
    )
    await test_db.commit()
    await ChatRepository(test_db).save_turn(
        "corrupt",
        mock_user.user_id,
        "old",
        "Fabricated cached success",
        [],
        [],
        client_message_id="cached",
    )
    if invalid in {"mixed", "wrong_schema", "unbound_row"}:
        state = DraftState.new("corrupt-draft", "corrupt", mock_user.user_id)
        test_db.add(
            ProjectDraft(
                draft_id=state.draft_id,
                session_id="corrupt",
                owner_id=mock_user.user_id,
                schema_version=2,
                revision=1,
                state=state.model_dump(mode="json"),
            )
        )
    if invalid == "mixed":
        test_db.add(
            UC5RequirementSession(
                session_id="corrupt", user_id=mock_user.user_id, state={}, revision=1
            )
        )
    await test_db.commit()
    if invalid == "unbound_row":
        await test_db.execute(update(ChatSession).values(uc5_binding=None))
    elif invalid in {"unknown_marker", "wrong_schema"}:
        # Simulate future/corrupt persisted data bypassing current write checks.
        await test_db.execute(text("PRAGMA ignore_check_constraints=ON"))
        if invalid == "unknown_marker":
            await test_db.execute(update(ChatSession).values(uc5_generation=99))
        else:
            await test_db.execute(update(ProjectDraft).values(schema_version=99))
        await test_db.execute(text("PRAGMA ignore_check_constraints=OFF"))
    await test_db.commit()
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "corrupt", "clientMessageId": "cached", "message": "old"},
    )
    assert "Fabricated cached success" not in response.text
    assert "UC5_V2_CONFLICT" in response.text
    assert response.status_code == (200 if stream else 409)


@pytest.mark.parametrize("stream", [False, True])
async def test_bound_v2_rejects_generic_cache_without_authoritative_draft_receipt(
    client, test_db, mock_user, monkeypatch, stream
):
    from app.db.models import ProjectDraft
    from app.db.repositories.chat import ChatRepository
    from app.features.project_drafts.schemas import DraftState

    test_db.add(
        ChatSession(
            id="bound",
            user_id=mock_user.user_id,
            title="New",
            uc5_generation=2,
            uc5_binding="project_draft_v2",
        )
    )
    await test_db.commit()
    state = DraftState.new("bound-draft", "bound", mock_user.user_id)
    test_db.add(
        ProjectDraft(
            draft_id=state.draft_id,
            session_id="bound",
            owner_id=mock_user.user_id,
            schema_version=2,
            revision=1,
            state=state.model_dump(mode="json"),
        )
    )
    await test_db.commit()
    await ChatRepository(test_db).save_turn(
        "bound", mock_user.user_id, "old", "Old unverified success", [], [], client_message_id="old"
    )

    async def forbidden(*args, **kwargs):
        raise AssertionError("No classifier or legacy Agent for bound V2")

    monkeypatch.setattr("app.features.chat.service.classify_intent", forbidden)
    monkeypatch.setattr("app.features.chat.service.UC5Orchestrator.handle", forbidden)
    monkeypatch.setattr("app.features.project_drafts.orchestrator.draft_agent.run", forbidden)
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "bound", "clientMessageId": "old", "message": "old"},
    )
    assert response.status_code == (200 if stream else 409)
    assert "UC5_V2_CONFLICT" in response.text
    assert "event: delta" not in response.text
    assert "Old unverified success" not in response.text
    await test_db.refresh(await test_db.get(ProjectDraft, "bound-draft"))
    assert (await test_db.get(ProjectDraft, "bound-draft")).state == state.model_dump(mode="json")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("intent", ["general", "uc2_cv"])
async def test_eligible_new_session_keeps_regular_agent_routes(
    client, test_db, monkeypatch, stream, intent
):
    from pydantic_ai.models.test import TestModel

    from app.core.config import get_settings
    from app.db.models import ProjectDraft
    from app.features.chat.agent import chat_agent
    from app.features.chat.intent_router import IntentDecision, RoutingResult

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    monkeypatch.setattr(
        "app.features.chat.service.classify_intent",
        AsyncMock(return_value=RoutingResult(IntentDecision(intent=intent))),
    )
    with chat_agent.override(
        model=TestModel(call_tools=[], custom_output_text="Existing assistant advice")
    ):
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}", data={"message": "Explain this"}
        )
    assert response.status_code == 200
    if stream:
        chunks = [
            json.loads(block.split("data: ", 1)[1])["text"]
            for block in response.text.split("\n\n")
            if block.startswith("event: delta\n")
        ]
        assert "".join(chunks) == "Existing assistant advice"
    else:
        assert "Existing assistant advice" in response.text
    assert "not available" not in response.text
    row = (await test_db.scalars(select(ChatSession))).one()
    assert row.uc5_generation == 2 and row.uc5_binding is None
    assert not (await test_db.scalars(select(ProjectDraft))).all()


async def test_generation_is_insert_only_even_for_orm_writes(test_db):
    test_db.add(ChatSession(id="old", user_id="owner", title="Old"))
    await test_db.commit()
    row = await test_db.get(ChatSession, "old")
    row.uc5_generation = 2
    with pytest.raises(ValueError, match="INSERT-only"):
        await test_db.commit()
    await test_db.rollback()
    assert (await test_db.get(ChatSession, "old")).uc5_generation is None


@pytest.mark.parametrize(
    "generation,binding", [(99, None), (None, "project_draft_v2"), (2, "legacy_v1")]
)
async def test_database_rejects_unknown_or_conflicting_marker_pairs(test_db, generation, binding):
    from sqlalchemy.exc import IntegrityError

    test_db.add(
        ChatSession(
            id="bad", user_id="owner", title="Bad", uc5_generation=generation, uc5_binding=binding
        )
    )
    with pytest.raises(IntegrityError):
        await test_db.commit()
    await test_db.rollback()
    assert await test_db.get(ChatSession, "bad") is None


async def test_new_session_without_uc5_role_cannot_enroll(client, test_db, monkeypatch):
    from app.core.config import get_settings
    from app.features.chat.intent_router import IntentDecision, RoutingResult

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    monkeypatch.setattr(
        "app.features.chat.service.classify_intent",
        AsyncMock(return_value=RoutingResult(IntentDecision(intent="uc5"))),
    )
    response = await client.post(
        "/ai/chat/messages",
        headers={"X-User-Id": "admin", "X-User-Role": "ADMIN"},
        data={"message": "Create project", "uc5_generation": "2"},
    )
    assert response.status_code == 403
    row = (await test_db.scalars(select(ChatSession))).one()
    assert row.uc5_generation is None and row.uc5_binding is None
