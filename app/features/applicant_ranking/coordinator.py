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
from app.features.applicant_ranking.explainer_agent import ApplicantExplainerAgent
from app.features.applicant_ranking.matching_agent import ApplicantMatchingAgent
from app.features.applicant_ranking.ranking_agent import ApplicantRankingAgent
from app.features.applicant_ranking.schemas import (
    ApplicantRankingResult,
    ApplicantRankingTaskInput,
    CoordinatorSynthesis,
    ExplainerAgentOutput,
    JobRankingBoard,
    MatchingAgentOutput,
    OrchestratorBrief,
    RankingAgentOutput,
)
from app.features.job_match.ports import PipelineOptions
from app.features.job_match.schemas import RunOutcome, RunStatus
from app.llm.glm import get_model, get_model_settings

logger = logging.getLogger(__name__)

COORDINATOR_SYSTEM_PROMPT = """You are the Level-1 Intelligent Applicant Ranking Orchestrator for Occupify (UC3).
You do NOT compare skills or compute applicant scores yourself.
You orchestrate specialized subagents via your authorized tools to screen and rank applicants against one or more posted jobs.

MANDATORY EXECUTION PROTOCOL:
1. FIRST, call `summon_matching_agent` to resolve the target project/job(s), validate & clean applicant CVs, extract candidate profiles, and classify CV-to-JD matches.
   - If 0 target jobs or 0 valid applicants are found, STOP immediately and return a `CoordinatorSynthesis` with status="NO_MATCH".
2. SECOND, call `summon_parallel_review_agents` (recommended — runs ApplicantRankingAgent and ApplicantExplainerAgent IN PARALLEL with a shared OrchestratorBrief) OR summon `summon_ranking_agent` and `summon_explainer_agent` individually.
3. FINALLY, return a concise `CoordinatorSynthesis` summarizing the verified top applicants and key skill gaps strictly grounded in the aggregated subagent results.

STRICT RULES:
- Never invent or alter match scores, ranks, applicant IDs, or project/job IDs.
- Never summon ranking or explanation agents before `summon_matching_agent` has succeeded.
- Preserve all warnings and invalid-CV notices reported by subagents.
"""


@dataclass
class CoordinatorDeps:
    task: ApplicantRankingTaskInput
    user: CurrentUser | None
    run_id: str
    trace_id: str
    budget: RunBudget
    options: PipelineOptions
    run_llm_assessment: bool
    matching_agent: ApplicantMatchingAgent
    ranking_agent: ApplicantRankingAgent
    explainer_agent: ApplicantExplainerAgent
    on_stage: Any = None
    matching_output: MatchingAgentOutput | None = None
    ranking_output: RankingAgentOutput | None = None
    explainer_output: ExplainerAgentOutput | None = None


def aggregate_parallel_results(
    ranking: RankingAgentOutput,
    explainer: ExplainerAgentOutput | None,
) -> RankingAgentOutput:
    """Reconciles parallel RankingAgent (authoritative order/scores) and ExplainerAgent outputs."""
    if explainer is None:
        return ranking

    merged_boards: list[JobRankingBoard] = []
    for board in ranking.boards:
        merged_apps = []
        for app in board.ranked_applicants:
            exp = explainer.explanations.get(f"{app.job_id}::{app.applicant_id}")
            if exp is not None:
                merged_apps.append(
                    app.model_copy(
                        update={
                            "double_check_passed": app.double_check_passed
                            and exp.double_check_passed,
                            "matched_requirements": exp.matched_requirements
                            or app.matched_requirements,
                            "requirements": exp.requirements or app.requirements,
                            "explanation": exp.explanation or app.explanation,
                        }
                    )
                )
            else:
                merged_apps.append(app)
        merged_boards.append(board.model_copy(update={"ranked_applicants": merged_apps}))

    merged_warnings = list(ranking.warnings) + list(explainer.warnings)
    return RankingAgentOutput(
        boards=merged_boards,
        warnings=merged_warnings,
        tokens_in=ranking.tokens_in + explainer.tokens_in,
        tokens_out=ranking.tokens_out + explainer.tokens_out,
    )


