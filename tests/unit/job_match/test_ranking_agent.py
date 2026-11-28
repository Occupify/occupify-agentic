from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.features.job_match.multi_agent.coordinator import aggregate_parallel_results
from app.features.job_match.multi_agent.explainer_agent import ExplainerAgent
from app.features.job_match.multi_agent.ranking_agent import RankingAgent
from app.features.job_match.multi_agent.schemas import (
    ClassifiedJobMatch,
    MatchClassification,
    MatchingAgentOutput,
    OrchestratorBrief,
)
from app.features.job_match.ports import MatchCriteria
from app.skill_schemas.candidate import CandidateProfile


@pytest.mark.asyncio
async def test_ranking_and_explainer_parallel_aggregation():
    profile = CandidateProfile(skills=["Python", "FastAPI"], experience_level="INTERMEDIATE")
    matching_out = MatchingAgentOutput(
        profile=profile,
        classified_matches=[
            ClassifiedJobMatch(
                project_id="p1",
                job_id="j_low",
                title="Junior QA",
                classification=MatchClassification.PARTIAL_MATCH,
                skill_coverage=0.45,
                matched_skills=[{"name": "Python"}],
                missing_skills=["Selenium"],
                raw_job={"experience_level": "INTERMEDIATE", "requirements": ["Selenium"]},
            ),
            ClassifiedJobMatch(
                project_id="p2",
                job_id="j_high",
                title="FastAPI Backend",
                classification=MatchClassification.STRONG_MATCH,
                skill_coverage=0.95,
                matched_skills=[{"name": "Python"}, {"name": "FastAPI"}],
                missing_skills=[],
                raw_job={"experience_level": "INTERMEDIATE", "requirements": ["Python", "FastAPI"]},
            ),
        ],
    )

    brief = OrchestratorBrief(lang="vi")
    rank_out = await RankingAgent().run(matching_out, criteria=MatchCriteria(), brief=brief)
    exp_out = await ExplainerAgent().run(matching_out, brief=brief, run_llm_assessment=False)
    aggregated = aggregate_parallel_results(rank_out, exp_out)

    assert len(aggregated.ranked_items) == 2
    assert aggregated.ranked_items[0].job_id == "j_high"
    assert aggregated.ranked_items[0].rank == 1
    assert aggregated.ranked_items[0].match_score > aggregated.ranked_items[1].match_score
    assert "STRONG_MATCH" in aggregated.ranked_items[0].explanation


@pytest.mark.asyncio
async def test_explainer_double_check_catches_fabricated_requirement():
    profile = CandidateProfile(skills=["Python"])
    matching_out = MatchingAgentOutput(
        profile=profile,
        classified_matches=[
            ClassifiedJobMatch(
                project_id="p1",
                job_id="j1",
                title="Python Dev",
                classification=MatchClassification.STRONG_MATCH,
                skill_coverage=0.9,
                matched_skills=[{"name": "Python"}],
                missing_skills=[],
                raw_job={"requirements": ["Python 3.13"]},
            )
        ],
    )

    fake_assessed = (
        {
            "project_id": "p1",
            "jobs": [
                {
                    "job_id": "j1",
                    "summary": "Good fit",
                    "requirements": [
                        {"status": "MET", "text": "Fabricated Blockchain Requirement"}
                    ],
                }
            ],
        },
        [],
    )

    with patch(
        "app.features.job_match.multi_agent.explainer_agent.assess_single_project",
        new_callable=AsyncMock,
        return_value=fake_assessed,
    ):
        out = await ExplainerAgent().run(
            matching_output=matching_out,
            brief=OrchestratorBrief(lang="en"),
            run_llm_assessment=True,
        )

    assert out.rejected_hallucinations >= 1
    assert out.explanations_by_job["j1"].double_check_passed is False


def test_score_reranker_uses_score_batch_with_pairs():
    profile = CandidateProfile(skills=["Java", "Spring Boot"])
    candidates = [
        ClassifiedJobMatch(
            project_id="p1",
            job_id="j1",
            title="Java Backend",
            classification=MatchClassification.STRONG_MATCH,
            skill_coverage=0.9,
            raw_job={"description": "Spring Boot API", "skills": ["Java", "Spring Boot"]},
        ),
        ClassifiedJobMatch(
            project_id="p2",
            job_id="j2",
            title="Frontend React",
            classification=MatchClassification.WEAK_MATCH,
            skill_coverage=0.1,
            raw_job={"description": "React UI", "skills": ["React"]},
        ),
    ]

    fake_reranker = MagicMock()
    fake_reranker.score_batch.return_value = [0.92, 0.15]
    fake_settings = MagicMock(ML_ENABLED=True)

    with (
        patch(
            "app.features.job_match.multi_agent.ranking_agent.get_settings",
            return_value=fake_settings,
        ),
        patch(
            "app.features.job_match.multi_agent.ranking_agent.get_reranker",
            return_value=fake_reranker,
        ),
    ):
        scores, available = RankingAgent._score_reranker(profile, candidates)

    assert available is True
    assert scores == {"j1": 0.92, "j2": 0.15}
    fake_reranker.score_batch.assert_called_once()
    pairs = fake_reranker.score_batch.call_args[0][0]
    assert len(pairs) == 2
    assert all(
        isinstance(p, tuple) and len(p) == 2 and all(isinstance(x, str) for x in p) for p in pairs
    )


@pytest.mark.asyncio
async def test_ranking_agent_filters_non_fitting_jobs_for_no_match():
    """Jobs below the fit threshold (S < 0.45) must be filtered out so NO_MATCH triggers."""
    profile = CandidateProfile(skills=["Nursing", "Patient Care"], experience_level="ENTRY")
    matching_out = MatchingAgentOutput(
        profile=profile,
        classified_matches=[
            ClassifiedJobMatch(
                project_id="p1",
                job_id="j1",
                title="Senior Kubernetes Architect",
                classification=MatchClassification.NO_MATCH,
                skill_coverage=0.0,
                matched_skills=[],
                missing_skills=["Kubernetes", "AWS", "Terraform"],
                raw_job={"experience_level": "EXPERT", "requirements": ["5+ years K8s"]},
            )
        ],
    )
    rank_out = await RankingAgent().run(matching_out, criteria=MatchCriteria())
    assert rank_out.ranked_items == []
