import asyncio
import logging
import unicodedata
from typing import Any

from sqlalchemy import select

from app.agents.budget import HarnessStop, RunBudget, StopReason
from app.agents.deps import AgentDeps
from app.agents.role_policy import AgentRole, authorize_skill, authorize_tool
from app.core.config import get_settings
from app.core.errors import PiiRemovalFailedError
from app.core.logging import log_step
from app.core.security import CurrentUser
from app.db.models import JobIndexRow
from app.features.applicant_ranking.schemas import (
    ApplicantInput,
    ApplicantRankingTaskInput,
    ClassifiedApplicantMatch,
    MatchingAgentOutput,
    TargetJobSpec,
    classify_coverage,
)
from app.features.job_match.index.sync import ensure_project_in_db
from app.features.job_match.pipeline import _is_cv_precheck, clean_cv
from app.features.job_match.ports import IndexRow, PipelineOptions
from app.features.job_match.profile import extract_profile
from app.features.job_match.skill_match import match_skills_for_project
from app.skill_schemas.candidate import CandidateProfile

logger = logging.getLogger(__name__)


def _fold(text: str) -> str:
    nfkd = unicodedata.normalize("NFD", (text or "").lower().strip())
    return "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")


def _index_row_to_spec(r: IndexRow | JobIndexRow) -> TargetJobSpec:
    skills = list(r.skills or [])
    return TargetJobSpec(
        project_id=r.project_id,
        job_id=r.job_id,
        project_title=r.project_title,
        title=r.job_title,
        description=r.job_description,
        required_skills=skills,
        preferred_skills=[],
        requirements=list(r.requirements or []),
        experience_level=r.experience_level,
        salary_type=r.salary_type,
        budget_min=float(r.budget_min) if r.budget_min is not None else None,
        budget_max=float(r.budget_max) if r.budget_max is not None else None,
        hours_per_day=float(r.hours_per_day) if r.hours_per_day is not None else None,
        period=r.period,
        doc_text=r.doc_text,
    )


