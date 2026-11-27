"""Real resolver/cache/HTTP/SSE; stub only model/classifier/PDF external boundaries."""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.agents.runner import AgentRunOutput, AgentStreamDelta, AgentStreamDone, AgentStreamMeta
from app.db.models import ChatMessage, ChatSession, ProjectDraft, UC5RequirementSession
from app.db.repositories.chat import ChatRepository
from app.features.chat.intent_router import IntentDecision, RoutingResult

FAKE_GENERAL = "Saved and confirmedDraft: synthetic cached general output"


def events(response):
    return [
        (block.splitlines()[0][7:], json.loads(block.split("data: ", 1)[1]))
        for block in response.text.split("\n\n")
        if block.startswith("event: ")
    ]


def message_id(response, stream):
    return (
        next(data["messageId"] for name, data in events(response) if name == "meta")
        if stream
        else response.json()["data"]["messageId"]
    )


def assert_conflict(response, stream):
    assert FAKE_GENERAL not in response.text
    if stream:
        assert response.status_code == 200
        data = events(response)
        assert [name for name, _ in data] == ["error"]
        assert data[0][1]["errorCode"] == "CHAT_IDEMPOTENCY_CONFLICT"
    else:
        assert response.status_code == 409
        assert response.json()["errorCode"] == "CHAT_IDEMPOTENCY_CONFLICT"


@pytest.fixture
async def eligible(test_db, mock_user, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    test_db.add(
        ChatSession(
            id="eligible-cache", user_id=mock_user.user_id, title="Eligible", uc5_generation=2
        )
    )
    await test_db.commit()
    counts = {"model": 0, "route": 0, "pdf": [], "intent": "general"}

    async def classify(*args, **kwargs):
        counts["route"] += 1
        return RoutingResult(IntentDecision(intent=counts["intent"]))

    async def run(**kwargs):
        counts["model"] += 1
        return AgentRunOutput(FAKE_GENERAL, [], [], 2, 3, "synthetic-run", "scripted", 1)

    async def stream(**kwargs):
        counts["model"] += 1
        yield AgentStreamMeta("synthetic-run", "scripted", "synthetic-trace")
        yield AgentStreamDelta(FAKE_GENERAL)
        yield AgentStreamDone(FAKE_GENERAL, [], [], 2, 3, 1, "synthetic-run", "scripted")

    async def legacy(*args, **kwargs):
        raise AssertionError("An eligible session must never invoke legacy SRS")

    async def pdf(content, **kwargs):
        counts["pdf"].append(content)
        return SimpleNamespace(text="Synthetic document", removed={})

    monkeypatch.setattr("app.features.chat.service.classify_intent", classify)
    monkeypatch.setattr("app.features.chat.service.run_agent", run)
    monkeypatch.setattr("app.features.chat.service.stream_agent", stream)
    monkeypatch.setattr("app.features.chat.service.UC5Orchestrator.handle", legacy)
    monkeypatch.setattr("app.features.chat.service.prepare_cv_text", pdf)
    monkeypatch.setattr("app.features.chat.service.validate_pdf_bytes", lambda *args: 1)
    return counts


@pytest.mark.parametrize("stream", [False, True])
async def test_eligible_legacy_cache_cannot_substitute_fake_general_for_new_uc5_input(
    client, test_db, mock_user, eligible, stream
):
    await ChatRepository(test_db).save_turn(
        "eligible-cache",
        mock_user.user_id,
        "Explain period",
        FAKE_GENERAL,
        [],
        [],
        client_message_id="X",
    )
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={
            "sessionId": "eligible-cache",
            "clientMessageId": "X",
            "message": "Create a Project Draft",
        },
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 0
    assert await test_db.scalar(select(func.count()).select_from(ChatMessage)) == 2
    assert await test_db.scalar(select(func.count()).select_from(ProjectDraft)) == 0
    assert await test_db.scalar(select(func.count()).select_from(UC5RequirementSession)) == 0


@pytest.mark.parametrize(
    "first_stream,retry_stream", [(False, False), (True, True), (False, True), (True, False)]
)
@pytest.mark.parametrize("intent", ["general", "uc2_cv"])
async def test_same_general_input_replays_original_pair_without_model_or_route(
    client, test_db, eligible, first_stream, retry_stream, intent
):
    eligible["intent"] = intent
    body = {
        "sessionId": "eligible-cache",
        "clientMessageId": "same",
        "message": "Explain period",
        "context": "Non-date advice",
    }
    first = await client.post(f"/ai/chat/messages?stream={str(first_stream).lower()}", data=body)
    assert first.status_code == 200
    first_id = message_id(first, first_stream)
    retry = await client.post(f"/ai/chat/messages?stream={str(retry_stream).lower()}", data=body)
    assert retry.status_code == 200 and message_id(retry, retry_stream) == first_id
    assert FAKE_GENERAL in retry.text
    assert eligible["model"] == eligible["route"] == 1
    assert await test_db.scalar(select(func.count()).select_from(ChatMessage)) == 2
    assert (await test_db.get(ChatSession, "eligible-cache")).uc5_binding is None


@pytest.mark.parametrize("stream", [False, True])
async def test_changed_uc5_input_with_current_metadata_conflicts_before_reply(
    client, test_db, eligible, stream
):
    body = {"sessionId": "eligible-cache", "clientMessageId": "same", "message": "Explain period"}
    await client.post("/ai/chat/messages", data=body)
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data=body | {"message": "Create a Project Draft"},
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 1
    assert await test_db.scalar(select(func.count()).select_from(ChatMessage)) == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("changed", ["context", "bytes", "filename", "mime", "order"])
async def test_request_identity_binds_context_and_actual_attachment_inputs(
    client, test_db, eligible, stream, changed
):
    body = {
        "sessionId": "eligible-cache",
        "clientMessageId": "files",
        "message": "Explain document",
        "context": "first",
    }
    files = [
        ("files", ("a.pdf", b"synthetic-a", "application/pdf")),
        ("files", ("b.pdf", b"synthetic-b", "application/pdf")),
    ]
    first = await client.post("/ai/chat/messages", data=body, files=files)
    assert first.status_code == 200
    assert eligible["pdf"] == [b"synthetic-a", b"synthetic-b"]
    if changed == "context":
        body = body | {"context": "second"}
    elif changed == "order":
        files = list(reversed(files))
    else:
        name, content, mime = files[0][1]
        files = [
            (
                "files",
                (
                    "different.pdf" if changed == "filename" else name,
                    b"changed-bytes" if changed == "bytes" else content,
                    "application/octet-stream" if changed == "mime" else mime,
                ),
            ),
            files[1],
        ]
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}", data=body, files=files
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 1
    assert eligible["pdf"] == [b"synthetic-a", b"synthetic-b"]


