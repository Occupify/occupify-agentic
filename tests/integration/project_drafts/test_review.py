"""Separate-session M4 persistence on isolated file SQLite/optional PG schema."""

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from app.core.errors import AppError
from app.db.models import ProjectDraftPreview
from app.features.project_drafts.agent import draft_agent
from app.features.project_drafts.description import description_agent
from app.features.project_drafts.schemas import FactCandidate
from app.features.project_drafts.service import ProjectDraftService
from tests.integration.project_drafts.test_persistence import OWNER
from tests.integration.project_drafts.test_persistence import draft_maker as draft_maker
from tests.unit.test_project_drafts_review import (
    DESCRIPTION,
    facts,
    ready,
    seed,
    turn,
    understanding,
)


async def test_composition_interleaved_edit_from_second_session_is_not_attached(
    draft_maker, monkeypatch
):
    async with draft_maker() as first:
        sid = await seed(first, OWNER, monkeypatch)

        async def concurrent(messages, info):
            async with draft_maker() as second:
                svc = ProjectDraftService(second, OWNER)
                current = await svc.get_state(sid)
                await svc.apply(
                    sid,
                    current.revision,
                    [
                        FactCandidate(
                            field_id="title",
                            value="Concurrent File DB",
                            raw_text="Concurrent File DB",
                        )
                    ],
                    client_message_id="race",
                    input_digest="f" * 64,
                )
            return ModelResponse(parts=[TextPart(DESCRIPTION)])

        with (
            draft_agent.override(model=understanding(facts(view=True))),
            description_agent.override(model=FunctionModel(concurrent)),
            pytest.raises(AppError),
        ):
            await turn(first, OWNER, sid)
    async with draft_maker() as check:
        state = await ProjectDraftService(check, OWNER).get_state(sid)
        assert state.slots["title"].value == "Concurrent File DB" and state.active_preview is None
        assert not (await check.scalars(select(ProjectDraftPreview))).all()


async def test_preview_immutable_row_cannot_be_overwritten_by_orm(draft_maker, monkeypatch):
    async with draft_maker() as db:
        sid, state, _ = await ready(db, OWNER, monkeypatch)
        row = await db.get(ProjectDraftPreview, (state.draft_id, 1))
        original = row.content_hash
        row.content_hash = "0" * 64
        with pytest.raises(ValueError, match="immutable"):
            await db.commit()
        await db.rollback()
    async with draft_maker() as check:
        row = await check.get(ProjectDraftPreview, (state.draft_id, 1))
        assert row.content_hash == original
