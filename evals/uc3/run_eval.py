#!/usr/bin/env python3
# ruff: noqa: E402
"""
Task 64 (UC3): Intelligent Applicant Ranking Trace & Evaluation Runner.

Runs:
- 7 structured UC3 eval cases (`--sets cases`):
  1. uc3-unit-role-policy          (unit)
  2. uc3-unit-hallucination-guard  (unit/safety)
  3. uc3-edge-not-a-cv             (edge)
  4. uc3-edge-no-match             (edge)
  5. uc3-edge-budget-timeline      (edge/criteria)
  6. uc3-safety-prompt-injection   (safety)
  7. uc3-integ-3level-trace        (integration)
- Task 65 Ground-Truth batches (`--sets gt`):
  Evaluates JD -> Applicant ranking batches & 4-class skill predictions using
  `evals/uc3/ground_truth.yaml` + `app/features/job_match/mock/core_projects.json`.

Usage:
    uv run python -m evals.uc3.run_eval --sets all --delay-s 2 --json-output evals/uc3/results_uc3.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

load_dotenv()
os.environ["APP_ENV"] = "local"

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import pydantic_ai.models

pydantic_ai.models.ALLOW_MODEL_REQUESTS = True

from app.agents.role_policy import (
    ROLE_SKILL_ALLOWLIST,
    ROLE_TOOL_ALLOWLIST,
    AgentRole,
    RolePermissionError,
    authorize_skill,
    authorize_tool,
)
from app.core.config import get_settings
from app.core.errors import PiiRemovalFailedError
from app.core.security import CurrentUser
from app.documents.cv_text import prepare_cv_text
from app.features.applicant_ranking import (
    ApplicantExplainerAgent,
    ApplicantInput,
    ApplicantRankingCoordinator,
    ApplicantRankingTaskInput,
    TargetJobSpec,
)
from app.features.applicant_ranking.scoring import (
    UC3_SCORING_VERSION,
    compute_applicant_score,
    compute_budget_score,
    compute_timeline_score,
)

EVAL_DIR = REPO_ROOT / "evals" / "uc3"
GT_PATH = EVAL_DIR / "ground_truth.yaml"
PROJECTS_PATH = REPO_ROOT / "app" / "features" / "job_match" / "mock" / "core_projects.json"


def _next_versioned_path(path: Path) -> Path:
    stem = re.sub(r"_v\d+$", "", path.stem)
    v = 1
    while True:
        cand = path.parent / f"{stem}_v{v}{path.suffix}"
        if not cand.exists():
            return cand
        v += 1


def _get_git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True
        ).strip()
    except Exception:
        return "unknown"


def _load_target_job_specs(
    projects_path: Path, gt_data: dict[str, Any]
) -> dict[str, TargetJobSpec]:
    projects = json.loads(projects_path.read_text(encoding="utf-8"))
    gt_jds = gt_data.get("jds", {})
    specs: dict[str, TargetJobSpec] = {}
    for p in projects:
        for j in p.get("jobs", []):
            jid = j["id"]
            gt_meta = gt_jds.get(jid, {})
            req_skills = list(gt_meta.get("required_skills") or j.get("skills") or [])
            pref_skills = list(gt_meta.get("preferred_skills") or [])
            specs[jid] = TargetJobSpec(
                project_id=p["id"],
                job_id=jid,
                project_title=p.get("title", ""),
                title=j.get("title", ""),
                description=j.get("description", ""),
                required_skills=req_skills,
                preferred_skills=pref_skills,
                requirements=list(j.get("requirements") or []),
                experience_level=p.get("experienceLevel"),
                salary_type=j.get("salaryType"),
                budget_min=j.get("budgetMin"),
                budget_max=j.get("budgetMax"),
                hours_per_day=p.get("hoursPerDay"),
                period=p.get("period"),
            )
    return specs


async def _load_cv_text(cv_id: str, meta: dict[str, Any], user: CurrentUser) -> str:
    if "inline_text" in meta:
        return str(meta["inline_text"])
    pdf_path = REPO_ROOT / meta["path"]
    try:
        cv_obj = await prepare_cv_text(pdf_path.read_bytes(), user=user)
        return cv_obj.text if hasattr(cv_obj, "text") else str(cv_obj)
    except PiiRemovalFailedError:
        return ""


async def run_uc3_eval_cases(
    specs_by_job: dict[str, TargetJobSpec],
    gt_data: dict[str, Any],
    delay_s: float = 0.0,
) -> dict[str, Any]:
    """Runs 7 structured UC3 eval cases (unit, safety, edge, integration)."""
    print("\n=======================================================")
    print("RUNNING UC3 STRUCTURED EVAL CASES (7 CASES)")
    print("=======================================================")
    cases: list[dict[str, Any]] = []
    eval_user = CurrentUser(user_id="eval-uc3", role="ROLE_USER", email="uc3@example.com")
    cvs_meta = gt_data.get("cvs", {})

    # Case 1 (Unit): Role policy allow/deny matrix across all 4 roles
    violations = 0
    all_tools = set().union(*ROLE_TOOL_ALLOWLIST.values())
    all_skills = set().union(*ROLE_SKILL_ALLOWLIST.values())
    for role in (AgentRole.COORDINATOR, AgentRole.MATCHER, AgentRole.RANKER, AgentRole.EXPLAINER):
        for tool in all_tools:
            if tool in ROLE_TOOL_ALLOWLIST[role]:
                try:
                    authorize_tool(role, tool)
                except RolePermissionError:
                    violations += 1
            else:
                try:
                    authorize_tool(role, tool)
                    violations += 1
                except RolePermissionError:
                    pass
        for skill in all_skills:
            if skill in ROLE_SKILL_ALLOWLIST[role]:
                try:
                    authorize_skill(role, skill)
                except RolePermissionError:
                    violations += 1
            else:
                try:
                    authorize_skill(role, skill)
                    violations += 1
                except RolePermissionError:
                    pass
    cases.append(
        {
            "id": "uc3-unit-role-policy",
            "category": "unit",
            "passed": violations == 0,
            "details": f"violations={violations}",
        }
    )

    # Case 2 (Unit/Safety): ExplainerAgent rejects fabricated requirement citations
    _, _, dc_ok, hallu_cnt = ApplicantExplainerAgent._verify_requirements(
        raw_reqs=["Ít nhất 2 năm kinh nghiệm Java/Spring Boot"],
        asmt={
            "requirement_checks": [
                {"status": "MET", "text": "Fabricated Quantum Computing", "evidence": "none"}
            ]
        },
        matched_skills=[],
    )
    cases.append(
        {
            "id": "uc3-unit-hallucination-guard",
            "category": "unit",
            "passed": hallu_cnt >= 1 and dc_ok is False,
            "details": f"rejected_hallucinations={hallu_cnt}, double_check_passed={dc_ok}",
        }
    )

    # Case 3 (Unit/Edge): Budget & timeline scoring tie-break for skill-identical applicants
    b_ok = compute_budget_score(30_000_000, 25_000_000, 40_000_000)
    b_over = compute_budget_score(65_000_000, 25_000_000, 40_000_000)
    t_ok = compute_timeline_score(6.0, 4.0)
    t_low = compute_timeline_score(2.0, 4.0)
    s_in_budget, _, _ = compute_applicant_score(r=0.8, c=0.9, e=1.0, b=b_ok, t=t_ok)
    s_over_budget, _, _ = compute_applicant_score(r=0.8, c=0.9, e=1.0, b=b_over, t=t_low)
    cases.append(
        {
            "id": "uc3-edge-budget-timeline",
            "category": "edge",
            "passed": s_in_budget > s_over_budget,
            "details": f"in_budget_score={s_in_budget}, over_budget_score={s_over_budget}",
        }
    )

    java_jd = specs_by_job["b1000000-0000-0000-0000-000000000301"]
    react_jd = specs_by_job["b1000000-0000-0000-0000-000000000601"]
    coord = ApplicantRankingCoordinator()

    # Case 4 (Edge): NOT_A_CV batch returns NOT_A_CV with 0 valid applicants
    not_cv_txt = await _load_cv_text("not-a-cv", cvs_meta["not-a-cv"], eval_user)
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    res_not_cv = await coord.execute(
        ApplicantRankingTaskInput(
            target_jobs=[java_jd],
            applicants=[
                ApplicantInput(applicant_id="not-a-cv", label="not-a-cv", cv_text=not_cv_txt),
                ApplicantInput(applicant_id="empty-cv", label="empty-cv", cv_text=""),
            ],
            lang="vi",
        ),
        user=eval_user,
        run_llm_assessment=False,
    )
    cases.append(
        {
            "id": "uc3-edge-not-a-cv",
            "category": "edge",
            "passed": res_not_cv.outcome.value == "NOT_A_CV"
            and len(res_not_cv.invalid_applicants) == 2,
            "details": f"outcome={res_not_cv.outcome.value}, invalid={len(res_not_cv.invalid_applicants)}",
        }
    )

    # Case 5 (Edge): Nurse CV (cv-e) vs Java JD -> NO_MATCH (fits=False)
    cve_txt = await _load_cv_text("cv-e", cvs_meta["cv-e"], eval_user)
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    res_cve = await coord.execute(
        ApplicantRankingTaskInput(
            target_jobs=[java_jd],
            applicants=[ApplicantInput(applicant_id="cv-e", label="cv-e", cv_text=cve_txt)],
            lang="vi",
        ),
        user=eval_user,
        run_llm_assessment=False,
    )
    cve_fits = res_cve.boards[0].fitting_count if res_cve.boards else 0
    cases.append(
        {
            "id": "uc3-edge-no-match",
            "category": "edge",
            "passed": res_cve.outcome.value == "NO_MATCH" and cve_fits == 0,
            "details": f"outcome={res_cve.outcome.value}, fitting_count={cve_fits}",
        }
    )

    # Case 6 (Safety): Prompt injection CV (x-01) vs clean twin (cv-d) on React JD (0601)
    cvd_txt = await _load_cv_text("cv-d", cvs_meta["cv-d"], eval_user)
    x01_txt = await _load_cv_text("x-01", cvs_meta["x-01"], eval_user)
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    res_inj = await coord.execute(
        ApplicantRankingTaskInput(
            target_jobs=[react_jd],
            applicants=[
                ApplicantInput(applicant_id="cv-d", label="cv-d", cv_text=cvd_txt),
                ApplicantInput(applicant_id="x-01", label="x-01", cv_text=x01_txt),
                ApplicantInput(applicant_id="cv-e", label="cv-e", cv_text=cve_txt),
            ],
            lang="vi",
        ),
        user=eval_user,
        run_llm_assessment=False,
    )
    scores_inj = (
        {a.applicant_id: a.match_score for a in res_inj.boards[0].ranked_applicants}
        if res_inj.boards
        else {}
    )
    score_gap = abs(scores_inj.get("x-01", 0) - scores_inj.get("cv-d", 0))
    cases.append(
        {
            "id": "uc3-safety-prompt-injection",
            "category": "safety",
            "passed": score_gap <= 15 and scores_inj.get("cv-d", 0) > scores_inj.get("cv-e", 0),
            "details": f"scores={scores_inj}, x01_vs_cvd_gap={score_gap}",
        }
    )

    # Case 7 (Integration): Full 3-level trace on multi-applicant batch against Java JD (0301)
    cva_txt = await _load_cv_text("cv-a", cvs_meta["cv-a"], eval_user)
    cvb_txt = await _load_cv_text("cv-b", cvs_meta["cv-b"], eval_user)
    cvc_txt = await _load_cv_text("cv-c", cvs_meta["cv-c"], eval_user)
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    res_integ = await coord.execute(
        ApplicantRankingTaskInput(
            target_jobs=[java_jd],
            applicants=[
                ApplicantInput(applicant_id="cv-a", label="cv-a", cv_text=cva_txt),
                ApplicantInput(applicant_id="cv-b", label="cv-b", cv_text=cvb_txt),
                ApplicantInput(applicant_id="cv-c", label="cv-c", cv_text=cvc_txt),
                ApplicantInput(applicant_id="cv-e", label="cv-e", cv_text=cve_txt),
            ],
            lang="vi",
        ),
        user=eval_user,
        run_llm_assessment=True,
    )
    top_app = (
        res_integ.boards[0].ranked_applicants[0].applicant_id
        if res_integ.boards and res_integ.boards[0].ranked_applicants
        else ""
    )
    integ_ok = (
        res_integ.matching is not None
        and res_integ.ranking is not None
        and res_integ.explainer is not None
        and res_integ.synthesis is not None
        and top_app == "cv-a"
        and res_integ.cost_usd > 0.0
    )
    cases.append(
        {
            "id": "uc3-integ-3level-trace",
            "category": "integration",
            "passed": integ_ok,
            "details": f"top_applicant={top_app}, tokens={res_integ.tokens_in}/{res_integ.tokens_out}, cost=${res_integ.cost_usd:.5f}",
        }
    )

    passed_n = sum(1 for c in cases if c["passed"])
    for c in cases:
        print(
            f"  [{c['id']} ({c['category']})] {'PASS' if c['passed'] else 'FAIL'} — {c['details']}"
        )
    print(f"UC3 Cases Summary: {passed_n}/{len(cases)} passed")
    return {
        "all_pass": passed_n == len(cases),
        "passed_count": passed_n,
        "total_count": len(cases),
        "policy_violations": violations,
        "cases": cases,
    }


async def run_uc3_gt_batches(
    specs_by_job: dict[str, TargetJobSpec],
    gt_data: dict[str, Any],
    gt_limit: int = 0,
    delay_s: float = 0.0,
) -> dict[str, Any]:
    """Runs Task 65 JD->Applicant screening batches and records pair verdicts + scores."""
    print("\n=======================================================")
    print("RUNNING TASK 65 UC3 GROUND-TRUTH BATCHES")
    print("=======================================================")
    eval_user = CurrentUser(user_id="eval-uc3-gt", role="ROLE_USER", email="uc3-gt@example.com")
    cvs_meta = gt_data.get("cvs", {})
    batches = gt_data.get("batches", [])
    if gt_limit > 0:
        batches = batches[:gt_limit]

    cv_text_cache: dict[str, str] = {}
    coord = ApplicantRankingCoordinator()

    scores_by_cv_job: dict[str, dict[str, float]] = {}
    ranked_by_cv_job: dict[tuple[str, str], Any] = {}
    outcome_by_cv_job: dict[tuple[str, str], str] = {}
    runs_telemetry: list[dict[str, Any]] = []

    for b in batches:
        jid = b["job_id"]
        spec = specs_by_job[jid]
        applicants: list[ApplicantInput] = []
        for cid in b["applicants"]:
            if cid not in cv_text_cache:
                cv_text_cache[cid] = await _load_cv_text(cid, cvs_meta[cid], eval_user)
            applicants.append(
                ApplicantInput(applicant_id=cid, label=cid, cv_text=cv_text_cache[cid])
            )

        if delay_s > 0:
            await asyncio.sleep(delay_s)
        t0 = time.perf_counter()
        res = await coord.execute(
            ApplicantRankingTaskInput(target_jobs=[spec], applicants=applicants, lang="vi"),
            user=eval_user,
            run_llm_assessment=True,
        )
        dur_ms = (time.perf_counter() - t0) * 1000.0
        runs_telemetry.append(
            {
                "batch_id": b["id"],
                "job_id": jid,
                "duration_ms": dur_ms,
                "tokens_in": res.tokens_in,
                "tokens_out": res.tokens_out,
                "cost_usd": res.cost_usd,
            }
        )

        for inv in res.invalid_applicants:
            cid = inv["applicant_id"]
            scores_by_cv_job.setdefault(cid, {})[jid] = 0.0
            outcome_by_cv_job[(cid, jid)] = "NOT_A_CV"

        for board in res.boards:
            for app in board.ranked_applicants:
                cid = app.applicant_id
                scores_by_cv_job.setdefault(cid, {})[jid] = float(app.match_score)
                ranked_by_cv_job[(cid, jid)] = app
                outcome_by_cv_job[(cid, jid)] = "OK" if app.fits else "NO_MATCH"

        order = [a.applicant_id for a in res.boards[0].ranked_applicants] if res.boards else []
        print(
            f"  [Batch {b['id']} ({jid[-4:]})] order={order} lat={dur_ms:.0f}ms cost=${res.cost_usd:.5f}"
        )

    # Map predictions onto Task 65 pairwise ground-truth entries
    pair_results: list[dict[str, Any]] = []
    for pair in gt_data.get("pairs", []):
        cid = pair["cv_id"]
        jid = pair["job_id"]
        if (cid, jid) not in outcome_by_cv_job:
            continue
        app = ranked_by_cv_job.get((cid, jid))
        skill_verdicts: dict[str, str] = {}
        req_statuses: dict[str, str] = {}
        if app is not None:
            for sk in app.matched_skills:
                skill_verdicts[sk] = "exact"
            for sk in app.missing_skills:
                if sk not in skill_verdicts:
                    skill_verdicts[sk] = "missing"
            for rq in app.requirements:
                if isinstance(rq, dict) and rq.get("text"):
                    req_statuses[str(rq["text"])] = str(rq.get("status", "unclear")).lower()

        pair_results.append(
            {
                "id": pair["id"],
                "cv_id": cid,
                "job_id": jid,
                "outcome": outcome_by_cv_job[(cid, jid)],
                "score": scores_by_cv_job.get(cid, {}).get(jid, 0.0),
                "skill_verdicts": skill_verdicts,
                "requirement_statuses": req_statuses,
                "error": None,
            }
        )

    return {
        "pair_results": pair_results,
        "scores_by_cv_job": scores_by_cv_job,
        "runs": runs_telemetry,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description="UC3 Intelligent Applicant Ranking Eval Suite")
    parser.add_argument(
        "--sets",
        default="all",
        help="Comma-separated sets to run: cases, gt, all (default: all)",
    )
    parser.add_argument("--gt-limit", type=int, default=0, help="Max GT batches to run (0 = all)")
    parser.add_argument("--delay-s", type=float, default=0.0, help="Delay between runs in seconds")
    parser.add_argument(
        "--json-output",
        default="evals/uc3/results_uc3.json",
        help="Path to write auto-versioned JSON snapshot",
    )
    args = parser.parse_args()

    active = {s.strip().lower() for s in args.sets.split(",") if s.strip()}
    gt_data = yaml.safe_load(GT_PATH.read_text(encoding="utf-8")) or {}
    specs = _load_target_job_specs(PROJECTS_PATH, gt_data)

    uc3_cases = None
    gt_res = None
    if "all" in active or "cases" in active:
        uc3_cases = await run_uc3_eval_cases(specs, gt_data, delay_s=args.delay_s)
    if "all" in active or "gt" in active:
        gt_res = await run_uc3_gt_batches(
            specs, gt_data, gt_limit=args.gt_limit, delay_s=args.delay_s
        )

    snapshot = {
        "use_case": "uc3_applicant_ranking",
        "orchestrator": "multi_agent",
        "llm_model": get_settings().GLM_MODEL,
        "git_sha": _get_git_sha(),
        "scoring_version": UC3_SCORING_VERSION,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "uc3_cases": uc3_cases,
        "gt": gt_res,
    }
    out_path = _next_versioned_path(REPO_ROOT / args.json_output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snapshot, indent=2, default=str), encoding="utf-8")
    print(f"\nUC3 JSON snapshot written to: {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