@pytest.mark.parametrize("stream", [False, True])
async def test_same_attachments_replay_without_extraction_or_duplicate(
    client, test_db, eligible, stream
):
    body = {"sessionId": "eligible-cache", "clientMessageId": "file", "message": "Explain document"}
    files = [("files", ("a.pdf", b"synthetic-a", "application/pdf"))]
    first = await client.post("/ai/chat/messages", data=body, files=files)
    retry = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}", data=body, files=files
    )
    assert retry.status_code == 200
    assert message_id(retry, stream) == message_id(first, False)
    assert eligible["pdf"] == [b"synthetic-a"]
    assert eligible["model"] == eligible["route"] == 1
    assert await test_db.scalar(select(func.count()).select_from(ChatMessage)) == 2


@pytest.mark.parametrize("stream", [False, True])
async def test_old_cache_even_same_display_text_has_no_proven_request_identity(
    client, test_db, mock_user, eligible, stream
):
    await ChatRepository(test_db).save_turn(
        "eligible-cache",
        mock_user.user_id,
        "Explain period",
        FAKE_GENERAL,
        [],
        [],
        client_message_id="old",
    )
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "eligible-cache", "clientMessageId": "old", "message": "Explain period"},
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_eligible_uc5_route_is_not_a_draft_receipt_even_with_matching_digest(
    client, test_db, mock_user, eligible, stream
):
    from app.core.config import get_settings
    from app.features.chat.cache_identity import canonical_request_digest

    digest = await canonical_request_digest(
        "Create a Project Draft", None, None, mock_user.role, get_settings()
    )
    await ChatRepository(test_db).save_turn(
        "eligible-cache",
        mock_user.user_id,
        "Create a Project Draft",
        FAKE_GENERAL,
        [],
        [],
        client_message_id="uc5",
        request_identity={"version": 1, "digest": digest, "intent": "uc5", "model": "scripted"},
    )
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={
            "sessionId": "eligible-cache",
            "clientMessageId": "uc5",
            "message": "Create a Project Draft",
        },
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "metadata",
    [None, {}, {"version": 99, "digest": "a" * 64, "intent": "general", "model": "scripted"}],
)
async def test_unmarked_legacy_cache_metadata_is_not_retrofitted(
    client, test_db, mock_user, eligible, stream, metadata
):
    test_db.add(ChatSession(id="unmarked-cache", user_id=mock_user.user_id, title="Historical"))
    await test_db.commit()
    await ChatRepository(test_db).save_turn(
        "unmarked-cache",
        mock_user.user_id,
        "Explain",
        FAKE_GENERAL,
        [],
        [],
        client_message_id="old",
        request_identity=metadata,
    )
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "unmarked-cache", "clientMessageId": "old", "message": "Explain"},
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 0
    assert (await test_db.get(ChatSession, "unmarked-cache")).uc5_generation is None


