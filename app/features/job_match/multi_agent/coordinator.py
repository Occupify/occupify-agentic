import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.usage import UsageLimits

from app.agents.budget import RunBudget
from app.agents.deps import AgentDeps
from app.agents.role_policy import AgentRole, authorize_tool
from app.core.config import get_settings
from app.core.logging import bind_context, log_step
from app.core.pricing import calculate_token_cost
from app.core.security import CurrentUser
from app.features.job_match.multi_agent.explainer_agent import ExplainerAgent
from app.features.job_match.multi_agent.matching_agent import MatchingAgent
from app.features.job_match.multi_agent.ranking_agent import RankingAgent
from app.features.job_match.multi_agent.schemas import (
    CoordinatorResult,
    CoordinatorSynthesis,
    CoordinatorTaskInput,
    ExplainerAgentOutput,
    MatchingAgentOutput,
    OrchestratorBrief,
    RankingAgentOutput,
)
from app.features.job_match.pipeline import _is_cv_precheck, clean_cv
from app.features.job_match.ports import MatchCriteria, PipelineOptions, RunResult
from app.features.job_match.schemas import RunOutcome, RunStatus
from app.llm.glm import get_model, get_model_settings

logger = logging.getLogger(__name__)

COORDINATOR_SYSTEM_PROMPT = """You are the Level-1 Job Recommendation Orchestrator for Occupify.
You do NOT retrieve jobs, compare skills, or compute match scores yourself.
You have full control over selecting and summoning specialized subagents via your tools.

MANDATORY EXECUTION PROTOCOL:
1. FIRST, call `summon_matching_agent` to extract the candidate profile, retrieve candidate jobs, and classify CV-to-job matches.
   - If 0 candidate jobs are found, STOP immediately and return a `CoordinatorSynthesis` with status="NO_MATCH".
2. SECOND, call `summon_parallel_review_agents` (recommended — runs RankingAgent and ExplainerAgent in parallel with a shared OrchestratorBrief to prevent conflicting assumptions) OR summon `summon_ranking_agent` and `summon_explainer_agent` individually.
3. FINALLY, return a concise `CoordinatorSynthesis` summarizing the verified top recommendations and key missing skills strictly grounded in the aggregated subagent results.

STRICT RULES:
- Never invent or alter match scores, ranks, or project/job IDs.
- Never summon ranking or explanation agents before `summon_matching_agent` has succeeded.
- Preserve all warnings and stop reasons reported by subagents.
"""


@dataclass
class CoordinatorDeps:
    cleaned_cv: str
    criteria: MatchCriteria
    lang: str
    project_id: str | None
    user: CurrentUser | None
    run_id: str
    trace_id: str
    budget: RunBudget
    options: PipelineOptions
    run_llm_assessment: bool
    matching_agent: MatchingAgent
    ranking_agent: RankingAgent
    explainer_agent: ExplainerAgent
    on_stage: Any = None
    matching_output: MatchingAgentOutput | None = None
    ranking_output: RankingAgentOutput | None = None
    explainer_output: ExplainerAgentOutput | None = None


def aggregate_parallel_results(
    ranking: RankingAgentOutput,
    explainer: ExplainerAgentOutput | None,
) -> RankingAgentOutput:
    """
    Reconciles parallel RankingAgent and ExplainerAgent outputs:
    - Strictly preserves RankingAgent's authoritative scores, fit flags, and rank order.
    - Attaches ExplainerAgent's verified explanations, matched requirements, and double-check status.
    """
    if explainer is None:
        return ranking

    merged_items = []
    for item in ranking.ranked_items:
        exp = explainer.explanations_by_job.get(item.job_id)
        if exp is not None:
            merged_items.append(
                item.model_copy(
                    update={
                        "double_check_passed": item.double_check_passed and exp.double_check_passed,
                        "matched_requirements": exp.matched_requirements
                        or item.matched_requirements,
                        "requirements": exp.requirements or item.requirements,
                        "explanation": exp.explanation or item.explanation,
                    }
                )
            )
        else:
            merged_items.append(item)

    merged_warnings = list(ranking.warnings) + list(explainer.warnings)
    return RankingAgentOutput(
        ranked_items=merged_items,
        warnings=merged_warnings,
        tokens_in=ranking.tokens_in + explainer.tokens_in,
        tokens_out=ranking.tokens_out + explainer.tokens_out,
    )


