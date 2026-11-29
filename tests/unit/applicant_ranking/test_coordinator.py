from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agents.deps import AgentDeps
from app.core.security import CurrentUser
from app.features.applicant_ranking.coordinator import ApplicantRankingCoordinator
from app.features.applicant_ranking.schemas import (
    ApplicantExplanation,
    ApplicantInput,
    ApplicantRankingTaskInput,
    ClassifiedApplicantMatch,
    ExplainerAgentOutput,
    JobRankingBoard,
    MatchClassification,
    MatchingAgentOutput,
    RankingAgentOutput,
    TargetJobSpec,
    VerifiedRankedApplicant,
)
from app.skill_schemas.candidate import CandidateProfile


def _scripted_coordinator_model(call_order: list[str]) -> FunctionModel:
    step = {"i": 0}

    def model_fn(messages, info: AgentInfo) -> ModelResponse:
        i = step["i"]
        step["i"] += 1
        if i == 0:
            call_order.append("summon_matching_agent")
            return ModelResponse(parts=[ToolCallPart("summon_matching_agent", {})])
        if i == 1:
            call_order.append("summon_parallel_review_agents")
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "summon_parallel_review_agents",
                        {"focus_notes": "Prioritize Java & Spring Boot evidence"},
                    )
                ]
            )
        call_order.append("final_result")
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "final_result",
                    {
                        "status": "OK",
                        "summary": "Applicant a1 is the strongest fit.",
                        "top_applicant_ids": ["a1"],
                        "key_gaps": ["Kubernetes"],
                    },
                )
            ]
        )

    return FunctionModel(model_fn)


@pytest.mark.asyncio
async def test_uc3_coordinator_orchestrates_3_levels_and_emits_on_stage():
    jd = TargetJobSpec(project_id="p1", job_id="j1", title="Java Backend", required_skills=["Java"])
    matcher = AsyncMock()
    matcher.run.return_value = MatchingAgentOutput(
        target_jobs=[jd],
        classified_matches=[
            ClassifiedApplicantMatch(
                applicant_id="a1",
                label="Candidate #1",
                project_id="p1",
                job_id="j1",
                job_title="Java Backend",
                classification=MatchClassification.STRONG_MATCH,
                skill_coverage=1.0,
                matched_skills=[{"name": "Java"}],
                missing_skills=[],
                profile=CandidateProfile(skills=["Java"]),
                raw_job=jd.model_dump(),
            )
        ],
        tokens_in=5000,
        tokens_out=1000,
    )
    ranker = AsyncMock()
    ranker.run.return_value = RankingAgentOutput(
        boards=[
            JobRankingBoard(
                project_id="p1",
                job_id="j1",
                job_title="Java Backend",
                fitting_count=1,
                ranked_applicants=[
                    VerifiedRankedApplicant(
                        rank=1,
                        applicant_id="a1",
                        label="Candidate #1",
                        project_id="p1",
                        job_id="j1",
                        job_title="Java Backend",
                        match_score=91,
                        fits=True,
                        classification=MatchClassification.STRONG_MATCH,
                        matched_skills=["Java"],
                    )
                ],
            )
        ]
    )
    explainer = AsyncMock()
    explainer.run.return_value = ExplainerAgentOutput(
        explanations={
            "j1::a1": ApplicantExplanation(
                applicant_id="a1",
                job_id="j1",
                project_id="p1",
                double_check_passed=True,
                matched_requirements=["Java"],
                explanation="Strong Java fit.",
            )
        },
        tokens_in=2000,
        tokens_out=400,
    )

    call_order: list[str] = []
    stages: list[str] = []
    coord = ApplicantRankingCoordinator(
        matching_agent=matcher,
        ranking_agent=ranker,
        explainer_agent=explainer,
        model=_scripted_coordinator_model(call_order),
    )
    deps = AgentDeps(
        user=CurrentUser(user_id="u1", email="u1@test.com", role="USER"),
        trace_id="trace-uc3-123",
    )
    res = await coord.execute(
        ApplicantRankingTaskInput(
            target_jobs=[jd],
            applicants=[
                ApplicantInput(applicant_id="a1", cv_text="# SKILLS\nJava\n# EXPERIENCE\n3y Java")
            ],
            lang="en",
        ),
        user=deps.user,
        deps=deps,
        run_llm_assessment=False,
        on_stage=stages.append,
    )

    assert call_order == ["summon_matching_agent", "summon_parallel_review_agents", "final_result"]
    assert res.trace_id == "trace-uc3-123"
    assert res.outcome.value == "OK"
    assert len(res.boards) == 1
    assert res.boards[0].ranked_applicants[0].explanation == "Strong Java fit."
    assert res.tokens_in >= 7000
    assert res.cost_usd > 0.0
    assert "s0_extract_text" in stages
    assert "s5_rerank" in stages
    assert "s9_assessment" in stages


