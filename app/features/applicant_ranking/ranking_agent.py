import asyncio
import logging

from app.agents.role_policy import AgentRole, authorize_tool
from app.core.config import get_settings
from app.core.logging import log_step
from app.features.applicant_ranking.schemas import (
    ClassifiedApplicantMatch,
    JobRankingBoard,
    MatchingAgentOutput,
    OrchestratorBrief,
    RankingAgentOutput,
    VerifiedRankedApplicant,
)
from app.features.applicant_ranking.scoring import (
    compute_applicant_score,
    compute_budget_score,
    compute_experience_score,
    compute_timeline_score,
)
from app.features.job_match.ports import PipelineOptions
from app.ml import get_reranker

logger = logging.getLogger(__name__)


class ApplicantRankingAgent:
    """
    Level 3a Parallel Specialist Agent (role: ranker) for UC3.
    Scores and ranks applicants per target job using cross-encoder reranking
    (BAAI/bge-reranker-v2-m3) + deterministic multi-criteria scoring
    (skills, experience, optional budget & timeline alignment).
    """

    role = AgentRole.RANKER

    async def run(
        self,
        matching_output: MatchingAgentOutput,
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

        # Group classified matches by job_id (preserving target_jobs order)
        by_job: dict[str, list[ClassifiedApplicantMatch]] = {}
        for m in matching_output.classified_matches:
            by_job.setdefault(m.job_id, []).append(m)

        # 1. Batch cross-encoder rerank across all (JD, applicant) pairs
        authorize_tool(self.role, "rerank_candidates")
        rerank_scores: dict[str, float] = {}
        reranker_available = False
        if options.rerank and matching_output.classified_matches:
            try:
                rerank_scores, reranker_available = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._score_reranker,
                        matching_output.classified_matches,
                    ),
                    timeout=30.0,
                )
            except TimeoutError:
                logger.warning("UC3 reranker timed out after 30s on CPU, using degraded scoring")
                rerank_scores, reranker_available = {}, False

        log_step(
            "multi_agent.ranker.rerank",
            parent_run_id=parent_run_id,
            reranker_available=reranker_available,
            pairs_n=len(matching_output.classified_matches),
        )

        # 2. Deterministic multi-criteria scoring & ranking per job
        authorize_tool(self.role, "compute_applicant_ranking")
        boards: list[JobRankingBoard] = []

        ordered_job_ids = list(dict.fromkeys(tj.job_id for tj in matching_output.target_jobs))
        for jid in by_job:
            if jid not in ordered_job_ids:
                ordered_job_ids.append(jid)

        for jid in ordered_job_ids:
            matches_for_job = by_job.get(jid, [])
            if not matches_for_job:
                continue

            ranked_list: list[VerifiedRankedApplicant] = []
            for item in matches_for_job:
                pair_key = f"{item.job_id}::{item.applicant_id}"
                r_score = rerank_scores.get(pair_key)
                profile_level = (
                    getattr(item.profile, "experience_level", None) if item.profile else None
                )
                e_score = compute_experience_score(
                    profile_level, item.raw_job.get("experience_level")
                )
                b_score = compute_budget_score(
                    item.proposed_budget,
                    item.raw_job.get("budget_min"),
                    item.raw_job.get("budget_max"),
                )
                t_score = compute_timeline_score(
                    item.proposed_hours_per_day,
                    item.raw_job.get("hours_per_day"),
                )
                match_score, fits, breakdown = compute_applicant_score(
                    r=r_score,
                    c=item.skill_coverage,
                    e=e_score,
                    b=b_score,
                    t=t_score,
                    reranker_available=reranker_available and r_score is not None,
                )
                matched_skill_names = [
                    ms.get("name", str(ms)) if isinstance(ms, dict) else str(ms)
                    for ms in item.matched_skills
                ]
                ranked_list.append(
                    VerifiedRankedApplicant(
                        rank=0,
                        applicant_id=item.applicant_id,
                        label=item.label or item.applicant_id,
                        project_id=item.project_id,
                        job_id=item.job_id,
                        project_title=item.project_title,
                        job_title=item.job_title,
                        match_score=match_score,
                        fits=fits,
                        score_breakdown=breakdown,
                        classification=item.classification,
                        double_check_passed=True,
                        matched_skills=matched_skill_names,
                        missing_skills=list(item.missing_skills),
                        matched_requirements=list(matched_skill_names),
                        explanation="",
                    )
                )

            ranked_list.sort(
                key=lambda x: (x.match_score, x.score_breakdown.get("skill_coverage", 0.0)),
                reverse=True,
            )
            for idx, ranked in enumerate(ranked_list, start=1):
                ranked.rank = idx

            first = matches_for_job[0]
            boards.append(
                JobRankingBoard(
                    project_id=first.project_id,
                    job_id=jid,
                    project_title=first.project_title,
                    job_title=first.job_title,
                    ranked_applicants=ranked_list,
                    fitting_count=sum(1 for a in ranked_list if a.fits),
                )
            )

        log_step(
            "multi_agent.ranker.end",
            parent_run_id=parent_run_id,
            boards_n=len(boards),
            ranked_n=sum(len(b.ranked_applicants) for b in boards),
        )
        return RankingAgentOutput(boards=boards, warnings=warnings)

    @staticmethod
    def _score_reranker(
        candidates: list[ClassifiedApplicantMatch],
    ) -> tuple[dict[str, float], bool]:
        settings = get_settings()
        if not candidates or not settings.ML_ENABLED:
            return {}, False
        try:
            reranker = get_reranker()
            pairs: list[tuple[str, str]] = []
            keys: list[str] = []
            for c in candidates:
                jd_skills = " ".join(
                    str(s)
                    for s in (
                        (c.raw_job.get("required_skills") or [])
                        + (c.raw_job.get("preferred_skills") or [])
                    )
                )
                jd_text = (
                    f"{c.job_title} | {jd_skills} | {str(c.raw_job.get('description', ''))[:300]}"
                )[:450]

                skill_names = (
                    [
                        s if isinstance(s, str) else s.name
                        for s in (getattr(c.profile, "skills", None) or [])
                    ]
                    if c.profile
                    else []
                )
                roles = (
                    [getattr(r, "title", str(r)) for r in (getattr(c.profile, "roles", None) or [])]
                    if c.profile
                    else []
                )
                cand_text = (f"{' '.join(roles[:3])} | {' '.join(skill_names)}" or "applicant")[
                    :450
                ]
                pairs.append((jd_text, cand_text))
                keys.append(f"{c.job_id}::{c.applicant_id}")

            scores = reranker.score_batch(pairs)
            return {k: float(s) for k, s in zip(keys, scores)}, True
        except Exception as exc:
            logger.warning("UC3 reranker unavailable, using degraded scoring: %s", exc)
            return {}, False