def build_coordinator_agent(model: Any = None) -> Agent[CoordinatorDeps, CoordinatorSynthesis]:
    """Builds the Level-1 LLM-backed UC3 Coordinator Pydantic AI Agent."""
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
        """Step 1: Summon Level-2 ApplicantMatchingAgent (batched for large applicant pools) and centrally aggregate matches."""
        from app.features.applicant_ranking.bid_loader import DEFAULT_BATCH_SIZE, chunk_applicants

        authorize_tool(AgentRole.COORDINATOR, "summon_matching_agent")
        applicants = ctx.deps.task.applicants
        batches = (
            chunk_applicants(applicants, batch_size=DEFAULT_BATCH_SIZE)
            if len(applicants) > DEFAULT_BATCH_SIZE
            else [applicants]
        )
        log_step(
            "multi_agent.coordinator.allocate",
            run_id=ctx.deps.run_id,
            trace_id=ctx.deps.trace_id,
            target_agent="matcher",
            batches_n=len(batches),
            applicants_n=len(applicants),
        )
        if len(batches) == 1:
            out = await ctx.deps.matching_agent.run(
                task=ctx.deps.task,
                user=ctx.deps.user,
                budget=ctx.deps.budget,
                options=ctx.deps.options,
                parent_run_id=ctx.deps.run_id,
                on_stage=ctx.deps.on_stage,
            )
        else:
            # Dispatch small applicant batches to MatchingAgent and centrally aggregate in Coordinator
            sem = asyncio.Semaphore(2)

            async def _run_batch(batch_apps: list[Any]) -> MatchingAgentOutput:
                async with sem:
                    sub_task = ctx.deps.task.model_copy(update={"applicants": batch_apps})
                    return await ctx.deps.matching_agent.run(
                        task=sub_task,
                        user=ctx.deps.user,
                        budget=ctx.deps.budget,
                        options=ctx.deps.options,
                        parent_run_id=ctx.deps.run_id,
                        on_stage=ctx.deps.on_stage,
                    )

            batch_outs = await asyncio.gather(*[_run_batch(b) for b in batches])
            seen_jobs: dict[str, Any] = {}
            all_matches: list[Any] = []
            all_invalid: list[dict[str, str]] = []
            all_warnings: list[dict[str, str]] = []
            total_in = 0
            total_out = 0
            last_stop = batch_outs[-1].stop_reason
            for bo in batch_outs:
                for tj in bo.target_jobs:
                    seen_jobs.setdefault(tj.job_id, tj)
                all_matches.extend(bo.classified_matches)
                all_invalid.extend(bo.invalid_applicants)
                all_warnings.extend(bo.warnings)
                total_in += bo.tokens_in
                total_out += bo.tokens_out
                if bo.stop_reason != last_stop and bo.stop_reason.value != "model_done":
                    last_stop = bo.stop_reason
            out = MatchingAgentOutput(
                target_jobs=list(seen_jobs.values()),
                classified_matches=all_matches,
                invalid_applicants=all_invalid,
                warnings=all_warnings,
                stop_reason=last_stop,
                tokens_in=total_in,
                tokens_out=total_out,
            )
        ctx.deps.matching_output = out
        return {
            "target_jobs_count": len(out.target_jobs),
            "classified_matches_count": len(out.classified_matches),
            "invalid_applicants_count": len(out.invalid_applicants),
            "batches_processed": len(batches),
            "stop_reason": out.stop_reason.value,
            "warnings": [w.get("code", "") for w in out.warnings],
        }

    @agent.tool
    async def summon_ranking_agent(
        ctx: RunContext[CoordinatorDeps],
        focus_notes: str = "",
    ) -> dict[str, Any]:
        """Summon Level-3a ApplicantRankingAgent alone (requires summon_matching_agent first)."""
        authorize_tool(AgentRole.COORDINATOR, "summon_ranking_agent")
        if ctx.deps.matching_output is None:
            raise ModelRetry("You must call summon_matching_agent before summon_ranking_agent.")

        eff_brief = OrchestratorBrief(lang=ctx.deps.task.lang, focus_notes=focus_notes)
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
            brief=eff_brief,
            parent_run_id=ctx.deps.run_id,
            options=ctx.deps.options,
        )
        ctx.deps.ranking_output = aggregate_parallel_results(out, ctx.deps.explainer_output)
        return {
            "boards_count": len(ctx.deps.ranking_output.boards),
            "top_applicants": [
                {
                    "job_id": b.job_id,
                    "top_applicant_id": b.ranked_applicants[0].applicant_id,
                    "match_score": b.ranked_applicants[0].match_score,
                }
                for b in ctx.deps.ranking_output.boards
                if b.ranked_applicants
            ][:5],
        }

    @agent.tool
    async def summon_explainer_agent(
        ctx: RunContext[CoordinatorDeps],
        focus_notes: str = "",
    ) -> dict[str, Any]:
        """Summon Level-3b ApplicantExplainerAgent alone (requires summon_matching_agent first)."""
        authorize_tool(AgentRole.COORDINATOR, "summon_explainer_agent")
        if ctx.deps.matching_output is None:
            raise ModelRetry("You must call summon_matching_agent before summon_explainer_agent.")

        eff_brief = OrchestratorBrief(lang=ctx.deps.task.lang, focus_notes=focus_notes)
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
        )
        ctx.deps.explainer_output = out
        if ctx.deps.ranking_output is not None:
            ctx.deps.ranking_output = aggregate_parallel_results(ctx.deps.ranking_output, out)
        return {
            "explained_count": len(out.explanations),
            "rejected_hallucinations": out.rejected_hallucinations,
        }

    @agent.tool
    async def summon_parallel_review_agents(
        ctx: RunContext[CoordinatorDeps],
        focus_notes: str = "",
    ) -> dict[str, Any]:
        """Step 2 (Recommended): Run ApplicantRankingAgent and ApplicantExplainerAgent IN PARALLEL."""
        authorize_tool(AgentRole.COORDINATOR, "summon_parallel_review_agents")
        if ctx.deps.matching_output is None:
            raise ModelRetry(
                "You must call summon_matching_agent before summon_parallel_review_agents."
            )

        eff_brief = OrchestratorBrief(lang=ctx.deps.task.lang, focus_notes=focus_notes)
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
                brief=eff_brief,
                parent_run_id=ctx.deps.run_id,
                options=ctx.deps.options,
            ),
            ctx.deps.explainer_agent.run(
                matching_output=ctx.deps.matching_output,
                brief=eff_brief,
                parent_run_id=ctx.deps.run_id,
                run_llm_assessment=ctx.deps.run_llm_assessment,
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
            boards_n=len(aggregated.boards),
            ranked_applicants_n=sum(len(b.ranked_applicants) for b in aggregated.boards),
            rejected_hallucinations=explainer_out.rejected_hallucinations,
        )
        return {
            "boards_count": len(aggregated.boards),
            "rejected_hallucinations": explainer_out.rejected_hallucinations,
            "top_boards": [
                {
                    "project_id": b.project_id,
                    "job_id": b.job_id,
                    "fitting_count": b.fitting_count,
                    "top_applicants": [
                        {
                            "rank": a.rank,
                            "applicant_id": a.applicant_id,
                            "match_score": a.match_score,
                            "fits": a.fits,
                            "classification": a.classification.value,
                            "missing_skills": a.missing_skills[:3],
                        }
                        for a in b.ranked_applicants[:5]
                    ],
                }
                for b in aggregated.boards[:5]
            ],
        }

    return agent