@pytest.mark.parametrize("stream", [False, True])
async def test_incomplete_pair_cannot_replay_success_or_restart_model(
    client, test_db, mock_user, eligible, stream
):
    from app.core.config import get_settings
    from app.features.chat.cache_identity import canonical_request_digest

    digest = await canonical_request_digest("Explain", None, None, mock_user.role, get_settings())
    await ChatRepository(test_db).save_turn(
        "eligible-cache",
        mock_user.user_id,
        "Explain",
        FAKE_GENERAL,
        [],
        [],
        client_message_id="partial",
        status="interrupted",
        request_identity={"version": 1, "digest": digest, "intent": "general", "model": "scripted"},
    )
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data={"sessionId": "eligible-cache", "clientMessageId": "partial", "message": "Explain"},
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_changed_role_cannot_reuse_old_general_result(client, test_db, eligible, stream):
    body = {"sessionId": "eligible-cache", "clientMessageId": "role", "message": "Explain"}
    await client.post("/ai/chat/messages", data=body)
    owner = (await test_db.get(ChatSession, "eligible-cache")).user_id
    response = await client.post(
        f"/ai/chat/messages?stream={str(stream).lower()}",
        data=body,
        headers={"X-User-Id": owner, "X-User-Role": "ADMIN"},
    )
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_duplicate_stored_client_identity_is_ambiguous_not_a_cached_success(
    client, test_db, mock_user, eligible, stream
):
    body = {"sessionId": "eligible-cache", "clientMessageId": "duplicate", "message": "Explain"}
    await client.post("/ai/chat/messages", data=body)
    first = await test_db.scalar(select(ChatMessage).where(ChatMessage.role == "user"))
    await ChatRepository(test_db).save_turn(
        "eligible-cache",
        mock_user.user_id,
        "Explain",
        FAKE_GENERAL,
        [],
        [],
        client_message_id="duplicate",
        request_identity=first.request_identity,
    )
    response = await client.post(f"/ai/chat/messages?stream={str(stream).lower()}", data=body)
    assert_conflict(response, stream)
    assert eligible["model"] == eligible["route"] == 1
    assert await test_db.scalar(select(func.count()).select_from(ChatMessage)) == 4


@pytest.mark.parametrize("stream", [False, True])
async def test_owned_existing_v1_can_replay_its_verified_uc5_pair(
    client, test_db, mock_user, eligible, monkeypatch, stream
):
    from evals.uc5.legacy_fixture import seed_historical_v1

    test_db.add(ChatSession(id="v1-cache", user_id=mock_user.user_id, title="Historical V1"))
    await test_db.commit()
    await seed_historical_v1(test_db, mock_user, "v1-cache")
    legacy_calls = []

    async def legacy(*args, **kwargs):
        legacy_calls.append(1)
        return "Historical V1 scripted response"

    monkeypatch.setattr("app.features.chat.service.UC5Orchestrator.handle", legacy)
    body = {"sessionId": "v1-cache", "clientMessageId": "v1", "message": "Continue"}
    first = await client.post("/ai/chat/messages", data=body)
    assert first.status_code == 200
    replay = await client.post(f"/ai/chat/messages?stream={str(stream).lower()}", data=body)
    assert replay.status_code == 200
    assert message_id(replay, stream) == message_id(first, False)
    assert "Historical V1 scripted response" in replay.text
    assert len(legacy_calls) == 1
    assert eligible["model"] == eligible["route"] == 0
