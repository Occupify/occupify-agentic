from unittest.mock import AsyncMock

import pytest
from pydantic_ai.messages import ModelResponse, RetryPromptPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app.agents.deps import AgentDeps
from app.core.security import CurrentUser
from app.features.job_match.multi_agent.coordinator import CoordinatorAgent
from app.features.job_match.multi_agent.schemas import (
    ClassifiedJobMatch,
    CoordinatorTaskInput,
    ExplainerAgentOutput,
    JobExplanation,
    MatchClassification,
    MatchingAgentOutput,
    RankingAgentOutput,
    VerifiedRankedItem,
)
from app.skill_schemas.candidate import CandidateProfile


def _scripted_orchestrator_model(call_order: list[str]) -> FunctionModel:
    """Simulates an Orchestrator LLM selecting tools in sequence and then returning CoordinatorSynthesis."""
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
                        {"focus_notes": "Prioritize Python/FastAPI matches"},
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
                        "summary": "Found 1 strong FastAPI match.",
                        "top_project_ids": ["p1"],
                        "key_missing_skills": ["Docker"],
                    },
                )
            ]
        )

    return FunctionModel(model_fn)


@pytest.mark.asyncio
async def test_coordinator_llm_orchestrates_match_then_parallel_rank_and_explain():
    matcher = AsyncMock()
    matcher.run.return_value = MatchingAgentOutput(
        profile=CandidateProfile(skills=["Python", "FastAPI"]),
        classified_matches=[
            ClassifiedJobMatch(
                project_id="p1",
                job_id="j1",
                title="FastAPI Engineer",
                classification=MatchClassification.STRONG_MATCH,
                skill_coverage=0.9,
                matched_skills=[{"name": "Python"}],
                missing_skills=["Docker"],
                raw_job={"requirements": ["Python", "Docker"]},
            )
        ],
    )
    ranker = AsyncMock()
    ranker.run.return_value = RankingAgentOutput(
        ranked_items=[
            VerifiedRankedItem(
                project_id="p1",
                job_id="j1",
                title="FastAPI Engineer",
                rank=1,
                match_score=92,
                fits=True,
                classification=MatchClassification.STRONG_MATCH,
                double_check_passed=True,
                matched_requirements=["Python"],
                missing_skills=["Docker"],
            )
        ]
    )
    explainer = AsyncMock()
    explainer.run.return_value = ExplainerAgentOutput(
        explanations_by_job={
            "j1": JobExplanation(
                job_id="j1",
                project_id="p1",
                double_check_passed=True,
                matched_requirements=["Python"],
                explanation="Strong Python/FastAPI fit; missing Docker.",
            )
        }
    )

    call_order: list[str] = []
    coord = CoordinatorAgent(
        matching_agent=matcher,
        ranking_agent=ranker,
        explainer_agent=explainer,
        model=_scripted_orchestrator_model(call_order),
    )
    deps = AgentDeps(
        user=CurrentUser(user_id="u1", email="u1@test.com", role="USER"),
        trace_id="trace-123",
    )
    res = await coord.execute(
        CoordinatorTaskInput(
            cv_text="Experience\nSkills: Python, FastAPI\nEducation: BSc CS",
            lang="en",
        ),
        user=deps.user,
        deps=deps,
        run_llm_assessment=False,
    )

    assert call_order == [
        "summon_matching_agent",
        "summon_parallel_review_agents",
        "final_result",
    ]
    assert res.trace_id == "trace-123"
    matcher.run.assert_awaited_once()
    ranker.run.assert_awaited_once()
    explainer.run.assert_awaited_once()
    assert res.synthesis is not None
    assert res.synthesis.top_project_ids == ["p1"]
    assert res.run_result is not None
    assert len(res.run_result.items) == 1
    assert res.run_result.items[0]["match_score"] == 92
    assert "Strong Python/FastAPI fit" in res.run_result.items[0]["explanation"]


@pytest.mark.asyncio
async def test_coordinator_enforces_matching_before_parallel_review():
    """If the LLM attempts summon_parallel_review_agents before matching, it receives ModelRetry."""
    saw_retry = {"flag": False}
    step = {"i": 0}

    def out_of_order_model(messages, info: AgentInfo) -> ModelResponse:
        for msg in messages:
            for part in getattr(msg, "parts", []):
                if isinstance(part, (RetryPromptPart, ToolReturnPart)) and (
                    "summon_matching_agent" in str(part.content)
                    or getattr(part, "outcome", None) == "retried"
                ):
                    saw_retry["flag"] = True

        i = step["i"]
        step["i"] += 1
        if i == 0:
            # Attempt parallel review prematurely
            return ModelResponse(parts=[ToolCallPart("summon_parallel_review_agents", {})])
        if i == 1:
            return ModelResponse(parts=[ToolCallPart("summon_matching_agent", {})])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "final_result",
                    {
                        "status": "NO_MATCH",
                        "summary": "No jobs found.",
                        "top_project_ids": [],
                        "key_missing_skills": [],
                    },
                )
            ]
        )

    matcher = AsyncMock()
    matcher.run.return_value = MatchingAgentOutput(
        profile=CandidateProfile(skills=["Python"]),
        classified_matches=[],
    )
    coord = CoordinatorAgent(
        matching_agent=matcher,
        ranking_agent=AsyncMock(),
        explainer_agent=AsyncMock(),
        model=FunctionModel(out_of_order_model),
    )

    res = await coord.execute(
        CoordinatorTaskInput(
            cv_text="Experience\nSkills: Python\nEducation: BSc CS",
            lang="en",
        ),
        run_llm_assessment=False,
    )
    assert saw_retry["flag"] is True
    assert res.synthesis is not None
    assert res.synthesis.status == "NO_MATCH"


