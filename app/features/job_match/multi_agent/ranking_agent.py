import asyncio
import logging
from typing import Any

from app.agents.role_policy import AgentRole, authorize_tool
from app.core.config import get_settings
from app.core.logging import log_step
from app.features.job_match.criteria import matches
from app.features.job_match.multi_agent.schemas import (
    ClassifiedJobMatch,
    MatchingAgentOutput,
    OrchestratorBrief,
    RankingAgentOutput,
    VerifiedRankedItem,
)
from app.features.job_match.ports import MatchCriteria, PipelineOptions
from app.features.job_match.scoring import compute_experience_score, compute_job_score
from app.ml import get_reranker

logger = logging.getLogger(__name__)


class RankingAgent:
    """
    Level 3a Parallel Specialist Agent (role: ranker).
    Filters classified matches against MatchCriteria, runs cross-encoder reranking
    (BAAI/bge-reranker-v2-m3) + deterministic multi-criteria scoring, and produces
    the authoritative ranked order and fit scores.
    """

    role = AgentRole.RANKER

    async def run(
        self,
        matching_output: MatchingAgentOutput,
        criteria: MatchCriteria,
        brief: OrchestratorBrief | None = None,
        parent_run_id: str | None = None,
        options: PipelineOptions | None = None,
    ) -> RankingAgentOutput:
        brief = brief or OrchestratorBrief()
        options = options or PipelineOptions()
        log_step(
            "multi_agent.ranker.start",
            parent_run_id=parent_run_id,
            candidates_n=len(matching_output.classified_matches),
        )

        warnings = list(matching_output.warnings)

        # 1. Criteria filtering
        filtered: list[ClassifiedJobMatch] = []
        for item in matching_output.classified_matches:
            if matches(criteria, dict(item.raw_job)):
                filtered.append(item)

        # 2. Cross-encoder rerank score (r) on top candidates (offloaded to worker thread with timeout)
        authorize_tool(self.role, "rerank_candidates")
        rerank_scores: dict[str, float] = {}
        reranker_available = False
        if options.rerank:
            rerank_pool = sorted(filtered, key=lambda c: c.skill_coverage, reverse=True)[:20]
            try:
                rerank_scores, reranker_available = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._score_reranker,
                        matching_output.profile,
                        rerank_pool,
                    ),
                    timeout=30.0,
                )
            except TimeoutError:
                logger.warning("Reranker timed out after 30s on CPU, using degraded scoring")
                rerank_scores, reranker_available = {}, False
        log_step(
            "multi_agent.ranker.rerank",
            parent_run_id=parent_run_id,
            reranker_available=reranker_available,
            filtered_n=len(filtered),
        )

        # 3. Deterministic scoring & ranking
        authorize_tool(self.role, "verify_requirement_evidence")
        authorize_tool(self.role, "compute_final_ranking")

        profile_level = getattr(matching_output.profile, "experience_level", None)
        scored_items: list[VerifiedRankedItem] = []

        for item in filtered:
            r_score = rerank_scores.get(item.job_id)
            if not options.features and reranker_available and r_score is not None:
                match_score = round(round(r_score, 6) * 100.0)
                fits = round(r_score, 6) >= 0.45
            else:
                e_score = compute_experience_score(
                    profile_level, item.raw_job.get("experience_level")
                )
                match_score, fits = compute_job_score(
                    r=r_score,
                    c=item.skill_coverage,
                    e=e_score,
                    reranker_available=reranker_available and r_score is not None,
                )
            matched_reqs = [
                ms.get("name", str(ms)) if isinstance(ms, dict) else str(ms)
                for ms in item.matched_skills
            ]
            scored_items.append(
                VerifiedRankedItem(
                    project_id=item.project_id,
                    job_id=item.job_id,
                    title=item.title,
                    project_title=item.project_title,
                    rank=0,
                    match_score=match_score,
                    fits=fits,
                    classification=item.classification,
                    double_check_passed=True,
                    matched_skills=matched_reqs,
                    matched_requirements=matched_reqs,
                    missing_skills=item.missing_skills,
                    explanation="",
                    raw_job=item.raw_job,
                )
            )

        # Keep only fitting jobs (S >= 0.45) to match pipeline.py's NO_MATCH threshold
        scored_items = [x for x in scored_items if x.fits]
        scored_items.sort(key=lambda x: x.match_score, reverse=True)
        top_limit = max(1, getattr(criteria, "limit", 10) or 10)
        scored_items = scored_items[:top_limit]
        for idx, ranked in enumerate(scored_items, start=1):
            ranked.rank = idx

        log_step(
            "multi_agent.ranker.end",
            parent_run_id=parent_run_id,
            ranked_n=len(scored_items),
        )
        return RankingAgentOutput(
            ranked_items=scored_items,
            warnings=warnings,
        )

    @staticmethod
    def _score_reranker(
        profile: Any,
        candidates: list[ClassifiedJobMatch],
    ) -> tuple[dict[str, float], bool]:
        settings = get_settings()
        if not candidates or not settings.ML_ENABLED:
            return {}, False
        try:
            reranker = get_reranker()
            skill_names = [
                s if isinstance(s, str) else s.name
                for s in (getattr(profile, "skills", None) or [])
            ]
            query_text = (" ".join(skill_names) or "freelancer")[:250]
            pairs = [
                (
                    query_text,
                    (
                        f"{c.title} | "
                        f"{' '.join(str(s) for s in (c.raw_job.get('skills') or []))} | "
                        f"{str(c.raw_job.get('description', ''))[:400]}"
                    )[:600],
                )
                for c in candidates
            ]
            scores = reranker.score_batch(pairs)
            return {c.job_id: float(s) for c, s in zip(candidates, scores)}, True
        except Exception as exc:
            logger.warning("Reranker unavailable, using degraded scoring: %s", exc)
            return {}, False
