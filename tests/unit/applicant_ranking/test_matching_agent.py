from unittest.mock import AsyncMock, patch

import pytest

from app.features.applicant_ranking.matching_agent import ApplicantMatchingAgent
from app.features.applicant_ranking.schemas import (
    ApplicantInput,
    ApplicantRankingTaskInput,
    MatchClassification,
    TargetJobSpec,
)
from app.features.job_match.schemas import RunOutcome
from app.skill_schemas.candidate import CandidateProfile


@pytest.mark.asyncio
async def test_matching_agent_screens_valid_and_isolates_invalid_cvs():
    jd = TargetJobSpec(
        project_id="p1",
        job_id="j1",
        project_title="Hospital Booking Backend",
        title="Senior Java Backend",
        required_skills=["Java", "Spring Boot"],
        requirements=["3+ years Java"],
    )
    profile = CandidateProfile(skills=["Java", "Spring Boot"], target_roles=["Backend Engineer"])
    agent = ApplicantMatchingAgent()

    with (
        patch(
            "app.features.applicant_ranking.matching_agent.extract_profile",
            new_callable=AsyncMock,
            return_value=(profile, RunOutcome.OK, []),
        ),
        patch(
            "app.features.applicant_ranking.matching_agent.match_skills_for_project",
            new_callable=AsyncMock,
            return_value=(
                {
                    "j1": {
                        "matched": [
                            {"name": "Java", "source": "exact"},
                            {"name": "Spring Boot", "source": "exact"},
                        ],
                        "missing": [],
                        "coverage": 1.0,
                    }
                },
                [],
            ),
        ),
    ):
        out = await agent.run(
            ApplicantRankingTaskInput(
                target_jobs=[jd],
                applicants=[
                    ApplicantInput(
                        applicant_id="cv-valid",
                        label="Candidate A",
                        cv_text="# SKILLS\nJava, Spring Boot\n# EXPERIENCE\n4 years Java Backend",
                    ),
                    ApplicantInput(
                        applicant_id="cv-bad",
                        label="Invoice PDF",
                        cv_text="Restaurant invoice total 250,000 VND",
                    ),
                ],
            )
        )

    assert len(out.invalid_applicants) == 1
    assert out.invalid_applicants[0]["applicant_id"] == "cv-bad"
    assert len(out.classified_matches) == 1
    assert out.classified_matches[0].applicant_id == "cv-valid"
    assert out.classified_matches[0].classification == MatchClassification.STRONG_MATCH
