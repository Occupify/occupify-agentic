import asyncio
from contextvars import ContextVar
import logging
import re
import time
import uuid
from decimal import Decimal
from typing import Any

import pypdfium2 as pdfium

from app.agents.budget import RunBudget, StopReason
from app.core.config import get_settings
from app.core.log_sanitize import sanitize_text
from app.core.logging import bind_context, log_step
from app.core.pricing import calculate_token_cost
from app.core.security import CurrentUser
from app.documents.cv_text import gate_cv_text
from app.features.job_match.assessment import assess_shortlisted_projects
from app.features.job_match.criteria import matches as criteria_matches
from app.features.job_match.freshness import check_projects_freshness
from app.features.job_match.ports import (
    IndexRow,
    MatchCriteria,
    PipelineOptions,
    PipelineResult,
    RunResult,
    RunState,
)
from app.features.job_match.profile import extract_profile
from app.features.job_match.retrieval import build_queries, compute_exhausted, rrf_fuse
from app.features.job_match.sanitize import sanitize_project
from app.features.job_match.schemas import ErrorCode, JobMatchWarning, RunOutcome, RunStatus
from app.features.job_match.scoring import (
    compute_experience_score,
    compute_job_score,
    compute_project_scores,
)
from app.features.job_match.search_agent import maybe_search_more
from app.features.job_match.skill_match import match_skills_for_project
from app.features.job_match.validators import validate_v3_criteria
from app.ml import get_embedder, get_reranker

logger = logging.getLogger(__name__)


def handle_budget_exceeded_at_stage(stage: str) -> str:
    """Returns the budget exceeded fallback action based on current pipeline stage."""
    if stage in ("assessment", "s9_assessment", "skill_match", "s5b_skill_match"):
        return "rules_fallback"
    if stage in ("search", "s7_search_agent"):
        return "stop_budget"
    return "RUN_BUDGET_EXCEEDED"


_last_cv_removed_var: ContextVar[dict[str, int] | None] = ContextVar(
    "_last_cv_removed", default=None
)


def clean_cv(
    text: str, source: str = "cv", is_file: bool = True, user: CurrentUser | None = None
) -> str:
    """Cleans CV text using privacy gate. Raises exception if PII removal fails."""
    cv_obj = gate_cv_text(text, user=user)
    _last_cv_removed_var.set(dict(cv_obj.removed or {}))
    return cv_obj.text


def sanitize_boundary_text(text: str, boundary_tag: str) -> str:
    """Strips boundary marker lines to protect against boundary collision or prompt injection."""
    lines = text.splitlines()
    clean_lines = []
    open_tag = f"<{boundary_tag}>"
    close_tag = f"</{boundary_tag}>"
    for line in lines:
        if open_tag in line or close_tag in line or "---BOUNDARY---" in line:
            continue
        clean_lines.append(line)
    return "\n".join(clean_lines)


def _matched_cv_sections(text: str) -> list[str]:
    """Return up to 8 matched standard CV section keywords for S0a observability."""
    from app.privacy.sections import INCLUDED_SECTION_KEYWORDS, REMOVED_SECTION_KEYWORDS

    matched: list[str] = []
    seen: set[str] = set()
    for kw in INCLUDED_SECTION_KEYWORDS + REMOVED_SECTION_KEYWORDS:
        m = re.search(r"\b" + kw + r"\b", text, re.IGNORECASE)
        if m:
            label = m.group(0).strip().lower()
            if label and label not in seen:
                seen.add(label)
                matched.append(label)
                if len(matched) >= 8:
                    break
    return matched


def _is_cv_precheck(text: str) -> bool:
    """S0a pre-check: Verifies document contains at least one standard CV section header."""
    return len(_matched_cv_sections(text)) > 0