class ApplicantMatchingAgent:
    """
    Level 2 Agent (role: matcher) for UC3 Intelligent Applicant Ranking.
    1. Resolves target Job(s)/Project(s) DB-first (Task 63 `ensure_project_in_db`), supporting:
       - Case 1 (`scope="all_posted"`): all open posted projects/jobs
       - Case 2 (`scope="single"`): specific project/job by `project_id`, `job_id`, or `[NAME]`
    2. Validates & PII-cleans each applicant CV (flagging `NOT_A_CV` cleanly without crashing the batch).
    3. Extracts each applicant's `CandidateProfile` ONCE (shared across target jobs).
    4. Runs `match-skills` concurrently per (applicant, target_job) and classifies matches.
    """

    role = AgentRole.MATCHER

    def __init__(
        self,
        db_session: Any = None,
        core_rpc: Any = None,
    ) -> None:
        self.db_session = db_session
        self.core_rpc = core_rpc

    async def run(
        self,
        task: ApplicantRankingTaskInput,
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
        invalid_applicants: list[dict[str, str]] = []
        stop_reason = StopReason.MODEL_DONE

        log_step(
            "multi_agent.matcher.start",
            parent_run_id=parent_run_id,
            applicants_n=len(task.applicants),
            scope=task.scope,
        )

        # 1. Resolve target JDs (DB-first via Task 63, fallback to Core RPC on miss)
        if on_stage:
            on_stage("s4_retrieve")
        authorize_tool(self.role, "load_target_jobs")
        target_jobs, ret_warnings = await self._resolve_target_jobs(task=task, user=eff_user)
        warnings.extend(ret_warnings)
        log_step(
            "multi_agent.matcher.retrieve",
            parent_run_id=parent_run_id,
            target_jobs_n=len(target_jobs),
        )
        if not target_jobs:
            return MatchingAgentOutput(
                target_jobs=[],
                classified_matches=[],
                invalid_applicants=[],
                warnings=warnings,
                stop_reason=StopReason.MODEL_DONE,
                tokens_in=budget.usage.input_tokens or 0,
                tokens_out=budget.usage.output_tokens or 0,
            )

        # 2. Pre-check & PII-clean all applicant CVs; extract each valid CandidateProfile ONCE
        if on_stage:
            on_stage("s1_profile")
        authorize_skill(self.role, "extract-candidate-profile")

        valid_applicants: list[tuple[ApplicantInput, str]] = []
        for app_in in task.applicants:
            raw_cv = (app_in.cv_text or "").strip()
            if not raw_cv or not _is_cv_precheck(raw_cv):
                invalid_applicants.append(
                    {
                        "applicant_id": app_in.applicant_id,
                        "label": app_in.label or app_in.applicant_id,
                        "reason": "NOT_A_CV",
                    }
                )
                continue
            try:
                cleaned = clean_cv(raw_cv, source="cv", is_file=True, user=eff_user)
            except PiiRemovalFailedError:
                invalid_applicants.append(
                    {
                        "applicant_id": app_in.applicant_id,
                        "label": app_in.label or app_in.applicant_id,
                        "reason": "NOT_A_CV",
                    }
                )
                continue
            valid_applicants.append((app_in, cleaned))

        concurrency = max(get_settings().JOB_MATCH_LLM_CONCURRENCY, 6)
        sem = asyncio.Semaphore(concurrency)

        async def _extract_one(app_in: ApplicantInput, cleaned_cv: str):
            async with sem:
                profile, _outcome, p_warnings = await extract_profile(
                    cleaned_cv=cleaned_cv,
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
                return app_in, profile, p_warnings

        profile_results = (
            await asyncio.gather(*(_extract_one(a, txt) for a, txt in valid_applicants))
            if valid_applicants
            else []
        )

        applicant_profiles: list[tuple[ApplicantInput, CandidateProfile]] = []
        for app_in, profile, p_warnings in profile_results:
            for w in p_warnings:
                warnings.append({"code": w.code, "message": w.message})
            applicant_profiles.append((app_in, profile))

        log_step(
            "multi_agent.matcher.profile",
            parent_run_id=parent_run_id,
            valid_applicants_n=len(applicant_profiles),
            invalid_applicants_n=len(invalid_applicants),
        )

        # 3. Match skills for each (applicant, project_jobs) concurrently
        if on_stage:
            on_stage("s5b_skill_match")
        authorize_skill(self.role, "match-skills")
        authorize_tool(self.role, "classify_cv_jd_match")

        jobs_by_project: dict[str, list[TargetJobSpec]] = {}
        for tj in target_jobs:
            jobs_by_project.setdefault(tj.project_id, []).append(tj)

        async def _match_applicant_project(
            app_in: ApplicantInput,
            profile: CandidateProfile,
            pid: str,
            proj_jobs: list[TargetJobSpec],
        ):
            async with sem:
                job_skills_map = {j.job_id: j.all_skills for j in proj_jobs}
                try:
                    matched_map, m_warnings = await match_skills_for_project(
                        project_id=pid,
                        project_jobs=job_skills_map,
                        profile=profile,
                        budget=budget,
                        options=options,
                        parent_run_id=parent_run_id,
                    )
                    return app_in, profile, proj_jobs, matched_map, m_warnings, None
                except HarnessStop as exc:
                    return app_in, profile, proj_jobs, {}, [], exc.reason

        match_tasks = []
        for app_in, profile in applicant_profiles:
            for pid, pjobs in jobs_by_project.items():
                scoped_jobs = (
                    [j for j in pjobs if j.job_id == app_in.target_job_id]
                    if app_in.target_job_id
                    else pjobs
                )
                if scoped_jobs:
                    match_tasks.append(_match_applicant_project(app_in, profile, pid, scoped_jobs))
        batch_results = await asyncio.gather(*match_tasks) if match_tasks else []

        classified: list[ClassifiedApplicantMatch] = []
        for app_in, profile, proj_jobs, matched_map, m_warnings, err_stop in batch_results:
            if err_stop is not None:
                stop_reason = err_stop
                continue
            for mw in m_warnings:
                warnings.append({"code": mw, "message": mw})
            for tj in proj_jobs:
                res = matched_map.get(tj.job_id, {})
                cov = float(res.get("coverage", 0.0))
                cls_label = classify_coverage(cov)
                classified.append(
                    ClassifiedApplicantMatch(
                        applicant_id=app_in.applicant_id,
                        label=app_in.label or app_in.applicant_id,
                        project_id=tj.project_id,
                        job_id=tj.job_id,
                        project_title=tj.project_title,
                        job_title=tj.title,
                        classification=cls_label,
                        skill_coverage=cov,
                        matched_skills=list(res.get("matched", [])),
                        missing_skills=list(res.get("missing", [])),
                        profile=profile,
                        proposed_budget=app_in.proposed_budget,
                        proposed_hours_per_day=app_in.proposed_hours_per_day,
                        raw_job=tj.model_dump(),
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
            target_jobs=target_jobs,
            classified_matches=classified,
            invalid_applicants=invalid_applicants,
            warnings=warnings,
            stop_reason=stop_reason,
            tokens_in=budget.usage.input_tokens or 0,
            tokens_out=budget.usage.output_tokens or 0,
        )

    async def _resolve_target_jobs(
        self,
        task: ApplicantRankingTaskInput,
        user: CurrentUser,
    ) -> tuple[list[TargetJobSpec], list[dict[str, str]]]:
        """DB-first target JD resolution supporting both `single` and `all_posted` scopes."""
        warnings: list[dict[str, str]] = []

        # 0. Explicit target_jobs passed directly (e.g. unit tests / evals)
        if task.target_jobs:
            return list(task.target_jobs), warnings

        # 1. Explicit project_id -> DB-first via Task 63 ensure_project_in_db
        if task.project_id and self.db_session is not None:
            authorize_tool(self.role, "ensure_project_in_db")
            rows = await ensure_project_in_db(
                session=self.db_session,
                project_id=task.project_id,
                core_rpc=self.core_rpc,
            )
            specs = [_index_row_to_spec(r) for r in rows]
            if task.job_id:
                specs = [s for s in specs if s.job_id == task.job_id]
            return specs, warnings

        # 2. Scope = "all_posted": resolve owned project IDs via Core search, load jobs DB-first
        if task.scope == "all_posted":
            specs: list[TargetJobSpec] = []
            owned_pids: list[str] = []
            core_search_succeeded = False
            if self.core_rpc is not None:
                try:
                    search_args: dict[str, Any] = {"status": "OPEN", "page": 0, "size": 50}
                    if user.user_id:
                        search_args["employerId"] = user.user_id
                    reply = await self.core_rpc.call("core.project.search", search_args)
                    if reply and reply.get("ok"):
                        core_search_succeeded = True
                        for p in reply.get("data", {}).get("data") or []:
                            pid = str(p.get("id") or "")
                            if pid:
                                owned_pids.append(pid)
                except Exception as exc:
                    logger.warning("Core search for all_posted failed: %s", exc)
                    warnings.append({"code": "CORE_SEARCH_FALLBACK", "message": str(exc)})

            if owned_pids and self.db_session is not None:
                authorize_tool(self.role, "ensure_project_in_db")
                for pid in owned_pids:
                    rows = await ensure_project_in_db(
                        session=self.db_session,
                        project_id=pid,
                        core_rpc=self.core_rpc,
                    )
                    specs.extend(_index_row_to_spec(r) for r in rows)
                if specs:
                    return specs, warnings

            # In live Core mode, if Core explicitly returned 0 owned projects, NEVER fall back
            # to unfiltered local job_index (which contains other employers' / stale mock jobs).
            if core_search_succeeded and get_settings().CORE_RPC_MODE != "mock":
                return [], warnings

            # Fallback: read active open jobs directly from local DB (mock/offline mode only)
            if self.db_session is not None:
                stmt = (
                    select(JobIndexRow)
                    .where(
                        JobIndexRow.project_status == "OPEN",
                        JobIndexRow.job_status == "RECRUITING",
                    )
                    .limit(50)
                )
                db_rows = (await self.db_session.execute(stmt)).scalars().all()
                return [_index_row_to_spec(r) for r in db_rows], warnings

            return [], warnings

        # 3. Scope = "single" with project_query ([NAME]) or job_id -> DB-first title search
        if self.db_session is not None:
            stmt = select(JobIndexRow).where(
                JobIndexRow.project_status == "OPEN",
                JobIndexRow.job_status == "RECRUITING",
            )
            if task.job_id:
                stmt = stmt.where(JobIndexRow.job_id == task.job_id)
            db_rows = (await self.db_session.execute(stmt)).scalars().all()

            if task.job_id and db_rows:
                return [_index_row_to_spec(r) for r in db_rows], warnings

            q_fold = _fold(task.project_query)
            if q_fold:
                # Prefer exact/substring job_title matches; fallback to project_title matches
                job_hits = [r for r in db_rows if q_fold in _fold(r.job_title)]
                if job_hits:
                    return [_index_row_to_spec(r) for r in job_hits[:5]], warnings
                proj_hits = [r for r in db_rows if q_fold in _fold(r.project_title)]
                if proj_hits:
                    first_pid = proj_hits[0].project_id
                    return [
                        _index_row_to_spec(r) for r in proj_hits if r.project_id == first_pid
                    ], warnings
                # Token overlap fallback for partial phrases (e.g. "Backend Java")
                q_tokens = [t for t in q_fold.split() if len(t) >= 2]
                if q_tokens:
                    scored = []
                    for r in db_rows:
                        hay = f"{_fold(r.project_title)} {_fold(r.job_title)}"
                        hits = sum(1 for tok in q_tokens if tok in hay)
                        if hits > 0:
                            scored.append((hits, r))
                    if scored:
                        scored.sort(key=lambda pair: pair[0], reverse=True)
                        best_hits = scored[0][0]
                        best_rows = [r for h, r in scored if h == best_hits][:5]
                        return [_index_row_to_spec(r) for r in best_rows], warnings

        # 4. DB miss -> fallback to Core RPC keyword search + Task 63 ensure_project_in_db
        if task.project_query and self.core_rpc is not None:
            try:
                reply = await self.core_rpc.call(
                    "core.project.search",
                    {"keyword": task.project_query, "status": "OPEN", "page": 0, "size": 3},
                )
                if reply and reply.get("ok"):
                    projects = reply.get("data", {}).get("data") or []
                    if projects and self.db_session is not None:
                        pid = str(projects[0].get("id") or "")
                        if pid:
                            authorize_tool(self.role, "ensure_project_in_db")
                            rows = await ensure_project_in_db(
                                session=self.db_session,
                                project_id=pid,
                                core_rpc=self.core_rpc,
                            )
                            return [_index_row_to_spec(r) for r in rows], warnings
            except Exception as exc:
                logger.warning("Core keyword fallback failed for '%s': %s", task.project_query, exc)
                warnings.append({"code": "TARGET_JOB_NOT_FOUND", "message": str(exc)})

        warnings.append(
            {
                "code": "TARGET_JOB_NOT_FOUND",
                "message": "Could not resolve target project/job in DB or Core.",
            }
        )
        return [], warnings