@pytest.mark.asyncio
async def test_uc3_coordinator_enforces_matching_before_parallel_review():
    saw_retry = {"flag": False}

    def out_of_order(messages, info: AgentInfo) -> ModelResponse:
        for m in messages:
            for p in getattr(m, "parts", []):
                content_str = str(getattr(p, "content", ""))
                if isinstance(p, RetryPromptPart) or "summon_matching_agent before" in content_str:
                    saw_retry["flag"] = True
                if isinstance(p, ToolReturnPart) and p.tool_name == "summon_matching_agent":
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                "final_result",
                                {
                                    "status": "NO_MATCH",
                                    "summary": "No matches.",
                                    "top_applicant_ids": [],
                                    "key_gaps": [],
                                },
                            )
                        ]
                    )
        if not saw_retry["flag"]:
            return ModelResponse(parts=[ToolCallPart("summon_parallel_review_agents", {})])
        return ModelResponse(parts=[ToolCallPart("summon_matching_agent", {})])

    matcher = AsyncMock()
    matcher.run.return_value = MatchingAgentOutput(target_jobs=[], classified_matches=[])
    coord = ApplicantRankingCoordinator(
        matching_agent=matcher,
        ranking_agent=AsyncMock(),
        explainer_agent=AsyncMock(),
        model=FunctionModel(out_of_order),
    )
    res = await coord.execute(
        ApplicantRankingTaskInput(
            applicants=[
                ApplicantInput(applicant_id="a1", cv_text="# SKILLS\nPython\n# EXPERIENCE\n2y")
            ],
            lang="en",
        ),
        run_llm_assessment=False,
    )
    assert saw_retry["flag"] is True
    assert res.outcome.value == "NO_MATCH"


@pytest.mark.asyncio
async def test_uc3_coordinator_batches_matching_agent_and_aggregates_centrally():
    jd = TargetJobSpec(project_id="p1", job_id="j1", title="Java Backend", required_skills=["Java"])

    async def _matcher_side_effect(**kwargs):
        sub_task = kwargs["task"]
        return MatchingAgentOutput(
            target_jobs=[jd],
            classified_matches=[
                ClassifiedApplicantMatch(
                    applicant_id=a.applicant_id,
                    label=a.label,
                    project_id="p1",
                    job_id="j1",
                    job_title="Java Backend",
                    classification=MatchClassification.STRONG_MATCH,
                    skill_coverage=1.0,
                    matched_skills=[{"name": "Java"}],
                    missing_skills=[],
                    profile=CandidateProfile(skills=["Java"]),
                    raw_job=jd.model_dump(),
                )
                for a in sub_task.applicants
            ],
            tokens_in=1000,
            tokens_out=200,
        )

    matcher = AsyncMock()
    matcher.run.side_effect = _matcher_side_effect

    ranker = AsyncMock()
    ranker.run.return_value = RankingAgentOutput(
        boards=[
            JobRankingBoard(
                project_id="p1",
                job_id="j1",
                job_title="Java Backend",
                fitting_count=7,
                ranked_applicants=[
                    VerifiedRankedApplicant(
                        rank=i,
                        applicant_id=f"a{i}",
                        label=f"App {i}",
                        project_id="p1",
                        job_id="j1",
                        job_title="Java Backend",
                        match_score=90 - i,
                        fits=True,
                        classification=MatchClassification.STRONG_MATCH,
                    )
                    for i in range(1, 8)
                ],
            )
        ]
    )
    explainer = AsyncMock()
    explainer.run.return_value = ExplainerAgentOutput(explanations={})

    call_order: list[str] = []
    coord = ApplicantRankingCoordinator(
        matching_agent=matcher,
        ranking_agent=ranker,
        explainer_agent=explainer,
        model=_scripted_coordinator_model(call_order),
    )
    seven_applicants = [
        ApplicantInput(applicant_id=f"a{i}", label=f"App {i}", cv_text=f"# SKILLS\nJava {i}")
        for i in range(1, 8)
    ]
    res = await coord.execute(
        ApplicantRankingTaskInput(target_jobs=[jd], applicants=seven_applicants, lang="en"),
        run_llm_assessment=False,
    )

    assert matcher.run.await_count == 2  # 7 applicants -> 2 batches (5 + 2) to MatchingAgent
    assert ranker.run.await_count == 1  # Centrally aggregated -> 1 global RankingAgent pass
    assert len(res.matching.classified_matches) == 7
    assert res.tokens_in >= 2000