class ApplicantRankingCoordinator:
    """Level 1 Orchestrator for UC3: Intelligent Applicant Ranking Agent."""

    role = AgentRole.COORDINATOR

    def __init__(
        self,
        db_session: Any = None,
        core_rpc: Any = None,
        matching_agent: ApplicantMatchingAgent | None = None,
        ranking_agent: ApplicantRankingAgent | None = None,
        explainer_agent: ApplicantExplainerAgent | None = None,
        model: Any = None,
    ) -> None:
        self.db_session = db_session
        self.core_rpc = core_rpc
        self.matching_agent = matching_agent or ApplicantMatchingAgent(
            db_session=db_session, core_rpc=core_rpc
        )
        self.ranking_agent = ranking_agent or ApplicantRankingAgent()
        self.explainer_agent = explainer_agent or ApplicantExplainerAgent()
        self._model = model

    async def execute(
        self,
        task: ApplicantRankingTaskInput,
        user: CurrentUser | None = None,
        deps: AgentDeps | None = None,
        options: PipelineOptions | None = None,
        run_llm_assessment: bool = True,
        on_stage: Any = None,
    ) -> ApplicantRankingResult:
        run_id = str(uuid.uuid4())
        trace_id = (getattr(deps, "trace_id", None) if deps else None) or run_id
        user_id = user.user_id if user else "anonymous"
        session_id = getattr(deps, "session_id", None) if deps else None

        if on_stage:
            on_stage("s0_extract_text")

        bind_context(
            run_id=run_id,
            trace_id=trace_id,
            session_id=session_id,
            use_case="applicant_ranking",
            user_id=user_id,
            agent_role=self.role.value,
            redact_errors=True,
        )
        log_step(
            "multi_agent.coordinator.start",
            run_id=run_id,
            trace_id=trace_id,
            lang=task.lang,
            scope=task.scope,
            applicants_n=len(task.applicants),
        )

        if not task.applicants:
            log_step(
                "multi_agent.coordinator.end",
                run_id=run_id,
                trace_id=trace_id,
                outcome=RunOutcome.NO_MATCH.value,
            )
            return ApplicantRankingResult(
                run_id=run_id,
                trace_id=trace_id,
                status=RunStatus.SUCCEEDED,
                outcome=RunOutcome.NO_MATCH,
                warnings=[{"code": "NO_APPLICANTS", "message": "No applicant CVs provided."}],
            )

        budget = RunBudget()
        coord_deps = CoordinatorDeps(
            task=task,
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

        orchestrator = build_coordinator_agent(model=self._model)
        user_prompt = (
            f"Orchestrate applicant screening and ranking (UC3).\n"
            f"Scope: {task.scope}\n"
            f"Target project_id: {task.project_id or 'resolve_by_query'}\n"
            f"Target query: {task.project_query or 'none'}\n"
            f"Applicants count: {len(task.applicants)}\n"
            f"Language: {task.lang}\n"
            f"Follow the mandatory protocol: first summon_matching_agent, "
            f"then summon_parallel_review_agents (if matches exist), then synthesize."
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

        matching_out = coord_deps.matching_output
        ranking_out = coord_deps.ranking_output or RankingAgentOutput()
        explainer_out = coord_deps.explainer_output

        invalid_applicants = matching_out.invalid_applicants if matching_out else []
        boards = ranking_out.boards
        has_any_valid = any(len(b.ranked_applicants) > 0 for b in boards)
        has_any_fit = any(b.fitting_count > 0 for b in boards)

        if (
            not has_any_valid
            and invalid_applicants
            and len(invalid_applicants) == len(task.applicants)
        ):
            outcome = RunOutcome.NOT_A_CV
        elif not has_any_valid or not has_any_fit:
            outcome = RunOutcome.NO_MATCH
        else:
            outcome = RunOutcome.OK

        total_in = (matching_out.tokens_in if matching_out else 0) + ranking_out.tokens_in + orch_in
        total_out = (
            (matching_out.tokens_out if matching_out else 0) + ranking_out.tokens_out + orch_out
        )
        cost_info = calculate_token_cost(
            model=get_settings().GLM_MODEL,
            tokens_in=total_in,
            tokens_out=total_out,
        )

        log_step(
            "multi_agent.coordinator.end",
            run_id=run_id,
            trace_id=trace_id,
            boards_n=len(boards),
            ranked_applicants_n=sum(len(b.ranked_applicants) for b in boards),
            outcome=outcome.value,
            tokens_in=total_in,
            tokens_out=total_out,
            cost_usd=cost_info["cost_usd"],
        )

        return ApplicantRankingResult(
            run_id=run_id,
            trace_id=trace_id,
            status=RunStatus.SUCCEEDED,
            outcome=outcome,
            boards=boards,
            invalid_applicants=invalid_applicants,
            warnings=ranking_out.warnings
            if ranking_out.warnings
            else (matching_out.warnings if matching_out else []),
            matching=matching_out,
            ranking=ranking_out,
            explainer=explainer_out,
            synthesis=synthesis,
            tokens_in=total_in,
            tokens_out=total_out,
            cost_usd=cost_info["cost_usd"],
        )