def build_coordinator_agent(model: Any = None) -> Agent[CoordinatorDeps, CoordinatorSynthesis]:
    """Builds the Level-1 LLM-backed Orchestrator Pydantic AI Agent with selectable subagent tools."""
    agent: Agent[CoordinatorDeps, CoordinatorSynthesis] = Agent(
        model=model or get_model(),
        system_prompt=COORDINATOR_SYSTEM_PROMPT,
        output_type=CoordinatorSynthesis,
        deps_type=CoordinatorDeps,
        model_settings=get_model_settings(),
        retries=2,
    )

    @agent.tool
    async def summon_matching_agent(ctx: RunContext[CoordinatorDeps]) -> dict[str, Any]:
        """Step 1: Summon Level-2 MatchingAgent to extract CV profile, retrieve jobs, and classify matches."""
        authorize_tool(AgentRole.COORDINATOR, "summon_matching_agent")
        log_step(
            "multi_agent.coordinator.allocate",
            run_id=ctx.deps.run_id,
            trace_id=ctx.deps.trace_id,
            target_agent="matcher",
        )
        out = await ctx.deps.matching_agent.run(
            cv_text=ctx.deps.cleaned_cv,
            criteria=ctx.deps.criteria,
            project_id=ctx.deps.project_id,
            user=ctx.deps.user,
            budget=ctx.deps.budget,
            options=ctx.deps.options,
            parent_run_id=ctx.deps.run_id,
            on_stage=ctx.deps.on_stage,
        )
        ctx.deps.matching_output = out
        return {
            "candidate_skills_count": len(out.profile.skills),
            "classified_jobs_count": len(out.classified_matches),
            "stop_reason": out.stop_reason.value,
            "warnings": [w.get("code", "") for w in out.warnings],
        }

    @agent.tool
    async def summon_ranking_agent(
        ctx: RunContext[CoordinatorDeps],
        focus_notes: str = "",
    ) -> dict[str, Any]:
        """Summon Level-3a RankingAgent alone (requires summon_matching_agent first)."""
        authorize_tool(AgentRole.COORDINATOR, "summon_ranking_agent")
        if ctx.deps.matching_output is None:
            raise ModelRetry("You must call summon_matching_agent before summon_ranking_agent.")

        eff_brief = OrchestratorBrief(lang=ctx.deps.lang, focus_notes=focus_notes)
        log_step(
            "multi_agent.coordinator.allocate",
            run_id=ctx.deps.run_id,
            trace_id=ctx.deps.trace_id,
            target_agent="ranker",
        )
        if ctx.deps.on_stage:
            ctx.deps.on_stage("s5_rerank")
        out = await ctx.deps.ranking_agent.run(
            matching_output=ctx.deps.matching_output,
            criteria=ctx.deps.criteria,
            brief=eff_brief,
            parent_run_id=ctx.deps.run_id,
            options=ctx.deps.options,
        )
        ctx.deps.ranking_output = aggregate_parallel_results(out, ctx.deps.explainer_output)
        return {
            "ranked_count": len(ctx.deps.ranking_output.ranked_items),
            "top_project_ids": [it.project_id for it in ctx.deps.ranking_output.ranked_items[:5]],
        }

    @agent.tool
    async def summon_explainer_agent(
        ctx: RunContext[CoordinatorDeps],
        focus_notes: str = "",
    ) -> dict[str, Any]:
        """Summon Level-3b ExplainerAgent alone (requires summon_matching_agent first)."""
        authorize_tool(AgentRole.COORDINATOR, "summon_explainer_agent")
        if ctx.deps.matching_output is None:
            raise ModelRetry("You must call summon_matching_agent before summon_explainer_agent.")

        eff_brief = OrchestratorBrief(lang=ctx.deps.lang, focus_notes=focus_notes)
        log_step(
            "multi_agent.coordinator.allocate",
            run_id=ctx.deps.run_id,
            trace_id=ctx.deps.trace_id,
            target_agent="explainer",
        )
        if ctx.deps.on_stage:
            ctx.deps.on_stage("s9_assessment")
        out = await ctx.deps.explainer_agent.run(
            matching_output=ctx.deps.matching_output,
            brief=eff_brief,
            parent_run_id=ctx.deps.run_id,
            run_llm_assessment=ctx.deps.run_llm_assessment,
            criteria=ctx.deps.criteria,
        )
        ctx.deps.explainer_output = out
        if ctx.deps.ranking_output is not None:
            ctx.deps.ranking_output = aggregate_parallel_results(ctx.deps.ranking_output, out)
        return {
            "explained_count": len(out.explanations_by_job),
            "rejected_hallucinations": out.rejected_hallucinations,
        }

    @agent.tool
    async def summon_parallel_review_agents(
        ctx: RunContext[CoordinatorDeps],
        focus_notes: str = "",
    ) -> dict[str, Any]:
        """
        Step 2 (Recommended): Summon RankingAgent and ExplainerAgent IN PARALLEL
        using a shared OrchestratorBrief, then aggregate and reconcile their outputs.
        """
        authorize_tool(AgentRole.COORDINATOR, "summon_parallel_review_agents")
        if ctx.deps.matching_output is None:
            raise ModelRetry(
                "You must call summon_matching_agent before summon_parallel_review_agents."
            )

        eff_brief = OrchestratorBrief(lang=ctx.deps.lang, focus_notes=focus_notes)
        log_step(
            "multi_agent.coordinator.parallel_fanout",
            run_id=ctx.deps.run_id,
            trace_id=ctx.deps.trace_id,
            targets=["ranker", "explainer"],
            lang=eff_brief.lang,
        )

        if ctx.deps.on_stage:
            ctx.deps.on_stage("s5_rerank")
        ranking_out, explainer_out = await asyncio.gather(
            ctx.deps.ranking_agent.run(
                matching_output=ctx.deps.matching_output,
                criteria=ctx.deps.criteria,
                brief=eff_brief,
                parent_run_id=ctx.deps.run_id,
                options=ctx.deps.options,
            ),
            ctx.deps.explainer_agent.run(
                matching_output=ctx.deps.matching_output,
                brief=eff_brief,
                parent_run_id=ctx.deps.run_id,
                run_llm_assessment=ctx.deps.run_llm_assessment,
                criteria=ctx.deps.criteria,
            ),
        )
        if ctx.deps.on_stage:
            ctx.deps.on_stage("s9_assessment")

        authorize_tool(AgentRole.COORDINATOR, "aggregate_recommendations")
        aggregated = aggregate_parallel_results(ranking_out, explainer_out)
        ctx.deps.ranking_output = aggregated
        ctx.deps.explainer_output = explainer_out

        log_step(
            "multi_agent.coordinator.aggregated",
            run_id=ctx.deps.run_id,
            trace_id=ctx.deps.trace_id,
            ranked_n=len(aggregated.ranked_items),
            rejected_hallucinations=explainer_out.rejected_hallucinations,
        )
        return {
            "ranked_count": len(aggregated.ranked_items),
            "rejected_hallucinations": explainer_out.rejected_hallucinations,
            "top_items": [
                {
                    "rank": it.rank,
                    "project_id": it.project_id,
                    "job_id": it.job_id,
                    "match_score": it.match_score,
                    "classification": it.classification.value,
                    "missing_skills": it.missing_skills[:3],
                }
                for it in aggregated.ranked_items[:5]
            ],
        }

    return agent


