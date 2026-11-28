import asyncio
import logging
from typing import Any

from app.agents.budget import HarnessStop, LoopDetector, RunBudget, StopReason
from app.agents.deps import AgentDeps
from app.agents.role_policy import AgentRole, authorize_skill, authorize_tool
from app.core.config import get_settings
from app.core.logging import log_step
from app.core.security import CurrentUser
from app.features.job_match.freshness import check_projects_freshness_concurrent
from app.features.job_match.index.sync import ensure_project_in_db
from app.features.job_match.multi_agent.schemas import (
    ClassifiedJobMatch,
    MatchingAgentOutput,
    classify_coverage,
)
from app.features.job_match.ports import IndexRow, MatchCriteria, PipelineOptions
from app.features.job_match.profile import extract_profile
from app.features.job_match.retrieval import build_queries, rrf_fuse
from app.features.job_match.skill_match import match_skills_for_project
from app.ml import get_embedder
from app.skill_schemas.candidate import CandidateProfile

logger = logging.getLogger(__name__)


class MatchingAgent:
    """
    Level 2 Agent (role: matcher).
    Extracts candidate profile, retrieves jobs from local job_index (hybrid_search),
    compares CV vs. job skills using `match-skills`, and classifies match results.
    """

    role = AgentRole.MATCHER

    def __init__(
        self,
        store: Any = None,
        db_session: Any = None,
        core_rpc: Any = None,
    ) -> None:
        self.store = store
        self.db_session = db_session
        self.core_rpc = core_rpc

    async def run(
        self,
        cv_text: str,
        criteria: MatchCriteria,
        project_id: str | None = None,
        user: CurrentUser | None = None,
        budget: RunBudget | None = None,
        options: PipelineOptions | None = None,
        parent_run_id: str | None = None,
        on_stage: Any = None,
    ) -> MatchingAgentOutput:
        budget = budget or RunBudget()
        options = options or PipelineOptions()
        eff_user = user or CurrentUser(user_id="system", email="system@example.com", role="USER")
        warnings: list[dict[str, str]] = []
        stop_reason = StopReason.MODEL_DONE

        log_step("multi_agent.matcher.start", parent_run_id=parent_run_id)

        # 1. Extract Candidate Profile (authorized skill)
        if on_stage:
            on_stage("s1_profile")
        authorize_skill(self.role, "extract-candidate-profile")
        profile, _outcome, p_warnings = await extract_profile(
            cleaned_cv=cv_text,
            budget=budget,
            user=eff_user,
            deps=AgentDeps(
                user=eff_user,
                agent_role=self.role.value,
                parent_run_id=parent_run_id,
            ),
            options=options,
            parent_run_id=parent_run_id,
        )
        for w in p_warnings:
            warnings.append({"code": w.code, "message": w.message})
        log_step(
            "multi_agent.matcher.profile",
            parent_run_id=parent_run_id,
            skills_n=len(profile.skills),
        )

        # 2. Retrieve Candidate Jobs (DB-first by project_id via ensure_project_in_db, or hybrid catalog)
        if on_stage:
            on_stage("s4_retrieve")
        projects_jobs: dict[str, list[dict[str, Any]]] = {}
        pool_job_ids: list[str] = []
        if project_id and self.db_session is not None:
            authorize_tool(self.role, "ensure_project_in_db")
            rows = await ensure_project_in_db(
                session=self.db_session,
                project_id=project_id,
                core_rpc=self.core_rpc,
            )
            for r in rows:
                projects_jobs.setdefault(r.project_id, []).append(self._index_row_to_job(r))
                pool_job_ids.append(r.job_id)
        else:
            authorize_tool(self.role, "retrieve_candidate_jobs")
            projects_jobs, pool_job_ids, ret_warnings = await self._retrieve_from_catalog(
                profile=profile,
                criteria=criteria,
                options=options,
                budget=budget,
            )
            warnings.extend(ret_warnings)

        log_step(
            "multi_agent.matcher.retrieve",
            parent_run_id=parent_run_id,
            projects_n=len(projects_jobs),
            pool_jobs_n=len(pool_job_ids),
        )

        # 2b. Concurrent freshness check across all retrieved projects before match-skills & L3 fan-out
        if self.core_rpc is not None and projects_jobs:
            if on_stage:
                on_stage("s8_freshness")
            before_projects = len(projects_jobs)
            fresh_inputs = [
                {"project_id": pid, "jobs": jobs} for pid, jobs in projects_jobs.items()
            ]
            (
                verified_projects,
                fresh_warnings,
                _is_partial,
            ) = await check_projects_freshness_concurrent(
                projects=fresh_inputs,
                rpc=self.core_rpc,
                concurrency=8,
            )
            for fw in fresh_warnings:
                if not any(w.get("code") == fw for w in warnings):
                    warnings.append({"code": fw, "message": fw})
            projects_jobs = {
                vp["project_id"]: vp["jobs"] for vp in verified_projects if vp.get("jobs")
            }
            log_step(
                "multi_agent.matcher.freshness",
                parent_run_id=parent_run_id,
                before_projects=before_projects,
                after_projects=len(projects_jobs),
                after_jobs=sum(len(j) for j in projects_jobs.values()),
            )

        # 3. Match skills and classify full retrieved pool concurrently (exact pipeline.py parity)
        if on_stage:
            on_stage("s5b_skill_match")
        authorize_skill(self.role, "match-skills")
        authorize_tool(self.role, "classify_cv_jd_match")

        concurrency = max(get_settings().JOB_MATCH_LLM_CONCURRENCY, 6)
        sem = asyncio.Semaphore(concurrency)

        async def _match_one(
            pid: str, jobs: list[dict[str, Any]]
        ) -> tuple[str, list[dict[str, Any]], dict[str, Any], list[str], StopReason | None]:
            async with sem:
                job_skills_map = {j["job_id"]: list(j.get("skills") or []) for j in jobs}
                try:
                    matched_map, m_warnings = await match_skills_for_project(
                        project_id=pid,
                        project_jobs=job_skills_map,
                        profile=profile,
                        budget=budget,
                        options=options,
                        parent_run_id=parent_run_id,
                    )
                    return pid, jobs, matched_map, m_warnings, None
                except HarnessStop as exc:
                    return pid, jobs, {}, [], exc.reason

        batch_results = await asyncio.gather(
            *(_match_one(pid, jobs) for pid, jobs in projects_jobs.items())
        )

        classified: list[ClassifiedJobMatch] = []
        for pid, jobs, matched_map, m_warnings, err_stop in batch_results:
            if err_stop is not None:
                stop_reason = err_stop
                continue
            for mw in m_warnings:
                warnings.append({"code": mw, "message": mw})
            for j in jobs:
                jid = j["job_id"]
                res = matched_map.get(jid, {})
                cov = float(res.get("coverage", 0.0))
                cls_label = classify_coverage(cov)
                classified.append(
                    ClassifiedJobMatch(
                        project_id=pid,
                        job_id=jid,
                        title=j.get("title", ""),
                        project_title=j.get("project_title", ""),
                        classification=cls_label,
                        skill_coverage=cov,
                        matched_skills=list(res.get("matched", [])),
                        missing_skills=list(res.get("missing", [])),
                        raw_job=j,
                    )
                )

        log_step(
            "multi_agent.matcher.classify",
            parent_run_id=parent_run_id,
            classified_n=len(classified),
        )
        log_step(
            "multi_agent.matcher.end",
            parent_run_id=parent_run_id,
            stop_reason=stop_reason.value,
            tokens_in=budget.usage.input_tokens or 0,
            tokens_out=budget.usage.output_tokens or 0,
        )

        return MatchingAgentOutput(
            profile=profile,
            classified_matches=classified,
            pool_job_ids=pool_job_ids,
            warnings=warnings,
            stop_reason=stop_reason,
            tokens_in=budget.usage.input_tokens or 0,
            tokens_out=budget.usage.output_tokens or 0,
        )

    async def _retrieve_from_catalog(
        self,
        profile: CandidateProfile,
        criteria: MatchCriteria,
        options: PipelineOptions,
        budget: RunBudget,
    ) -> tuple[dict[str, list[dict[str, Any]]], list[str], list[dict[str, str]]]:
        warnings: list[dict[str, str]] = []
        projects_jobs: dict[str, list[dict[str, Any]]] = {}
        pool_job_ids: list[str] = []
        loop_detector = LoopDetector(window_size=6)

        store_usable = self.store is not None and (
            self.store.is_usable() if hasattr(self.store, "is_usable") else True
        )

        if not store_usable:
            warnings.append(
                {
                    "code": "INDEX_UNAVAILABLE",
                    "message": "Local job_index is unavailable; ensure `make migrate-jobs` has been run.",
                }
            )
            return projects_jobs, pool_job_ids, warnings

        q0, queries, lexical = build_queries(profile)
        skill_names = [s if isinstance(s, str) else s.name for s in (profile.skills or [])]
        loop_detector.check(q0, skill_names)

        settings = get_settings()
        dense_queries: list[list[float]] = []
        if options.dense and settings.ML_ENABLED and queries:
            try:
                dense_queries = await asyncio.to_thread(get_embedder().embed, queries)
            except Exception:
                dense_queries = []

        dense_lists, lex_hits = await self.store.hybrid_search(
            dense_queries=dense_queries,
            lexical=lexical if options.lexical else "",
            criteria=criteria,
            top=options.list_size,
        )
        fused_inputs = list(dense_lists)
        if options.lexical:
            fused_inputs.append(lex_hits)
        fused = rrf_fuse(fused_inputs, k=60)[: options.pool_size]
        pool_job_ids = [h.job_id for h in fused]
        rows = await self.store.get_rows(pool_job_ids)
        for r in rows:
            projects_jobs.setdefault(r.project_id, []).append(self._index_row_to_job(r))
        return projects_jobs, pool_job_ids, warnings

    @staticmethod
    def _index_row_to_job(r: IndexRow) -> dict[str, Any]:
        return {
            "project_id": r.project_id,
            "project_title": r.project_title,
            "job_id": r.job_id,
            "title": r.job_title,
            "description": r.job_description,
            "skills": list(r.skills),
            "requirements": list(r.requirements),
            "salary_type": r.salary_type,
            "budget_min": r.budget_min,
            "budget_max": r.budget_max,
            "experience_level": r.experience_level,
            "hours_per_day": r.hours_per_day,
            "project_status": r.project_status,
            "job_status": r.job_status,
        }