async def run_pipeline(
    cv_text: Any = None,
    user: CurrentUser | None = None,
    store: Any = None,
    core_rpc: Any = None,
    criteria: MatchCriteria | None = None,
    lang: str = "vi",
    options: PipelineOptions | None = None,
    on_stage: Any = None,
    state: RunState | None = None,
    pdf_bytes: bytes | None = None,
) -> PipelineResult:
    """Full UC4 pipeline orchestrator (S0a-S10) under RunBudget and privacy constraints."""
    settings = get_settings()
    state = state or RunState()
    criteria = criteria or MatchCriteria()
    options = options or PipelineOptions()
    if core_rpc is None:
        from app.messaging.core_client import get_core_rpc

        core_rpc = get_core_rpc()

    run_id = state.run_id or str(uuid.uuid4())
    state.run_id = run_id
    user_id = user.user_id if user else "anonymous"
    bind_context(
        run_id=run_id,
        use_case="job_match",
        user_id=user_id,
        redact_errors=True,
    )
    log_step("job_match.start", run_id=run_id, user_id=user_id)

    warnings: list[dict[str, str]] = []
    run_status = RunStatus.SUCCEEDED
    budget = RunBudget()
    pipeline_t0 = time.perf_counter()
    stage_t0: float | None = None
    current_stage: str | None = None

    def set_stage(st: str, *, actor: str = "CODE_GATE", why: str = "") -> None:
        nonlocal stage_t0, current_stage
        now = time.perf_counter()
        prev_info: dict[str, Any] = {}
        if current_stage is not None and stage_t0 is not None:
            prev_info = {
                "prev_stage": current_stage,
                "prev_ms": int((now - stage_t0) * 1000),
            }
        state.stage = st
        bind_context(stage=st)
        extra: dict[str, Any] = {"actor": actor}
        if why:
            extra["why"] = why
        log_step("job_match.stage", run_id=run_id, stage=st, **prev_info, **extra)
        current_stage = st
        stage_t0 = now
        if on_stage:
            on_stage(st)

    # -------------------------------------------------------------
    # S0a: CV text & pre-check
    # -------------------------------------------------------------
    set_stage(
        "s0_extract_text",
        actor="CODE_GATE",
        why="Extract text from PDF & enforce local PII privacy gate before any LLM call",
    )
    removed_counts: dict[str, int] = {}
    if cv_text is None and pdf_bytes is not None:
        try:
            pdf = pdfium.PdfDocument(pdf_bytes)
            raw_text = "".join(p.get_textpage().get_text_range() for p in pdf)
        except Exception as exc:
            logger.warning("Failed to extract PDF text: %s", exc)
            raw_text = ""

        set_stage(
            "s0a_precheck",
            actor="CODE_GATE",
            why="Check document contains standard CV sections before invoking LLM",
        )
        matched_secs = _matched_cv_sections(raw_text)
        if not matched_secs:
            log_step(
                "job_match.end",
                run_id=run_id,
                status=RunStatus.SUCCEEDED.value,
                outcome=RunOutcome.NOT_A_CV.value,
                ms=int((time.perf_counter() - pipeline_t0) * 1000),
                tokens_in=0,
                tokens_out=0,
                cost_usd=0.0,
            )
            bind_context(stage=None)
            return RunResult(
                status=RunStatus.SUCCEEDED,
                outcome=RunOutcome.NOT_A_CV,
                message="Failed to recognize document as a valid CV: no standard CV sections found.",
            )

        _last_cv_removed_var.set(None)
        try:
            cleaned_cv = clean_cv(raw_text, source="cv", is_file=True, user=user)
            removed_counts = dict(_last_cv_removed_var.get() or {})
        except Exception as exc:
            logger.warning("Privacy gate failed: %s", type(exc).__name__)
            log_step(
                "job_match.end",
                run_id=run_id,
                status=RunStatus.FAILED.value,
                error_code=ErrorCode.PII_REMOVAL_FAILED.value,
                ms=int((time.perf_counter() - pipeline_t0) * 1000),
                tokens_in=0,
                tokens_out=0,
                cost_usd=0.0,
            )
            bind_context(stage=None)
            return RunResult(
                status=RunStatus.FAILED,
                error_code=ErrorCode.PII_REMOVAL_FAILED,
                message=f"Privacy gate removal failed: {type(exc).__name__}",
            )

        log_step(
            "job_match.cv_gated",
            run_id=run_id,
            actor="PRIVACY_GATE",
            cv_source="pdf_bytes",
            cv_chars=len(cleaned_cv),
            removed_pii=removed_counts,
            why="All detected personal identifiers stripped locally; 0 raw PII forwarded to glm-4.5-air",
        )
        log_step(
            "job_match.precheck_passed",
            run_id=run_id,
            actor="CODE_GATE",
            matched_sections=matched_secs,
            why=f"Valid CV structure confirmed (sections: {', '.join(matched_secs[:5])}) → unlock S2 LLM profile extraction",
        )
    else:
        cleaned_cv = cv_text.text if hasattr(cv_text, "text") else (cv_text or "")
        removed_counts = dict(getattr(cv_text, "removed", None) or {})
        log_step(
            "job_match.cv_gated",
            run_id=run_id,
            actor="PRIVACY_GATE",
            cv_source="pre_cleaned_attachment",
            cv_chars=len(cleaned_cv),
            removed_pii=removed_counts,
            why="All detected personal identifiers stripped locally; 0 raw PII forwarded to glm-4.5-air",
        )
        set_stage(
            "s0a_precheck",
            actor="CODE_GATE",
            why="Check document contains standard CV sections before invoking LLM",
        )
        matched_secs = _matched_cv_sections(cleaned_cv)
        if not matched_secs:
            log_step(
                "job_match.end",
                run_id=run_id,
                status=RunStatus.SUCCEEDED.value,
                outcome=RunOutcome.NOT_A_CV.value,
                ms=int((time.perf_counter() - pipeline_t0) * 1000),
                tokens_in=0,
                tokens_out=0,
                cost_usd=0.0,
            )
            bind_context(stage=None)
            return RunResult(
                status=RunStatus.SUCCEEDED,
                outcome=RunOutcome.NOT_A_CV,
                message="Failed to recognize document as a valid CV: no standard CV sections found.",
            )
        log_step(
            "job_match.precheck_passed",
            run_id=run_id,
            actor="CODE_GATE",
            matched_sections=matched_secs,
            why=f"Valid CV structure confirmed (sections: {', '.join(matched_secs[:5])}) → unlock S2 LLM profile extraction",
        )

    # -------------------------------------------------------------
    # S2: Profile Extraction
    # -------------------------------------------------------------
    set_stage(
        "s2_profile",
        actor="LLM",
        why="Invoke extract-candidate-profile skill to parse unstructured CV into normalized CandidateProfile",
    )
    profile, outcome, p_warns = await extract_profile(
        cleaned_cv=cleaned_cv,
        budget=budget,
        user=user,
        options=options,
        parent_run_id=run_id,
    )
    for pw in p_warns:
        warnings.append({"code": pw.code, "message": pw.message})

    log_step(
        "job_match.profile_extracted",
        run_id=run_id,
        outcome=outcome.value if hasattr(outcome, "value") else str(outcome),
        experience_level=sanitize_text(str(getattr(profile, "experience_level", "") or ""), 40),
        target_roles=[
            sanitize_text(str(r), 60) for r in (getattr(profile, "target_roles", None) or [])[:8]
        ],
        role_titles=[
            sanitize_text(str(r.title), 60)
            for r in (getattr(profile, "roles", None) or [])[:6]
            if getattr(r, "title", None)
        ],
        skills=[
            sanitize_text(s if isinstance(s, str) else s.name, 50)
            for s in (getattr(profile, "skills", None) or [])[:25]
        ],
        skills_n=len(getattr(profile, "skills", None) or []),
        roles_n=len(getattr(profile, "roles", None) or []),
    )

    if outcome == RunOutcome.NOT_A_CV:
        log_step(
            "job_match.end",
            run_id=run_id,
            status=RunStatus.SUCCEEDED.value,
            outcome=RunOutcome.NOT_A_CV.value,
            ms=int((time.perf_counter() - pipeline_t0) * 1000),
            tokens_in=budget.usage.total_tokens,
            tokens_out=budget.usage.output_tokens,
            cost_usd=0.0,
        )
        bind_context(stage=None)
        return RunResult(
            status=RunStatus.SUCCEEDED,
            outcome=RunOutcome.NOT_A_CV,
            message="Failed to recognize document as a valid CV.",
            profile=profile.model_dump() if hasattr(profile, "model_dump") else profile,
        )

    if outcome == RunOutcome.INSUFFICIENT_PROFILE:
        log_step(
            "job_match.end",
            run_id=run_id,
            status=RunStatus.SUCCEEDED.value,
            outcome=RunOutcome.INSUFFICIENT_PROFILE.value,
            ms=int((time.perf_counter() - pipeline_t0) * 1000),
            tokens_in=budget.usage.total_tokens,
            tokens_out=budget.usage.output_tokens,
            cost_usd=0.0,
        )
        bind_context(stage=None)
        return RunResult(
            status=RunStatus.SUCCEEDED,
            outcome=RunOutcome.INSUFFICIENT_PROFILE,
            message="Candidate profile has fewer than 2 recognizable skills.",
            profile=profile.model_dump() if hasattr(profile, "model_dump") else profile,
            items=[],
        )

    # -------------------------------------------------------------
    # S3: Build Queries
    # -------------------------------------------------------------
    set_stage(
        "s3_build_queries",
        actor="CODE_GATE",
        why="Construct semantic dense queries (Q0 + per target role) & BM25 lexical OR-query from profile",
    )
    q0, queries, lexical = build_queries(profile)
    raw_criteria = (
        criteria.model_dump(exclude_none=True, mode="json")
        if hasattr(criteria, "model_dump")
        else getattr(criteria, "__dict__", {})
    )
    criteria_log = {
        str(k): (
            v.value
            if hasattr(v, "value")
            else float(v)
            if isinstance(v, Decimal)
            else sanitize_text(v, 80)
            if isinstance(v, str)
            else v
        )
        for k, v in raw_criteria.items()
        if v is not None and not str(k).startswith("_")
    }
    log_step(
        "job_match.queries_built",
        run_id=run_id,
        q0=sanitize_text(q0, 300),
        queries=[sanitize_text(q, 240) for q in (queries or [])[:10]],
        queries_n=len(queries or []),
        lexical=sanitize_text(lexical, 300),
        criteria=criteria_log,
    )

    # -------------------------------------------------------------
    # S4: Retrieval
    # -------------------------------------------------------------
    set_stage(
        "s4_retrieval",
        actor="CODE_GATE",
        why="Retrieve top candidate jobs via Hybrid RRF (pgvector + BM25) or Core RPC fallback",
    )

    if store is None:
        is_store_usable = False
    else:
        is_store_usable = store.is_usable() if hasattr(store, "is_usable") else True

    import os

    app_env = os.getenv("APP_ENV") or settings.APP_ENV
    ml_env = os.getenv("ML_ENABLED")
    is_ml = (ml_env.lower() != "false") if ml_env is not None else settings.ML_ENABLED

    # Check ML environment override
    if app_env != "test" and not is_ml:
        is_store_usable = False

    pool_rows: list[IndexRow] = []
    exhausted = False
    dense_queries_n = 0
    dense_hits_n = 0
    lex_hits_n = 0
    rpc_keywords: list[str] = []

    if is_store_usable:
        dense_queries = []
        if options.dense:
            try:
                embedder = get_embedder()
                dense_queries = await asyncio.to_thread(embedder.embed, queries)
            except Exception:
                dense_queries = []

        dense_lists, lex_hits = await store.hybrid_search(
            dense_queries=dense_queries,
            lexical=lexical,
            criteria=criteria,
            top=options.list_size,
        )
        dense_queries_n = len(dense_queries)
        dense_hits_n = sum(len(x) for x in dense_lists)
        lex_hits_n = len(lex_hits)
        exhausted = compute_exhausted(dense_lists, lex_hits, list_size=options.list_size)
        fused_hits = rrf_fuse(dense_lists + [lex_hits], k=60)
        top_hits = fused_hits[: options.pool_size]
        pool_rows = await store.get_rows([h.job_id for h in top_hits])
    else:
        # Fallback to core.project.search
        warnings.append(
            {
                "code": "INDEX_UNAVAILABLE",
                "message": "Search index is unavailable; falling back to core project search.",
            }
        )
        run_status = RunStatus.PARTIAL

        candidate_skill_names = [
            s if isinstance(s, str) else s.name for s in (profile.skills or [])
        ]
        rpc_keywords = [sanitize_text(s, 50) for s in candidate_skill_names[:5]]
        projects_map = {}
        for skill in candidate_skill_names[:5]:
            if core_rpc:
                reply = await core_rpc.call("core.project.search", {"keyword": skill})
                if reply.get("ok"):
                    paged = reply.get("data", {}).get("data", [])
                    for p in paged:
                        projects_map[p["id"]] = p

        for p in projects_map.values():
            s_rows = sanitize_project(p)
            for sr in s_rows:
                if criteria_matches(criteria, sr):
                    pool_rows.append(sr)
        exhausted = True
    state.exhausted = exhausted
    state.pool_job_ids = [r.job_id for r in pool_rows]

    # Group pool rows by project_id
    project_pool: dict[str, list[IndexRow]] = {}
    for r in pool_rows:
        project_pool.setdefault(r.project_id, []).append(r)

    retrieval_extra: dict[str, Any] = (
        {
            "dense_queries_n": dense_queries_n,
            "dense_hits_n": dense_hits_n,
            "lex_hits_n": lex_hits_n,
        }
        if is_store_usable
        else {"rpc_keywords": rpc_keywords}
    )
    retrieval_why = (
        f"PgJobIndex active → {dense_queries_n} pgvector HNSW queries + 1 GIN BM25 query → RRF(k=60) fused top {len(pool_rows)} jobs ({len(project_pool)} projects)"
        if is_store_usable
        else "PgJobIndex not attached → fallback to RabbitMQ core.project.search on top 5 skills"
    )
    log_step(
        "job_match.retrieved",
        run_id=run_id,
        actor="CODE_GATE",
        why=retrieval_why,
        retrieval_mode="hybrid_index" if is_store_usable else "core_rpc_fallback",
        pool_projects_n=len(project_pool),
        pool_jobs_n=len(pool_rows),
        exhausted=bool(exhausted),
        candidates=[
            {
                "project_id": r.project_id,
                "project_title": sanitize_text(r.project_title, 90),
                "job_id": r.job_id,
                "job_title": sanitize_text(r.job_title, 90),
                "salary_type": r.salary_type,
                "skills": [sanitize_text(str(sk), 40) for sk in (r.skills or [])[:6]],
            }
            for r in pool_rows[:12]
        ],
        **retrieval_extra,
    )

    # -------------------------------------------------------------
    # S5: Reranker setup
    # -------------------------------------------------------------
    set_stage(
        "s5_rerank",
        actor="LOCAL_ML",
        why="Load local cross-encoder reranker to score (Q0, job_doc) semantic relevance",
    )
    can_rerank = options.rerank
    reranker = None
    if can_rerank:
        try:
            reranker = get_reranker()
        except Exception:
            can_rerank = False
            warnings.append(
                {
                    "code": "RERANKER_UNAVAILABLE",
                    "message": "Reranker model is unavailable; using degraded rule-based scoring.",
                }
            )
            run_status = RunStatus.PARTIAL
    else:
        warnings.append(
            {
                "code": "RERANKER_UNAVAILABLE",
                "message": "Reranker is disabled; using degraded rule-based scoring.",
            }
        )
        run_status = RunStatus.PARTIAL

    # -------------------------------------------------------------
    # S5b: Skill matching & S5 batched reranking (run concurrently)
    # -------------------------------------------------------------
    set_stage(
        "s5b_skill_match",
        actor="LLM",
        why=f"Run parallel LLM skill matching ({len(project_pool)} projects) concurrently with CPU cross-encoder reranking ({len(pool_rows)} jobs)",
    )
    scored_projects: list[dict[str, Any]] = []
    all_pool_missing_skills: list[str] = []
    all_evaluated_jobs_for_log: list[dict[str, Any]] = []

    sm_sem = asyncio.Semaphore(max(settings.JOB_MATCH_LLM_CONCURRENCY, 6))

    async def _match_single_project(pid_item: str, rows: list[IndexRow]):
        async with sm_sem:
            job_skills_dict = {r.job_id: r.skills for r in rows}
            res, sm_w = await match_skills_for_project(
                project_id=pid_item,
                project_jobs=job_skills_dict,
                profile=profile,
                budget=budget,
                options=options,
                parent_run_id=run_id,
                project_title=rows[0].project_title if rows else "",
                job_titles=[r.job_title for r in rows],
            )
            return pid_item, res, sm_w

    async def _rerank_pool() -> dict[str, float | None]:
        if not (can_rerank and reranker and pool_rows):
            return {}
        pairs = [(q0, r.doc_text) for r in pool_rows]
        log_step(
            "job_match.rerank_started",
            run_id=run_id,
            actor="LOCAL_ML",
            model=settings.RERANKER_MODEL,
            pairs_n=len(pairs),
            why="Scoring (Q0, job_doc) pairs on CPU thread",
        )
        t_rr = time.perf_counter()

        def _score_all() -> list[float]:
            if hasattr(reranker, "score_batch"):
                return reranker.score_batch(pairs)
            return [reranker.score(q, d) for q, d in pairs]

        try:
            scores = await asyncio.to_thread(_score_all)
            rr_ms = int((time.perf_counter() - t_rr) * 1000)
            scored_pairs = list(zip(pool_rows, scores, strict=False))
            top_rerank = [
                {"job_title": sanitize_text(r.job_title, 80), "r": round(float(s), 3)}
                for r, s in sorted(scored_pairs, key=lambda x: float(x[1]), reverse=True)[:6]
            ]
            log_step(
                "job_match.rerank_completed",
                run_id=run_id,
                actor="LOCAL_ML",
                model=settings.RERANKER_MODEL,
                ms=rr_ms,
                pairs_n=len(pairs),
                top_rerank=top_rerank,
                why=f"Cross-encoder finished scoring {len(pairs)} pairs in {rr_ms}ms",
            )
            return {r.job_id: float(s) for r, s in scored_pairs}
        except Exception as exc:
            log_step(
                "job_match.fallback",
                run_id=run_id,
                actor="CODE_GATE",
                stage="s5_rerank",
                reason=type(exc).__name__,
                why="Cross-encoder scoring failed → degraded scoring formula without rerank",
            )
            return {}

    match_tasks = [_match_single_project(pid, p_rows) for pid, p_rows in project_pool.items()]
    if match_tasks:
        matched_results_list, rerank_scores = await asyncio.gather(
            asyncio.gather(*match_tasks),
            _rerank_pool(),
        )
    else:
        matched_results_list, rerank_scores = [], {}
    match_by_project = {pid_item: (res, sm_w) for pid_item, res, sm_w in matched_results_list}

    sm_fallback_n = 0
    sm_project_results: list[dict[str, Any]] = []
    for pid, p_rows in project_pool.items():
        m_res, sm_w = match_by_project[pid]
        is_fb = "SKILL_MATCH_FALLBACK" in (sm_w or [])
        if is_fb:
            sm_fallback_n += 1
        best_cov = -1.0
        best_row = p_rows[0]
        best_matched: list[str] = []
        best_missing: list[str] = []
        for r in p_rows:
            je = m_res.get(r.job_id, {})
            cov = float(je.get("coverage", 0.0))
            if cov > best_cov:
                best_cov = cov
                best_row = r
                best_matched = [
                    sanitize_text(m["name"] if isinstance(m, dict) else str(m), 40)
                    for m in (je.get("matched") or [])[:6]
                ]
                best_missing = [
                    sanitize_text(str(s), 40) for s in (je.get("missing") or [])[:6]
                ]
        sm_project_results.append(
            {
                "project_title": sanitize_text(p_rows[0].project_title, 80),
                "job_title": sanitize_text(best_row.job_title, 80),
                "coverage": round(max(0.0, best_cov), 3),
                "matched": best_matched,
                "missing": best_missing,
                "mode": "code_fallback" if is_fb else "llm",
            }
        )
    sm_project_results.sort(key=lambda item: item["coverage"], reverse=True)
    log_step(
        "job_match.skill_match_summary",
        run_id=run_id,
        actor="LLM",
        projects_n=len(project_pool),
        llm_ok_n=len(project_pool) - sm_fallback_n,
        fallback_n=sm_fallback_n,
        project_results=sm_project_results[:15],
        why=f"Completed semantic skill matching for {len(project_pool)} projects ({len(project_pool) - sm_fallback_n} LLM, {sm_fallback_n} fallback)",
    )

    for pid, p_rows in project_pool.items():
        match_result, sm_warns = match_by_project[pid]
        for sm_w in sm_warns:
            if not any(w["code"] == sm_w for w in warnings):
                warnings.append({"code": sm_w, "message": "Skill matching used code fallback."})

        evaluated_jobs = []
        p_title = p_rows[0].project_title

        for r in p_rows:
            j_eval = match_result.get(r.job_id, {})
            raw_matched = j_eval.get("matched", [])
            raw_missing = j_eval.get("missing", [])
            coverage = j_eval.get("coverage", 0.0)

            all_pool_missing_skills.extend(raw_missing)

            # Reranker score (precomputed in batch via asyncio.to_thread)
            r_score: float | None = rerank_scores.get(r.job_id)

            # Experience match (ADR-001 / design §6)
            profile_lvl = getattr(profile, "experience_level", None)
            project_lvl = getattr(r, "experience_level", None)
            e_score = compute_experience_score(profile_lvl, project_lvl)

            m_score, fits = compute_job_score(
                r=r_score,
                c=coverage,
                e=e_score,
                reranker_available=(can_rerank and r_score is not None),
            )

            # Format matchedSkills for API / tests
            formatted_matched = []
            for m in raw_matched:
                if isinstance(m, dict):
                    formatted_matched.append(
                        {
                            "name": m.get("name", ""),
                            "inferred": m.get("source") in ("inferred", "implied"),
                        }
                    )
                else:
                    formatted_matched.append({"name": str(m), "inferred": False})

            matched_names = [
                m["name"] if isinstance(m, dict) else str(m) for m in raw_matched
            ]
            use_rr = can_rerank and r_score is not None
            pct_val = int(round(m_score)) if m_score > 1 else int(round(m_score * 100))
            verdict_tag = "≥45% FIT" if fits else "<45% FILTERED"
            if use_rr:
                formula_detail = (
                    f"60%×{float(r_score):.3f} + 30%×{float(coverage):.3f} + 10%×{float(e_score):.2f} = {pct_val}% ({verdict_tag})"
                )
            else:
                formula_detail = (
                    f"(30%×{float(coverage):.3f} + 10%×{float(e_score):.2f})/0.40 = {pct_val}% ({verdict_tag})"
                )
            all_evaluated_jobs_for_log.append(
                {
                    "job_title": sanitize_text(r.job_title, 90),
                    "project_title": sanitize_text(p_title, 90),
                    "score": round(float(m_score), 3),
                    "fits": bool(fits),
                    "rerank": round(float(r_score), 3) if r_score is not None else None,
                    "coverage": round(float(coverage), 3),
                    "exp": round(float(e_score), 3),
                    "formula_detail": formula_detail,
                    "matched_skills": [sanitize_text(s, 40) for s in matched_names[:8]],
                    "missing_skills": [sanitize_text(str(s), 40) for s in raw_missing[:8]],
                }
            )

            evaluated_jobs.append(
                {
                    "job_id": r.job_id,
                    "jobId": r.job_id,
                    "title": r.job_title,
                    "salary_type": r.salary_type,
                    "salaryType": r.salary_type,
                    "budget_min": float(r.budget_min) if r.budget_min else None,
                    "budgetMin": float(r.budget_min) if r.budget_min else None,
                    "budget_max": float(r.budget_max) if r.budget_max else None,
                    "budgetMax": float(r.budget_max) if r.budget_max else None,
                    "match_score": m_score,
                    "matchScore": m_score,
                    "fits": fits,
                    "matched_skills": matched_names,
                    "matchedSkills": formatted_matched,
                    "missing_skills": raw_missing,
                    "missingSkills": raw_missing,
                    "requirements": r.requirements or [],
                    "summary": f"Job fit score: {m_score}.",
                    "assessment": "llm",
                }
            )

        proj_score, fitting_jobs = compute_project_scores(evaluated_jobs)
        if fitting_jobs:
            scored_projects.append(
                {
                    "project_id": pid,
                    "projectId": pid,
                    "project_title": p_title,
                    "projectTitle": p_title,
                    "match_score": proj_score,
                    "matchScore": proj_score,
                    "jobs": fitting_jobs,
                    "has_fits": True,
                }
            )

    # -------------------------------------------------------------
    # S6: Check for fitting projects
    # -------------------------------------------------------------
    set_stage(
        "s6_scoring",
        actor="CODE_GATE",
        why="Apply deterministic weighted formula S = 0.60*r + 0.30*c + 0.10*e and filter threshold S >= 0.45",
    )
    all_evaluated_jobs_for_log.sort(key=lambda item: item["score"], reverse=True)
    fitting_for_log = [j for j in all_evaluated_jobs_for_log if j["fits"]][:8]
    filtered_for_log = [j for j in all_evaluated_jobs_for_log if not j["fits"]][:3]
    ranked_jobs_for_log = fitting_for_log + filtered_for_log
    scoring_formula = (
        "S = 0.60*r + 0.30*c + 0.10*e (fit >= 45%)"
        if can_rerank and rerank_scores
        else "S = (0.30*c + 0.10*e)/0.40 (degraded, fit >= 45%)"
    )
    log_step(
        "job_match.scored",
        run_id=run_id,
        actor="CODE_GATE",
        why=f"Evaluated {len(all_evaluated_jobs_for_log)} jobs deterministically → {len(scored_projects)} projects pass threshold ≥ 45%",
        formula=scoring_formula,
        evaluated_jobs_n=len(all_evaluated_jobs_for_log),
        fitting_projects_n=len(scored_projects),
        ranked_jobs=ranked_jobs_for_log,
    )
    fitting_projects = scored_projects
    state.fitting_projects_count = len(fitting_projects)
    if not fitting_projects:
        # NO_MATCH outcome
        from collections import Counter

        counter = Counter(all_pool_missing_skills)
        top_missing = [s for s, _ in counter.most_common(5)]
        tokens_in = budget.usage.input_tokens
        tokens_out = budget.usage.output_tokens
        state.tokens_in = tokens_in
        state.tokens_out = tokens_out
        cost_info = calculate_token_cost(
            settings.GLM_MODEL,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
        cost_usd = cost_info.get("cost_usd", 0.0)
        state.cost_usd = cost_usd
        log_step(
            "job_match.end",
            run_id=run_id,
            status=RunStatus.SUCCEEDED.value,
            outcome=RunOutcome.NO_MATCH.value,
            ms=int((time.perf_counter() - pipeline_t0) * 1000),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost_usd,
        )
        bind_context(stage=None)
        return RunResult(
            status=RunStatus.SUCCEEDED,
            outcome=RunOutcome.NO_MATCH,
            message="No suitable projects matched the candidate profile.",
            top_missing_skills=top_missing,
            items=[],
        )

    # -------------------------------------------------------------
    # S7: Search Agent (AC-15, AC-16)
    # -------------------------------------------------------------
    target_k = min(10, options.list_size) if options.list_size else 10
    if options.search_agent and len(fitting_projects) < target_k and not state.exhausted:
        set_stage(
            "s7_search_agent",
            actor="LLM",
            why=f"Only {len(fitting_projects)}/{target_k} fitting projects found and index not exhausted → expand search",
        )
        called, stop_reason = await maybe_search_more(
            state=state,
            budget=budget,
            options=options,
            goal=target_k,
            user=user,
            parent_run_id=run_id,
        )
        if stop_reason and stop_reason != StopReason.GOAL_REACHED:
            run_status = RunStatus.PARTIAL
            state.stop_reason = (
                stop_reason.value if hasattr(stop_reason, "value") else str(stop_reason)
            )
            if not any(w["code"] == "SEARCH_STOPPED_EARLY" for w in warnings):
                warnings.append(
                    {
                        "code": "SEARCH_STOPPED_EARLY",
                        "message": f"Search agent stopped early: {state.stop_reason}.",
                    }
                )
    else:
        log_step(
            "job_match.stage_skipped",
            run_id=run_id,
            actor="CODE_GATE",
            skipped_stage="s7_search_agent",
            why=f"Skipped query expansion: {len(fitting_projects)} fitting projects vs target {target_k} (exhausted={state.exhausted})",
        )

    # Sort descending by matchScore and cut to target_k (only fitting projects)
    fitting_projects.sort(key=lambda p: p["matchScore"], reverse=True)
    shortlisted = fitting_projects[:target_k]

    # -------------------------------------------------------------
    # S8: Freshness check against core
    # -------------------------------------------------------------
    set_stage(
        "s8_freshness",
        actor="CODE_GATE",
        why=f"Verify via Core RPC that top {len(shortlisted)} projects are still OPEN & RECRUITING",
    )
    verified_shortlisted = shortlisted
    if core_rpc:
        v_items, f_warns, is_partial = await check_projects_freshness(
            shortlisted=shortlisted,
            rpc=core_rpc,
            limit=target_k,
            all_candidates=fitting_projects,
        )
        verified_shortlisted = v_items
        for fw in f_warns:
            if not any(w["code"] == fw for w in warnings):
                warnings.append(
                    {
                        "code": fw,
                        "message": "Some projects could not be verified with core service.",
                    }
                )
        if is_partial:
            run_status = RunStatus.PARTIAL

    open_ids = {
        v.get("projectId") or v.get("project_id")
        for v in verified_shortlisted
    }
    log_step(
        "job_match.freshness_checked",
        run_id=run_id,
        checked_n=len(shortlisted),
        open_n=len(verified_shortlisted),
        open_projects=[
            sanitize_text(str(p.get("projectTitle") or p.get("project_title", "")), 90)
            for p in verified_shortlisted[:10]
        ],
        dropped_projects=[
            sanitize_text(str(p.get("projectTitle") or p.get("project_title", "")), 90)
            for p in shortlisted
            if (p.get("projectId") or p.get("project_id")) not in open_ids
        ],
    )

    # Check criteria.hours_per_day warning HOURS_UNKNOWN (AC-11)
    if criteria.hours_per_day is not None:
        has_unknown_hours = False
        for p in verified_shortlisted:
            pid = p.get("project_id") or p.get("projectId")
            p_rows = project_pool.get(pid, [])
            if any(r.hours_per_day is None for r in p_rows):
                has_unknown_hours = True
                break
        if has_unknown_hours and not any(w["code"] == "HOURS_UNKNOWN" for w in warnings):
            warnings.append(
                {
                    "code": "HOURS_UNKNOWN",
                    "message": "Hours-per-day filter set, but some matched projects have unknown hours.",
                }
            )

    # -------------------------------------------------------------
    # S9: Fit Assessment
    # -------------------------------------------------------------
    set_stage(
        "s9_assessment",
        actor="LLM",
        why=f"Invoke assess-job-fit skill on {len(verified_shortlisted)} verified projects to check requirements & write grounded Vietnamese feedback",
    )
    assessed_projects = verified_shortlisted
    if verified_shortlisted:
        a_projects, a_warns = await assess_shortlisted_projects(
            shortlisted=verified_shortlisted,
            profile=profile,
            lang=lang,
            parent_run_id=run_id,
        )
        assessed_projects = a_projects
        for aw in a_warns:
            if not any(w["code"] == aw for w in warnings):
                warnings.append({"code": aw, "message": "Fit assessment used fallback logic."})

        asmt_llm_ok = 0
        asmt_fallback = 0
        asmt_summaries: list[dict[str, Any]] = []
        for p in assessed_projects:
            p_jobs = p.get("jobs", [])
            p_title = sanitize_text(str(p.get("projectTitle") or p.get("project_title") or ""), 80)
            used_rules = any(j.get("assessment") == "rules" for j in p_jobs)
            if used_rules:
                asmt_fallback += 1
            else:
                asmt_llm_ok += 1
            for j in p_jobs:
                if len(asmt_summaries) >= 10:
                    break
                asmt_summaries.append(
                    {
                        "project_title": p_title,
                        "job_title": sanitize_text(str(j.get("title", "")), 80),
                        "mode": str(j.get("assessment", "llm")),
                        "summary": sanitize_text(str(j.get("summary", "")), 180),
                    }
                )
        log_step(
            "job_match.assessment_summary",
            run_id=run_id,
            actor="LLM",
            projects_n=len(assessed_projects),
            llm_ok_n=asmt_llm_ok,
            fallback_n=asmt_fallback,
            assessments=asmt_summaries,
            why=f"Completed requirement checks & fit explanations for {len(assessed_projects)} projects ({asmt_llm_ok} LLM, {asmt_fallback} fallback)",
        )

    # -------------------------------------------------------------
    # S10: Finalization & formatting
    # -------------------------------------------------------------
    set_stage(
        "s10_finalize",
        actor="CODE_GATE",
        why="Assemble final Markdown directly from verified Python structs so LLM cannot alter scores or salaries",
    )
    final_items: list[dict[str, Any]] = []

    for rank, p in enumerate(assessed_projects[:target_k], start=1):
        formatted_jobs = []
        for j in p.get("jobs", []):
            raw_req_checks = j.get("requirement_checks") or []
            req_checks = []
            for rc in raw_req_checks:
                req_checks.append(
                    {
                        "text": rc.get("text", ""),
                        "status": rc.get("status", "unclear"),
                        "note": rc.get("note", ""),
                    }
                )
            asmt_mode = j.get("assessment", "llm" if req_checks else "rules")
            formatted_jobs.append(
                {
                    "jobId": j.get("job_id") or j.get("jobId"),
                    "title": j.get("title", ""),
                    "salaryType": j.get("salary_type") or j.get("salaryType"),
                    "budgetMin": j.get("budget_min") or j.get("budgetMin"),
                    "budgetMax": j.get("budget_max") or j.get("budgetMax"),
                    "matchScore": j.get("match_score") or j.get("matchScore", 0),
                    "matchedSkills": j.get("matchedSkills") or j.get("matched_skills", []),
                    "missingSkills": j.get("missingSkills") or j.get("missing_skills", []),
                    "requirements": req_checks,
                    "summary": j.get("summary", ""),
                    "assessment": asmt_mode,
                }
            )

        final_items.append(
            {
                "rank": rank,
                "projectId": p.get("project_id") or p.get("projectId"),
                "projectTitle": p.get("project_title") or p.get("projectTitle", ""),
                "matchScore": p.get("match_score") or p.get("matchScore", 0),
                "verified": p.get("verified", True),
                "jobs": formatted_jobs,
            }
        )

    # Validator V3: drop jobs and projects that fail criteria
    final_items = validate_v3_criteria(final_items, criteria)

    # Re-number ranks to guarantee contiguous 1..n with no gaps
    for rank, it in enumerate(final_items, start=1):
        it["rank"] = rank

    # Update state
    tokens_in = budget.usage.input_tokens
    tokens_out = budget.usage.output_tokens
    state.tokens_in = tokens_in
    state.tokens_out = tokens_out
    cost_info = calculate_token_cost(
        settings.GLM_MODEL,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )
    cost_usd = cost_info.get("cost_usd", 0.0)
    state.cost_usd = cost_usd

    log_step(
        "job_match.end",
        run_id=run_id,
        status=run_status.value,
        outcome=RunOutcome.OK.value,
        ranked_n=len(final_items),
        ms=int((time.perf_counter() - pipeline_t0) * 1000),
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
    )
    bind_context(stage=None)

    from app.agents.subagent import get_skill_registry

    registry = get_skill_registry()
    skill_versions: dict[str, str] = {}
    for sk in ["extract-candidate-profile", "match-skills", "assess-job-fit", "plan-job-search"]:
        meta = registry.get(sk)
        if meta and meta.skill_version:
            skill_versions[sk] = meta.skill_version

    from collections import Counter

    counter = Counter(all_pool_missing_skills)
    top_missing = [s for s, _ in counter.most_common(5)]

    return RunResult(
        status=run_status,
        outcome=RunOutcome.OK,
        warnings=[JobMatchWarning(code=w["code"], message=w["message"]) for w in warnings],
        items=final_items,
        top_missing_skills=top_missing,
        profile=profile.model_dump() if hasattr(profile, "model_dump") else profile,
        skill_versions=skill_versions,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cost_usd=cost_usd,
    )


run = run_pipeline
