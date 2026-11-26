from unittest.mock import AsyncMock, patch

import pytest

from app.features.job_match.multi_agent.matching_agent import MatchingAgent
from app.features.job_match.multi_agent.schemas import MatchClassification
from app.features.job_match.ports import IndexHit, IndexRow, MatchCriteria, PipelineOptions
from app.features.job_match.schemas import RunOutcome
from app.skill_schemas.candidate import CandidateProfile


def _make_fake_store(rows: list[IndexRow]):
    store = AsyncMock()
    store.is_usable = lambda: True
    hits = [
        IndexHit(job_id=r.job_id, project_id=r.project_id, rank=i + 1, score=0.9)
        for i, r in enumerate(rows)
    ]
    store.hybrid_search.return_value = ([hits], hits)
    store.get_rows.return_value = rows
    return store


@pytest.mark.asyncio
async def test_matching_agent_catalog_strong_match():
    profile = CandidateProfile(
        skills=["Python", "FastAPI", "PostgreSQL"],
        target_roles=["Backend Developer"],
    )
    row = IndexRow(
        job_id="j1",
        project_id="p1",
        project_title="FastAPI Backend Platform",
        project_description="Backend project",
        job_title="Python Backend Engineer",
        job_description="Build APIs",
        skills=["Python", "FastAPI"],
        requirements=["3+ years Python"],
        project_status="OPEN",
        job_status="RECRUITING",
        doc_text="Python Backend Engineer FastAPI",
    )
    agent = MatchingAgent(store=_make_fake_store([row]))

    with (
        patch(
            "app.features.job_match.multi_agent.matching_agent.extract_profile",
            new_callable=AsyncMock,
            return_value=(profile, RunOutcome.OK, []),
        ),
        patch(
            "app.features.job_match.multi_agent.matching_agent.match_skills_for_project",
            new_callable=AsyncMock,
            return_value=(
                {
                    "j1": {
                        "matched": [{"name": "Python", "source": "exact"}],
                        "missing": [],
                        "coverage": 0.9,
                    }
                },
                [],
            ),
        ),
    ):
        out = await agent.run(
            cv_text="Python FastAPI PostgreSQL developer",
            criteria=MatchCriteria(),
            options=PipelineOptions(dense=False),
        )

    assert len(out.classified_matches) == 1
    assert out.classified_matches[0].classification == MatchClassification.STRONG_MATCH
    assert out.classified_matches[0].skill_coverage == 0.9