@pytest.mark.asyncio
async def test_coordinator_rejects_non_cv_input():
    matcher = AsyncMock()
    ranker = AsyncMock()
    explainer = AsyncMock()
    coord = CoordinatorAgent(
        matching_agent=matcher,
        ranking_agent=ranker,
        explainer_agent=explainer,
        model=_scripted_orchestrator_model([]),
    )

    res = await coord.execute(
        CoordinatorTaskInput(cv_text="just a random grocery list", lang="en"),
        run_llm_assessment=False,
    )

    matcher.run.assert_not_called()
    ranker.run.assert_not_called()
    explainer.run.assert_not_called()
    assert res.run_result is not None
    assert res.run_result.outcome.value == "NOT_A_CV"


def test_coordinator_to_run_result_groups_projects_propagates_requirements_and_computes_cost():
    matching = MatchingAgentOutput(
        profile=CandidateProfile(skills=["Java", "Spring Boot"]),
        pool_job_ids=["j1", "j2", "j3"],
        tokens_in=10_000,
        tokens_out=2_000,
    )
    ranking = RankingAgentOutput(
        ranked_items=[
            VerifiedRankedItem(
                project_id="p1",
                project_title="Hospital Platform",
                job_id="j1",
                title="Senior Java Dev",
                rank=1,
                match_score=90,
                fits=True,
                classification=MatchClassification.STRONG_MATCH,
                double_check_passed=True,
                requirements=[
                    {"text": "3+ years Java", "status": "met", "evidence": "4 years Java 17"}
                ],
                missing_skills=[],
                explanation="Strong match",
            ),
            VerifiedRankedItem(
                project_id="p1",
                project_title="Hospital Platform",
                job_id="j2",
                title="Backend Support",
                rank=2,
                match_score=72,
                fits=True,
                classification=MatchClassification.PARTIAL_MATCH,
                double_check_passed=True,
                raw_job={"requirements": ["Docker"]},
                missing_skills=["Docker"],
                explanation="Partial match",
            ),
        ],
        tokens_in=5_000,
        tokens_out=1_000,
    )

    rr = CoordinatorAgent._to_run_result(
        matching=matching,
        ranking=ranking,
        extra_tokens_in=1_000,
        extra_tokens_out=500,
    )

    # Two jobs in same project p1 grouped into 1 project item with projectTitle & structured requirements
    assert len(rr.items) == 1
    assert rr.items[0]["projectId"] == "p1"
    assert rr.items[0]["projectTitle"] == "Hospital Platform"
    assert len(rr.items[0]["jobs"]) == 2
    assert rr.items[0]["jobs"][0]["requirements"][0]["status"] == "met"
    assert isinstance(rr.items[0]["jobs"][1]["requirements"][0], dict)
    assert rr.items[0]["jobs"][1]["requirements"][0]["text"] == "Docker"
    assert rr.tokens_in == 16_000
    assert rr.tokens_out == 3_500
    assert rr.cost_usd > 0.0


@pytest.mark.asyncio
async def test_coordinator_emits_on_stage_progress_events():
    stages: list[str] = []
    matcher = AsyncMock()
    matcher.run.return_value = MatchingAgentOutput(
        profile=CandidateProfile(skills=["Python"]),
        classified_matches=[
            ClassifiedJobMatch(
                project_id="p1",
                job_id="j1",
                title="Python Dev",
                classification=MatchClassification.STRONG_MATCH,
                skill_coverage=0.9,
                matched_skills=[{"name": "Python"}],
                missing_skills=[],
                raw_job={"requirements": ["Python"]},
            )
        ],
    )
    ranker = AsyncMock()
    ranker.run.return_value = RankingAgentOutput(
        ranked_items=[
            VerifiedRankedItem(
                project_id="p1",
                job_id="j1",
                title="Python Dev",
                rank=1,
                match_score=90,
                fits=True,
                classification=MatchClassification.STRONG_MATCH,
                double_check_passed=True,
            )
        ]
    )
    explainer = AsyncMock()
    explainer.run.return_value = ExplainerAgentOutput()

    coord = CoordinatorAgent(
        matching_agent=matcher,
        ranking_agent=ranker,
        explainer_agent=explainer,
        model=_scripted_orchestrator_model([]),
    )
    await coord.execute(
        CoordinatorTaskInput(cv_text="Experience\nSkills: Python\nEducation: BSc CS", lang="en"),
        run_llm_assessment=False,
        on_stage=stages.append,
    )

    assert "s0_extract_text" in stages
    assert "s5_rerank" in stages
    assert "s9_assessment" in stages
    assert matcher.run.call_args.kwargs.get("on_stage") == stages.append