class CoordinatorAgent:
    """
    Level 1 Orchestrator wrapper around the LLM-backed Pydantic AI coordinator agent.
    Delegates to Level 2 (MatchingAgent) first, then parallel Level 3a (RankingAgent)
    and Level 3b (ExplainerAgent), and aggregates results into a compatible RunResult.
    """

    role = AgentRole.COORDINATOR

    def __init__(
        self,
        store: Any = None,
        db_session: Any = None,
        core_rpc: Any = None,
        matching_agent: MatchingAgent | None = None,
        ranking_agent: RankingAgent | None = None,
        explainer_agent: ExplainerAgent | None = None,
        model: Any = None,
    ) -> None:
        self.store = store
        self.db_session = db_session
        self.core_rpc = core_rpc
        self.matching_agent = matching_agent or MatchingAgent(
            store=store, db_session=db_session, core_rpc=core_rpc
        )
        self.ranking_agent = ranking_agent or RankingAgent()
        self.explainer_agent = explainer_agent or ExplainerAgent()
        self._model = model

    async def execute(
        self,
        task: CoordinatorTaskInput,
        user: CurrentUser | None = None,
        deps: AgentDeps | None = None,
        options: PipelineOptions | None = None,
        run_llm_assessment: bool = True,
        on_stage: Any = None,
    ) -> CoordinatorResult:
        run_id = str(uuid.uuid4())
        trace_id = (getattr(deps, "trace_id", None) if deps else None) or run_id
        user_id = user.user_id if user else "anonymous"
        if on_stage:
            on_stage("s0_extract_text")

        session_id = getattr(deps, "session_id", None) if deps else None
        bind_context(
            run_id=run_id,
            trace_id=trace_id,
            session_id=session_id,
            use_case="job_match",
            user_id=user_id,
            agent_role=self.role.value,
            redact_errors=True,
        )
        log_step(
            "multi_agent.coordinator.start",
            run_id=run_id,
            trace_id=trace_id,
            lang=task.lang,
        )

        # 1. Validate and PII-clean CV before invoking the Orchestrator LLM
        raw_cv = task.cv_text or ""
        if not raw_cv or not _is_cv_precheck(raw_cv):
            log_step(
                "multi_agent.coordinator.end",
                run_id=run_id,
                trace_id=trace_id,
                outcome=RunOutcome.NOT_A_CV.value,
            )
            return CoordinatorResult(
                run_id=run_id,
                trace_id=trace_id,
                run_result=RunResult(
                    status=RunStatus.SUCCEEDED,
                    outcome=RunOutcome.NOT_A_CV,
                    message="Failed to recognize document as a valid CV: no standard CV sections found.",
                ),
            )

        cleaned_cv = clean_cv(raw_cv, source="cv", is_file=True, user=user)
        budget = RunBudget()
        coord_deps = CoordinatorDeps(
            cleaned_cv=cleaned_cv,
            criteria=task.criteria,
            lang=task.lang,
            project_id=task.project_id,
            user=user,
            run_id=run_id,
            trace_id=trace_id,
            budget=budget,
            options=options or PipelineOptions(),
            run_llm_assessment=run_llm_assessment,
            matching_agent=self.matching_agent,
            ranking_agent=self.ranking_agent,
            explainer_agent=self.explainer_agent,
            on_stage=on_stage,
        )

        # 2. Execute the LLM-backed Orchestrator Agent
        orchestrator = build_coordinator_agent(model=self._model)
        user_prompt = (
            f"Orchestrate freelance job recommendations for this candidate.\n"
            f"Language: {task.lang}\n"
            f"Target project_id: {task.project_id or 'catalog_search'}\n"
            f"Follow the mandatory protocol: first summon_matching_agent, "
            f"then summon_parallel_review_agents, then synthesize."
        )
        orch_run = await orchestrator.run(
            user_prompt,
            deps=coord_deps,
            usage_limits=UsageLimits(request_limit=8),
        )
        synthesis = orch_run.output
        raw_usage = getattr(orch_run, "usage", None)
        orch_usage = raw_usage() if callable(raw_usage) else raw_usage
        orch_in = getattr(orch_usage, "input_tokens", 0) or 0
        orch_out = getattr(orch_usage, "output_tokens", 0) or 0

        # 3. Build compatible RunResult
        matching_out = coord_deps.matching_output
        ranking_out = coord_deps.ranking_output or RankingAgentOutput()
        explainer_out = coord_deps.explainer_output
        run_result = self._to_run_result(
            matching=matching_out,
            ranking=ranking_out,
            extra_tokens_in=orch_in,
            extra_tokens_out=orch_out,
        )

        log_step(
            "multi_agent.coordinator.end",
            run_id=run_id,
            trace_id=trace_id,
            ranked_n=len(ranking_out.ranked_items),
            tokens_in=run_result.tokens_in,
            tokens_out=run_result.tokens_out,
            cost_usd=run_result.cost_usd,
        )
        return CoordinatorResult(
            run_id=run_id,
            trace_id=trace_id,
            matching=matching_out,
            ranking=ranking_out,
            explainer=explainer_out,
            synthesis=synthesis,
            run_result=run_result,
        )

    @staticmethod
    def _to_run_result(
        matching: MatchingAgentOutput | None,
        ranking: RankingAgentOutput,
        extra_tokens_in: int = 0,
        extra_tokens_out: int = 0,
    ) -> RunResult:
        # Group ranked jobs by project_id preserving highest-scoring project order (pipeline.py parity)
        grouped_projects: dict[str, dict[str, Any]] = {}
        project_order: list[str] = []

        for it in ranking.ranked_items:
            raw_job = dict(it.raw_job)
            structured_reqs = (
                list(it.requirements)
                if it.requirements
                else [
                    {"text": str(r), "status": "unclear", "evidence": ""}
                    for r in (raw_job.get("requirements") or [])
                    if str(r).strip()
                ]
            )
            job_entry = {
                **raw_job,
                "job_id": it.job_id,
                "jobId": it.job_id,
                "title": it.title,
                "match_score": it.match_score,
                "matchScore": it.match_score,
                "fits": it.fits,
                "summary": it.explanation,
                "matched_skills": list(it.matched_skills),
                "matchedSkills": list(it.matched_skills),
                "missing_skills": it.missing_skills,
                "missingSkills": it.missing_skills,
                "requirements": structured_reqs,
            }
            if it.project_id not in grouped_projects:
                project_order.append(it.project_id)
                grouped_projects[it.project_id] = {
                    "rank": len(project_order),
                    "project_id": it.project_id,
                    "projectId": it.project_id,
                    "project_title": it.project_title,
                    "projectTitle": it.project_title,
                    "job_id": it.job_id,
                    "title": it.title,
                    "match_score": it.match_score,
                    "matchScore": it.match_score,
                    "fits": it.fits,
                    "classification": it.classification.value,
                    "explanation": it.explanation,
                    "matched_skills": it.matched_requirements,
                    "missing_skills": it.missing_skills,
                    "jobs": [job_entry],
                }
            else:
                grouped_projects[it.project_id]["jobs"].append(job_entry)
                if it.match_score > grouped_projects[it.project_id]["match_score"]:
                    grouped_projects[it.project_id]["match_score"] = it.match_score
                    grouped_projects[it.project_id]["matchScore"] = it.match_score

        items_dicts = [grouped_projects[pid] for pid in project_order]
        outcome = RunOutcome.OK if items_dicts else RunOutcome.NO_MATCH
        top_missing = list(
            dict.fromkeys(s for it in ranking.ranked_items for s in it.missing_skills)
        )[:5]
        total_tokens_in = (
            (matching.tokens_in if matching else 0) + ranking.tokens_in + extra_tokens_in
        )
        total_tokens_out = (
            (matching.tokens_out if matching else 0) + ranking.tokens_out + extra_tokens_out
        )
        cost_info = calculate_token_cost(
            model=get_settings().GLM_MODEL,
            tokens_in=total_tokens_in,
            tokens_out=total_tokens_out,
        )
        return RunResult(
            status=RunStatus.SUCCEEDED,
            outcome=outcome,
            stop_reason=matching.stop_reason.value if matching else None,
            warnings=ranking.warnings,
            items=items_dicts,
            top_missing_skills=top_missing,
            missing_skills=top_missing,
            profile=(
                matching.profile.model_dump()
                if matching and hasattr(matching.profile, "model_dump")
                else None
            ),
            tokens_in=total_tokens_in,
            tokens_out=total_tokens_out,
            cost_usd=cost_info["cost_usd"],
        )
