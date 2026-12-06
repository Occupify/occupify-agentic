"""Regression tests for UC2/UC3/UC4 + Embedder production hotfixes."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import PendingRollbackError

from app.core.security import CurrentUser
from app.db.models import ChatSession
from app.db.repositories.chat import ChatRepository
from app.features.career_rag.pipeline import IngestionPipeline
from app.features.career_rag.retrieval import CareerKnowledgeRetriever
from app.features.chat.intent_router import (
    ChatIntent,
    IntentDecision,
    RoutingResult,
    is_explicit_applicant_ranking_request,
)
from app.features.chat.service import ChatService
from app.features.project_drafts.routing import WorkflowKind


@pytest.mark.parametrize(
    "prompt,expected",
    [
        ("Rồi thế đánh giá và xếp hạng các ứng viên tuyển vị trí Frontend dev đi", True),
        ("Strictly use rank_applicants_for_job please", True),
        ("Rank applicants for my Backend Java job", True),
        ("Sàng lọc hồ sơ ứng tuyển cho dự án này", True),
        ("Tôi muốn tạo một website bán hàng có giỏ hàng", False),
        ("Có", False),
        ("Cải thiện CV của tôi giúp nhé", False),
    ],
)
def test_uc3_explicit_applicant_ranking_detection(prompt: str, expected: bool):
    assert is_explicit_applicant_ranking_request(prompt) is expected


@pytest.mark.parametrize("workflow_kind", [WorkflowKind.UNMARKED, WorkflowKind.DRAFT])
async def test_uc3_request_bypasses_uc5_router_and_session_affinity(
    monkeypatch, workflow_kind: WorkflowKind
):
    service = ChatService(MagicMock())
    service.chat_repo.get_session = AsyncMock(return_value=object())
    service.chat_repo.get_recent_messages = AsyncMock(return_value=[])
    service._workflow_kind = AsyncMock(return_value=workflow_kind)
    classifier = AsyncMock(return_value=RoutingResult(IntentDecision(intent=ChatIntent.UC5)))
    monkeypatch.setattr("app.features.chat.service.classify_intent", classifier)

    result = await service._route_turn(
        CurrentUser(user_id="recruiter-1"),
        "sess-1",
        "Đánh giá và xếp hạng các ứng viên cho vị trí Frontend dev",
        [],
    )
    assert result.decision.intent == ChatIntent.GENERAL
    classifier.assert_not_awaited()


async def test_save_turn_recovers_from_pending_rollback(test_db):
    session_id = "sess-rollback"
    test_db.add(ChatSession(id=session_id, user_id="u1", title="Test"))
    await test_db.commit()

    repo = ChatRepository(test_db)
    original_get = test_db.get
    calls = {"n": 0}

    async def flaky_get(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PendingRollbackError("simulated invalid transaction")
        return await original_get(*args, **kwargs)

    with patch.object(test_db, "get", side_effect=flaky_get):
        user_msg, asst_msg = await repo.save_turn(
            session_id=session_id,
            user_id="u1",
            user_display_text="Chấp thuận",
            assistant_display_text="Đã lưu",
            user_model_messages=[],
            assistant_model_messages=[],
        )

    assert calls["n"] == 2
    assert user_msg.display_text == "Chấp thuận"
    assert asst_msg.display_text == "Đã lưu"


def test_career_rag_uses_singleton_embedder(monkeypatch):
    sentinel = object()
    get_embedder_mock = MagicMock(return_value=sentinel)
    monkeypatch.setattr("app.features.career_rag.retrieval.get_embedder", get_embedder_mock)
    monkeypatch.setattr("app.features.career_rag.pipeline.get_embedder", get_embedder_mock)

    retriever = CareerKnowledgeRetriever(MagicMock())
    pipeline = IngestionPipeline(MagicMock())

    assert retriever._get_embedder() is sentinel
    assert pipeline._get_embedder() is sentinel
    assert get_embedder_mock.call_count == 2
