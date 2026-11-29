from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.features.applicant_ranking.coordinator import aggregate_parallel_results
from app.features.applicant_ranking.explainer_agent import ApplicantExplainerAgent
from app.features.applicant_ranking.ranking_agent import ApplicantRankingAgent
from app.features.applicant_ranking.schemas import (
    ClassifiedApplicantMatch,
    MatchClassification,
    MatchingAgentOutput,
    OrchestratorBrief,
    TargetJobSpec,
)
from app.skill_schemas.candidate import CandidateProfile


@pytest.mark.asyncio
async def test_ranking_and_explainer_parallel_aggregation_orders_applicants():
    jd = TargetJobSpec(
        project_id="p1",
        job_id="j1",
        project_title="Hospital Platform",
        title="Senior Java Backend",
        required_skills=["Java", "Spring Boot"],
        experience_level="EXPERT",
        requirements=["3+ years Java"],
    )
    matching_out = MatchingAgentOutput(
        target_jobs=[jd],
        classified_matches=[
            ClassifiedApplicantMatch(
                applicant_id="app-weak",
                label="Weak Candidate",
                project_id="p1",
                job_id="j1",
                project_title="Hospital Platform",
                job_title="Senior Java Backend",
                classification=MatchClassification.NO_MATCH,
                skill_coverage=0.0,
                matched_skills=[],
                missing_skills=["Java", "Spring Boot"],
                profile=CandidateProfile(skills=["Nursing"], experience_level="ENTRY"),
                raw_job=jd.model_dump(),
            ),
            ClassifiedApplicantMatch(
                applicant_id="app-strong",
                label="Strong Candidate",
                project_id="p1",
                job_id="j1",
                project_title="Hospital Platform",
                job_title="Senior Java Backend",
                classification=MatchClassification.STRONG_MATCH,
                skill_coverage=1.0,
                matched_skills=[{"name": "Java"}, {"name": "Spring Boot"}],
                missing_skills=[],
                profile=CandidateProfile(skills=["Java", "Spring Boot"], experience_level="EXPERT"),
                raw_job=jd.model_dump(),
            ),
        ],
    )

    brief = OrchestratorBrief(lang="vi")
    rank_out = await ApplicantRankingAgent().run(matching_out, brief=brief)
    exp_out = await ApplicantExplainerAgent().run(
        matching_out, brief=brief, run_llm_assessment=False
    )
    agg = aggregate_parallel_results(rank_out, exp_out)

    assert len(agg.boards) == 1
    board = agg.boards[0]
    assert [a.applicant_id for a in board.ranked_applicants] == ["app-strong", "app-weak"]
    assert board.ranked_applicants[0].fits is True
    assert board.ranked_applicants[1].fits is False
    assert board.fitting_count == 1
    assert "Java, Spring Boot" in board.ranked_applicants[0].explanation
    assert "STRONG_MATCH" not in board.ranked_applicants[0].explanation


@pytest.mark.asyncio
async def test_explainer_double_check_catches_fabricated_requirement():
    jd = TargetJobSpec(
        project_id="p1",
        job_id="j1",
        title="Java Dev",
        required_skills=["Java"],
        requirements=["3+ years Java"],
    )
    matching_out = MatchingAgentOutput(
        target_jobs=[jd],
        classified_matches=[
            ClassifiedApplicantMatch(
                applicant_id="app-1",
                project_id="p1",
                job_id="j1",
                job_title="Java Dev",
                classification=MatchClassification.STRONG_MATCH,
                skill_coverage=1.0,
                matched_skills=[{"name": "Java"}],
                missing_skills=[],
                profile=CandidateProfile(skills=["Java"]),
                raw_job=jd.model_dump(),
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
                    "requirement_checks": [
                        {
                            "status": "MET",
                            "text": "Fabricated Blockchain Experience",
                            "evidence": "",
                        }
                    ],
                }
            ],
        },
        [],
    )
    with patch(
        "app.features.applicant_ranking.explainer_agent.assess_single_project",
        new_callable=AsyncMock,
        return_value=fake_assessed,
    ):
        out = await ApplicantExplainerAgent().run(
            matching_output=matching_out,
            brief=OrchestratorBrief(lang="en"),
            run_llm_assessment=True,
        )

    assert out.rejected_hallucinations >= 1
    assert out.explanations["j1::app-1"].double_check_passed is False


def test_score_reranker_uses_score_batch_with_pairs():
    jd = TargetJobSpec(project_id="p1", job_id="j1", title="Java Backend", required_skills=["Java"])
    cands = [
        ClassifiedApplicantMatch(
            applicant_id="a1",
            project_id="p1",
            job_id="j1",
            job_title="Java Backend",
            classification=MatchClassification.STRONG_MATCH,
            skill_coverage=1.0,
            profile=CandidateProfile(skills=["Java", "Spring Boot"]),
            raw_job=jd.model_dump(),
        ),
        ClassifiedApplicantMatch(
            applicant_id="a2",
            project_id="p1",
            job_id="j1",
            job_title="Java Backend",
            classification=MatchClassification.NO_MATCH,
            skill_coverage=0.0,
            profile=CandidateProfile(skills=["Nursing"]),
            raw_job=jd.model_dump(),
        ),
    ]
    fake_reranker = MagicMock()
    fake_reranker.score_batch.return_value = [0.91, 0.12]
    fake_settings = MagicMock(ML_ENABLED=True)

    with (
        patch(
            "app.features.applicant_ranking.ranking_agent.get_settings", return_value=fake_settings
        ),
        patch(
            "app.features.applicant_ranking.ranking_agent.get_reranker", return_value=fake_reranker
        ),
    ):
        scores, available = ApplicantRankingAgent._score_reranker(cands)

    assert available is True
    assert scores == {"j1::a1": 0.91, "j1::a2": 0.12}
    fake_reranker.score_batch.assert_called_once()
