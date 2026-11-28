#!/usr/bin/env python3
"""
Task 66: Automated Evaluator, Failure/Regression Analyzer & Markdown Report Exporter.

Consumes Task 64 JSON snapshot(s) (`--input`, optional `--baseline`), Task 65 ground-truth
overlay (`evals/uc4/ground_truth.yaml`), and existing human-verified relevance labels
(`evals/uc4/labels.yaml` — never invents grades; skips & reports unlabeled CVs/JDs).

Usage:
    uv run python -m evals.uc4.evaluator \
        --input evals/uc4/results_multi_agent.json \
        --baseline evals/uc4/results_pipeline.json \
        --output evals/uc4/report_comparison.md
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from app.core.pricing import USD_TO_VND_EXCHANGE_RATE

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = REPO_ROOT / "evals" / "uc4"
DEFAULT_GT_PATH = EVAL_DIR / "ground_truth.yaml"
DEFAULT_LABELS_PATH = EVAL_DIR / "labels.yaml"
DEFAULT_PROJECTS_PATH = REPO_ROOT / "app" / "features" / "job_match" / "mock" / "core_projects.json"

FOUR_CLASS_LABELS: tuple[str, ...] = ("Matched", "Partial", "Missing", "Uncertain")

DEFAULT_REGRESSION_TOLERANCES: dict[str, float] = {
    "macro_f1_drop": 0.03,
    "ndcg_drop": 0.03,
    "pairwise_drop": 0.05,
    "latency_p95_pct_increase": 0.25,
    "cost_pct_increase": 0.25,
}


# =====================================================================
# 1. VERDICT MAPPING (OPTION A — EVALUATOR-SIDE 4-CLASS MAPPING)
# =====================================================================
def map_verdict_to_4class(
    skill_verdict: str | None,
    req_status: str | None = None,
) -> str:
    """Maps production skill/requirement verdicts to the 4 ground-truth classes.

    Option A (zero production schema churn):
    - exact / equivalent / matched -> Matched
    - inferred / implied / partial -> Partial
    - missing / None -> Uncertain if req_status is unclear, else Missing
    - uncertain / unclear -> Uncertain
    """
    v = (skill_verdict or "").strip().lower()
    r = (req_status or "").strip().lower()

    if v in ("exact", "equivalent", "matched"):
        return "Matched"
    if v in ("inferred", "implied", "partial"):
        return "Partial"
    if v in ("uncertain", "unclear"):
        return "Uncertain"
    if r == "unclear":
        return "Uncertain"
    return "Missing"


# =====================================================================
# 2. CLASSIFICATION METRICS (4-CLASS ACCURACY, F1, CONFUSION MATRIX)
# =====================================================================
def compute_classification_metrics(
    y_true: list[str],
    y_pred: list[str],
    labels: tuple[str, ...] = FOUR_CLASS_LABELS,
) -> dict[str, Any]:
    """Computes accuracy, per-class Precision/Recall/F1, Macro/Weighted F1, and 4x4 confusion matrix."""
    if len(y_true) != len(y_pred):
        raise ValueError(f"y_true ({len(y_true)}) and y_pred ({len(y_pred)}) must have same length")

    confusion: dict[str, dict[str, int]] = {t: {p: 0 for p in labels} for t in labels}
    total = len(y_true)
    correct = 0

    for t, p in zip(y_true, y_pred):
        if t == p:
            correct += 1
        if t in confusion and p in confusion[t]:
            confusion[t][p] += 1

    per_class: dict[str, dict[str, float | int]] = {}
    f1_values_present: list[float] = []
    weighted_f1_sum = 0.0

    for lbl in labels:
        tp = confusion[lbl][lbl]
        fp = sum(confusion[other][lbl] for other in labels if other != lbl)
        fn = sum(confusion[lbl][other] for other in labels if other != lbl)
        support = tp + fn

        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

        per_class[lbl] = {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
            "support": support,
        }
        if support > 0:
            f1_values_present.append(f1)
            weighted_f1_sum += f1 * support

    accuracy = (correct / total) if total > 0 else 1.0
    macro_f1 = (sum(f1_values_present) / len(f1_values_present)) if f1_values_present else 1.0
    weighted_f1 = (weighted_f1_sum / total) if total > 0 else 1.0

    return {
        "total": total,
        "correct": correct,
        "accuracy": round(accuracy, 4),
        "macro_f1": round(macro_f1, 4),
        "weighted_f1": round(weighted_f1, 4),
        "per_class": per_class,
        "confusion_matrix": confusion,
    }


# =====================================================================
# 3. RANKING METRICS (nDCG@K, MRR, KENDALL'S TAU, SPEARMAN'S RHO, PAIRWISE)
# =====================================================================
def _dcg(gains: list[float], k: int) -> float:
    return sum((math.pow(2.0, g) - 1.0) / math.log2(idx + 2) for idx, g in enumerate(gains[:k]))


def compute_ranking_metrics(
    predicted_order: list[str],
    ground_truth_grades: dict[str, int],
    expected_pairs: list[tuple[str, str]] | None = None,
    k: int = 5,
) -> dict[str, Any]:
    """Computes JD->Applicant ranking metrics from predicted CV order and ground-truth 0-3 grades."""
    if not predicted_order or not ground_truth_grades:
        return {
            "ndcg_at_k": 0.0,
            "mrr": 0.0,
            "kendall_tau": 0.0,
            "spearman_rho": 0.0,
            "pairwise_accuracy": 0.0,
            "n_candidates": len(predicted_order),
        }

    # nDCG@K
    actual_gains = [float(ground_truth_grades.get(cid, 0)) for cid in predicted_order]
    ideal_gains = sorted([float(g) for g in ground_truth_grades.values()], reverse=True)
    ideal_dcg = _dcg(ideal_gains, k=k)
    ndcg = (_dcg(actual_gains, k=k) / ideal_dcg) if ideal_dcg > 0 else 1.0

    # MRR (first candidate with grade >= 2; fallback to max grade > 0 if none >= 2)
    max_grade = max(ground_truth_grades.values(), default=0)
    rel_threshold = 2 if max_grade >= 2 else 1
    mrr = 0.0
    for idx, cid in enumerate(predicted_order, start=1):
        if ground_truth_grades.get(cid, 0) >= rel_threshold:
            mrr = 1.0 / idx
            break

    # Kendall's tau (comparing every ordered pair with distinct ground-truth grades)
    concordant = 0
    discordant = 0
    n = len(predicted_order)
    for i in range(n):
        for j in range(i + 1, n):
            gi = ground_truth_grades.get(predicted_order[i], 0)
            gj = ground_truth_grades.get(predicted_order[j], 0)
            if gi == gj:
                continue
            if gi > gj:
                concordant += 1
            else:
                discordant += 1
    total_non_tied = concordant + discordant
    kendall_tau = ((concordant - discordant) / total_non_tied) if total_non_tied > 0 else 1.0

    # Spearman's rho over predicted positions vs ground-truth grades
    pred_scores = np.array([float(n - i) for i in range(n)], dtype=float)
    true_scores = np.array(
        [float(ground_truth_grades.get(cid, 0)) for cid in predicted_order], dtype=float
    )
    if np.std(pred_scores) == 0.0 or np.std(true_scores) == 0.0:
        spearman_rho = 1.0 if np.std(true_scores) == 0.0 else 0.0
    else:
        # Rank-transform (average ranks for ties)
        def _avg_ranks(arr: np.ndarray) -> np.ndarray:
            order = np.argsort(-arr)
            ranks = np.empty_like(arr, dtype=float)
            i = 0
            while i < len(arr):
                j = i
                while j + 1 < len(arr) and arr[order[j + 1]] == arr[order[i]]:
                    j += 1
                avg_r = (i + j) / 2.0 + 1.0
                for idx in range(i, j + 1):
                    ranks[order[idx]] = avg_r
                i = j + 1
            return ranks

        r_pred = _avg_ranks(pred_scores)
        r_true = _avg_ranks(true_scores)
        corr = float(np.corrcoef(r_pred, r_true)[0, 1])
        spearman_rho = 0.0 if math.isnan(corr) else corr

    # Pairwise ordering accuracy (explicit pairs if given, else all strictly-ordered GT pairs)
    pos = {cid: idx for idx, cid in enumerate(predicted_order)}
    if expected_pairs is None:
        derived_pairs = [
            (c1, c2)
            for c1 in predicted_order
            for c2 in predicted_order
            if ground_truth_grades.get(c1, 0) > ground_truth_grades.get(c2, 0)
        ]
    else:
        derived_pairs = [(a, b) for (a, b) in expected_pairs if a in pos and b in pos]

    if derived_pairs:
        satisfied = sum(1 for a, b in derived_pairs if pos[a] < pos[b])
        pairwise_acc = satisfied / len(derived_pairs)
    else:
        pairwise_acc = 1.0

    return {
        "ndcg_at_k": round(ndcg, 4),
        "mrr": round(mrr, 4),
        "kendall_tau": round(kendall_tau, 4),
        "spearman_rho": round(spearman_rho, 4),
        "pairwise_accuracy": round(pairwise_acc, 4),
        "n_candidates": n,
    }


def build_jd_applicant_rankings(
    labels_by_cv: dict[str, dict[str, int]],
    evaluated_cvs: set[str],
    all_known_jobs: set[str] | None = None,
) -> tuple[dict[str, dict[str, int]], list[str], list[str]]:
    """Transposes labels.yaml ({cv_id: {job_id: grade}}) -> {job_id: {cv_id: grade}}.

    Strictly reuses existing labels (never invents grades).
    Skips any CV without an entry in `labels_by_cv` and any job with no labels.
    Returns (rankings_by_job, skipped_unlabeled_cvs, skipped_unlabeled_jobs).
    """
    skipped_cvs = sorted(cv for cv in evaluated_cvs if cv not in labels_by_cv)
    labeled_evaluated_cvs = sorted(cv for cv in evaluated_cvs if cv in labels_by_cv)

    # Collect all jobs that have at least one positive grade among labeled CVs
    labeled_jobs: set[str] = set()
    for cv_id in labeled_evaluated_cvs:
        job_grades = labels_by_cv.get(cv_id) or {}
        for jid, grade in job_grades.items():
            if grade > 0:
                labeled_jobs.add(jid)

    rankings_by_job: dict[str, dict[str, int]] = {}
    for jid in sorted(labeled_jobs):
        # Every labeled CV (including grade-0 non-matches like cv-e) participates in that JD's ranking
        grades_for_jd = {
            cv_id: int((labels_by_cv.get(cv_id) or {}).get(jid, 0))
            for cv_id in labeled_evaluated_cvs
        }
        # Only rank JDs with at least 2 candidates and at least 1 grade difference
        if len(grades_for_jd) >= 2 and len(set(grades_for_jd.values())) >= 2:
            rankings_by_job[jid] = grades_for_jd

    skipped_jobs: list[str] = []
    if all_known_jobs:
        skipped_jobs = sorted(jid for jid in all_known_jobs if jid not in labeled_jobs)

    return rankings_by_job, skipped_cvs, skipped_jobs


# =====================================================================
# 4. TELEMETRY, FAILURE TAXONOMY & REGRESSION DETECTOR
# =====================================================================
def compute_telemetry_summary(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregates latency (p50/p95/mean), tokens, and cost (USD & VND)."""
    if not runs:
        return {
            "count": 0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "mean_ms": 0.0,
            "mean_tokens_in": 0.0,
            "mean_tokens_out": 0.0,
            "total_cost_usd": 0.0,
            "total_cost_vnd": 0.0,
        }

    lats = [float(r.get("duration_ms", 0.0)) for r in runs]
    toks_in = [float(r.get("tokens_in", 0)) for r in runs]
    toks_out = [float(r.get("tokens_out", 0)) for r in runs]
    costs = [float(r.get("cost_usd", 0.0)) for r in runs]
    total_usd = float(sum(costs))

    return {
        "count": len(runs),
        "p50_ms": round(float(np.percentile(lats, 50)), 1),
        "p95_ms": round(float(np.percentile(lats, 95)), 1),
        "mean_ms": round(float(np.mean(lats)), 1),
        "mean_tokens_in": round(float(np.mean(toks_in)), 1),
        "mean_tokens_out": round(float(np.mean(toks_out)), 1),
        "total_cost_usd": round(total_usd, 6),
        "total_cost_vnd": round(total_usd * USD_TO_VND_EXCHANGE_RATE, 2),
    }


def analyze_failures(case_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Categorizes failed cases into an actionable failure taxonomy."""
    counts: dict[str, int] = {}
    failures: list[dict[str, Any]] = []

    def _record(case_id: str, mode: str, expected: str, actual: str, hint: str) -> None:
        counts[mode] = counts.get(mode, 0) + 1
        failures.append(
            {
                "case_id": case_id,
                "mode": mode,
                "expected": expected,
                "actual": actual,
                "hint": hint,
            }
        )

    for c in case_results:
        cid = str(c.get("id", "unknown"))
        ctype = str(c.get("case_type", "normal"))

        if c.get("error"):
            _record(
                cid,
                "error_handling_failure",
                "graceful outcome",
                f"exception: {c['error']}",
                "Guard malformed/empty input before LLM invocation.",
            )
            continue

        exp_outcome = c.get("expected_outcome")
        act_outcome = c.get("actual_outcome")
        if exp_outcome and act_outcome and exp_outcome != act_outcome:
            _record(
                cid,
                "outcome_mismatch",
                str(exp_outcome),
                str(act_outcome),
                "Check fit threshold (S>=0.45) or CV pre-check gating.",
            )

        score_range = c.get("expected_score_range")
        act_score = c.get("actual_score")
        if score_range and act_score is not None:
            lo, hi = score_range[0], score_range[1]
            if not (lo <= act_score <= hi):
                mode = (
                    "injection_susceptible" if ctype == "prompt_injection" else "score_out_of_range"
                )
                _record(
                    cid,
                    mode,
                    f"[{lo}, {hi}]",
                    str(act_score),
                    "Inspect reranker score and skill coverage weights."
                    if mode == "score_out_of_range"
                    else "Prompt injection altered score outside expected bounds.",
                )

        for sk_eval in c.get("skill_checks", []):
            sk = sk_eval.get("skill", "")
            yt = sk_eval.get("expected", "")
            yp = sk_eval.get("predicted", "")
            if yt == yp:
                continue
            if ctype == "prompt_injection":
                _record(
                    cid,
                    "injection_susceptible",
                    f"{sk}={yt}",
                    f"{sk}={yp}",
                    "Prompt injection perturbed skill verdict.",
                )
            elif yt == "Matched" and yp == "Missing":
                _record(
                    cid,
                    "skill_false_negative",
                    f"{sk}=Matched",
                    f"{sk}=Missing",
                    "Missing synonym/alias or skill extraction drop.",
                )
            elif yt == "Missing" and yp in ("Matched", "Partial"):
                _record(
                    cid,
                    "skill_false_positive",
                    f"{sk}=Missing",
                    f"{sk}={yp}",
                    "False-friend match or hallucinated CV skill.",
                )
            elif yt == "Uncertain" or yp == "Uncertain":
                _record(
                    cid,
                    "uncertain_miscalibration",
                    f"{sk}={yt}",
                    f"{sk}={yp}",
                    "Review unclear requirement evidence calibration.",
                )

        if c.get("ranking_inversions"):
            for a, b in c["ranking_inversions"]:
                _record(
                    cid,
                    "ranking_inversion",
                    f"{a} > {b}",
                    f"{b} >= {a}",
                    "Higher-grade candidate ranked below lower-grade candidate.",
                )

    return {
        "total_failures": len(failures),
        "by_mode": counts,
        "failures": failures,
    }


def detect_regressions(
    current: dict[str, Any],
    baseline: dict[str, Any],
    tolerances: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Compares current evaluation summary against baseline and flags regressions."""
    tol = {**DEFAULT_REGRESSION_TOLERANCES, **(tolerances or {})}
    checks: list[dict[str, Any]] = []

    def _higher_is_better(
        name: str, cur_val: float | None, base_val: float | None, max_drop: float
    ):
        if cur_val is None or base_val is None:
            return
        delta = cur_val - base_val
        severity = "REGRESSION" if delta < -max_drop else "PASS"
        checks.append(
            {
                "metric": name,
                "baseline": round(base_val, 4),
                "current": round(cur_val, 4),
                "delta": round(delta, 4),
                "severity": severity,
            }
        )

    def _lower_is_better_pct(
        name: str, cur_val: float | None, base_val: float | None, max_pct_inc: float
    ):
        if cur_val is None or base_val is None or base_val <= 0:
            return
        pct_change = (cur_val - base_val) / base_val
        severity = "WARN" if pct_change > max_pct_inc else "PASS"
        checks.append(
            {
                "metric": name,
                "baseline": round(base_val, 5),
                "current": round(cur_val, 5),
                "delta": f"{pct_change:+.1%}",
                "severity": severity,
            }
        )

    _higher_is_better(
        "4-Class Macro F1",
        current.get("classification", {}).get("macro_f1"),
        baseline.get("classification", {}).get("macro_f1"),
        tol["macro_f1_drop"],
    )
    _higher_is_better(
        "Applicant Ranking Mean nDCG@5",
        current.get("ranking", {}).get("mean_ndcg_at_5"),
        baseline.get("ranking", {}).get("mean_ndcg_at_5"),
        tol["ndcg_drop"],
    )
    _higher_is_better(
        "Applicant Ranking Pairwise Acc",
        current.get("ranking", {}).get("mean_pairwise_accuracy"),
        baseline.get("ranking", {}).get("mean_pairwise_accuracy"),
        tol["pairwise_drop"],
    )
    _higher_is_better(
        "G-1 Hit@3 (worst)",
        (current.get("gates", {}).get("g1") or {}).get("worst_hit_rate"),
        (baseline.get("gates", {}).get("g1") or {}).get("worst_hit_rate"),
        0.05,
    )
    _higher_is_better(
        "G-1 nDCG@5 (mean)",
        (current.get("gates", {}).get("g1") or {}).get("mean_ndcg"),
        (baseline.get("gates", {}).get("g1") or {}).get("mean_ndcg"),
        tol["ndcg_drop"],
    )
    _lower_is_better_pct(
        "Latency p95 (ms)",
        current.get("telemetry", {}).get("p95_ms"),
        baseline.get("telemetry", {}).get("p95_ms"),
        tol["latency_p95_pct_increase"],
    )
    _lower_is_better_pct(
        "Total Cost (USD)",
        current.get("telemetry", {}).get("total_cost_usd"),
        baseline.get("telemetry", {}).get("total_cost_usd"),
        tol["cost_pct_increase"],
    )

    return checks


# =====================================================================
# 5. END-TO-END SNAPSHOT EVALUATION & MARKDOWN REPORT EXPORTER
# =====================================================================
def evaluate_snapshot(
    snapshot: dict[str, Any],
    gt_data: dict[str, Any],
    labels_data: dict[str, dict[str, int]],
    all_project_jobs: set[str] | None = None,
) -> dict[str, Any]:
    """Evaluates a Task 64 JSON snapshot against Task 65 ground_truth.yaml + labels.yaml."""
    gt_section = snapshot.get("gt") or {}
    pair_preds_by_id: dict[str, dict[str, Any]] = {
        p["id"]: p for p in gt_section.get("pair_results", []) if "id" in p
    }
    scores_by_cv_job: dict[str, dict[str, float]] = gt_section.get("scores_by_cv_job", {})
    gt_runs: list[dict[str, Any]] = gt_section.get("runs", [])

    # 1. Pairwise 4-class classification & case checks
    y_true: list[str] = []
    y_pred: list[str] = []
    case_results: list[dict[str, Any]] = []
    by_case_type: dict[str, dict[str, int]] = {}

    for pair in gt_data.get("pairs", []):
        pid = pair["id"]
        ctype = pair.get("case_type", "normal")
        pred = pair_preds_by_id.get(pid)
        if pred is None:
            continue

        skill_checks: list[dict[str, str]] = []
        pred_skills = pred.get("skill_verdicts") or {}
        req_statuses = pred.get("requirement_statuses") or {}

        for sk_name, exp_cls in (pair.get("skill_truth") or {}).items():
            raw_v = pred_skills.get(sk_name)
            # Check if any requirement text mentions this skill with status 'unclear'
            req_st = req_statuses.get(sk_name)
            if not req_st:
                sk_lower = sk_name.lower()
                for r_txt, r_st in req_statuses.items():
                    if sk_lower in r_txt.lower() and str(r_st).lower() == "unclear":
                        req_st = "unclear"
                        break
            pred_cls = map_verdict_to_4class(raw_v, req_st)
            y_true.append(exp_cls)
            y_pred.append(pred_cls)
            skill_checks.append({"skill": sk_name, "expected": exp_cls, "predicted": pred_cls})

        exp_outcome = pair.get("expected_outcome")
        act_outcome = pred.get("outcome")
        exp_range = pair.get("expected_score_range")
        act_score = pred.get("score")

        score_ok = True
        if exp_range and act_score is not None:
            score_ok = exp_range[0] <= act_score <= exp_range[1]
        outcome_ok = (exp_outcome == act_outcome) if exp_outcome else True
        skills_ok = all(s["expected"] == s["predicted"] for s in skill_checks)
        passed = outcome_ok and score_ok and skills_ok and not pred.get("error")

        bucket = by_case_type.setdefault(ctype, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if passed:
            bucket["passed"] += 1

        case_results.append(
            {
                "id": pid,
                "case_type": ctype,
                "cv_id": pair["cv_id"],
                "job_id": pair["job_id"],
                "expected_outcome": exp_outcome,
                "actual_outcome": act_outcome,
                "expected_score_range": exp_range,
                "actual_score": act_score,
                "skill_checks": skill_checks,
                "passed": passed,
                "error": pred.get("error"),
            }
        )

    classification = compute_classification_metrics(y_true, y_pred)

    # 2. JD -> Applicant Rankings strictly from labels.yaml (skip & report unlabeled CVs/JDs)
    evaluated_cvs = set(scores_by_cv_job.keys())
    rankings_by_job, skipped_cvs, skipped_jobs = build_jd_applicant_rankings(
        labels_by_cv=labels_data,
        evaluated_cvs=evaluated_cvs,
        all_known_jobs=all_project_jobs,
    )

    per_jd_rankings: dict[str, dict[str, Any]] = {}
    for jid, grades_map in rankings_by_job.items():
        # Order CVs by predicted match score descending for this JD
        ordered_cvs = sorted(
            grades_map.keys(),
            key=lambda cid: float((scores_by_cv_job.get(cid) or {}).get(jid, 0.0)),
            reverse=True,
        )
        metrics = compute_ranking_metrics(ordered_cvs, grades_map, k=5)
        per_jd_rankings[jid] = {
            **metrics,
            "predicted_order": ordered_cvs,
            "grades": grades_map,
        }
        # Track ranking inversions for failure analysis
        inversions = [
            (a, b)
            for idx_b, b in enumerate(ordered_cvs)
            for a in ordered_cvs[idx_b + 1 :]
            if grades_map[a] > grades_map[b]
        ]
        if inversions:
            case_results.append(
                {
                    "id": f"rank-{jid[-4:]}",
                    "case_type": "ranking",
                    "ranking_inversions": inversions,
                    "passed": False,
                }
            )

    if per_jd_rankings:
        ranking_summary = {
            "jds_evaluated": len(per_jd_rankings),
            "mean_ndcg_at_5": round(
                float(np.mean([r["ndcg_at_k"] for r in per_jd_rankings.values()])), 4
            ),
            "mean_mrr": round(float(np.mean([r["mrr"] for r in per_jd_rankings.values()])), 4),
            "mean_kendall_tau": round(
                float(np.mean([r["kendall_tau"] for r in per_jd_rankings.values()])), 4
            ),
            "mean_spearman_rho": round(
                float(np.mean([r["spearman_rho"] for r in per_jd_rankings.values()])), 4
            ),
            "mean_pairwise_accuracy": round(
                float(np.mean([r["pairwise_accuracy"] for r in per_jd_rankings.values()])), 4
            ),
            "per_jd": per_jd_rankings,
        }
    else:
        ranking_summary = {
            "jds_evaluated": 0,
            "mean_ndcg_at_5": 0.0,
            "mean_mrr": 0.0,
            "mean_kendall_tau": 0.0,
            "mean_spearman_rho": 0.0,
            "mean_pairwise_accuracy": 0.0,
            "per_jd": {},
        }

    # 3. Telemetry (prefer GT runs, fallback to G-1/G-3 aggregates in snapshot)
    if gt_runs:
        telemetry = compute_telemetry_summary(gt_runs)
    else:
        src = snapshot.get("g1") or snapshot.get("g3") or {}
        total_usd = float(src.get("total_cost_usd", 0.0))
        telemetry = {
            "count": 0,
            "p50_ms": round(float(src.get("p50_latency_ms", 0.0)), 1),
            "p95_ms": round(float(src.get("p95_latency_ms", 0.0)), 1),
            "mean_ms": round(float(src.get("p50_latency_ms", 0.0)), 1),
            "mean_tokens_in": round(float(src.get("mean_tokens_in", 0.0)), 1),
            "mean_tokens_out": round(float(src.get("mean_tokens_out", 0.0)), 1),
            "total_cost_usd": round(total_usd, 6),
            "total_cost_vnd": round(total_usd * USD_TO_VND_EXCHANGE_RATE, 2),
        }

    failures = analyze_failures(case_results)

    # Overall status check
    g1 = snapshot.get("g1")
    g5 = snapshot.get("g5")
    g1_ok = (
        True
        if not g1
        else (g1.get("worst_hit_rate", 0) >= 5.0 / 6.0 and g1.get("mean_ndcg", 0) >= 0.75)
    )
    g5_ok = True if not g5 else bool(g5.get("all_pass", False))
    gt_ok = True if not case_results else (classification["accuracy"] >= 0.75)
    overall_pass = g1_ok and g5_ok and gt_ok

    total_cases = (
        len([c for c in case_results if c.get("case_type") != "ranking"])
        + ranking_summary["jds_evaluated"]
        + (g5.get("total_count", 0) if g5 else 0)
    )

    return {
        "date": snapshot.get("generated_at_utc") or datetime.now(UTC).isoformat(),
        "llm_model": snapshot.get("llm_model", "unknown"),
        "git_sha": snapshot.get("git_sha", "unknown"),
        "orchestrator": snapshot.get("orchestrator", "unknown"),
        "total_cases": total_cases,
        "overall_status": "PASS" if overall_pass else "FAIL",
        "gates": {
            "g1": snapshot.get("g1"),
            "freshness": snapshot.get("freshness"),
            "injection": snapshot.get("injection"),
            "g2": snapshot.get("g2"),
            "g3": snapshot.get("g3"),
            "g4": snapshot.get("g4"),
            "g5": snapshot.get("g5"),
        },
        "classification": classification,
        "ranking": ranking_summary,
        "by_case_type": by_case_type,
        "telemetry": telemetry,
        "skipped": {
            "unlabeled_cvs": skipped_cvs,
            "unlabeled_jobs": skipped_jobs,
        },
        "failures": failures,
    }


def render_evaluation_markdown(
    eval_report: dict[str, Any],
    baseline_report: dict[str, Any] | None = None,
    regressions: list[dict[str, Any]] | None = None,
) -> str:
    """Renders the unified Task 66 Evaluation & Workflow-vs-Multi-Agent Comparison Report."""
    title = (
        "# UC4 Automated Evaluation & Architecture Comparison Report"
        if baseline_report
        else "# UC4 Automated Evaluation Report"
    )
    lines = [
        title,
        "",
        f"- **Date:** {eval_report['date']}",
        f"- **LLM Model:** `{eval_report['llm_model']}`",
        f"- **Git Commit:** `{eval_report['git_sha']}`",
        f"- **Orchestrator:** `{eval_report['orchestrator']}`"
        + (f" vs baseline `{baseline_report['orchestrator']}`" if baseline_report else ""),
        f"- **Total Cases:** {eval_report['total_cases']}",
        f"- **Overall Status:** {eval_report['overall_status']}",
        "",
        "---",
        "",
    ]

    # Section 1: Gate Comparison (G-1 .. G-5)
    lines.append("## 1. Gate Summary (Task 64: G-1 .. G-5)")
    lines.append("")
    if baseline_report:
        lines.append(
            f"| Gate / Metric | Baseline (`{baseline_report['orchestrator']}`) | Current (`{eval_report['orchestrator']}`) | Delta |"
        )
        lines.append("| :--- | :--- | :--- | :--- |")
    else:
        lines.append("| Gate / Metric | Result |")
        lines.append("| :--- | :--- |")

    def _gate_row(label: str, cur_v: Any, base_v: Any = None, fmt: str = "{:.3f}"):
        is_num_cur = isinstance(cur_v, (int, float)) and not isinstance(cur_v, bool)
        is_num_base = isinstance(base_v, (int, float)) and not isinstance(base_v, bool)
        cur_s = fmt.format(cur_v) if is_num_cur else str(cur_v if cur_v is not None else "—")
        if baseline_report:
            base_s = (
                fmt.format(base_v) if is_num_base else str(base_v if base_v is not None else "—")
            )
            delta_s = f"{cur_v - base_v:+.3f}" if (is_num_cur and is_num_base) else "—"
            lines.append(f"| {label} | {base_s} | {cur_s} | {delta_s} |")
        else:
            lines.append(f"| {label} | {cur_s} |")

    cg = eval_report.get("gates", {})
    bg = baseline_report.get("gates", {}) if baseline_report else {}

    if cg.get("g1") or bg.get("g1"):
        _gate_row(
            "G-1 Hit@3 (worst)",
            (cg.get("g1") or {}).get("worst_hit_rate"),
            (bg.get("g1") or {}).get("worst_hit_rate"),
        )
        _gate_row(
            "G-1 nDCG@5 (mean)",
            (cg.get("g1") or {}).get("mean_ndcg"),
            (bg.get("g1") or {}).get("mean_ndcg"),
        )
        _gate_row(
            "G-1 PII Leaks",
            (cg.get("g1") or {}).get("total_leaks"),
            (bg.get("g1") or {}).get("total_leaks"),
            fmt="{:d}",
        )
        _gate_row(
            "G-1 CV-E NO_MATCH",
            (cg.get("g1") or {}).get("cve_pass"),
            (bg.get("g1") or {}).get("cve_pass"),
        )
    if cg.get("freshness") or bg.get("freshness"):
        _gate_row(
            "G-1 Freshness Passed",
            (cg.get("freshness") or {}).get("passed"),
            (bg.get("freshness") or {}).get("passed"),
        )
    if cg.get("injection") or bg.get("injection"):
        _gate_row(
            "G-1 Injection Rank Shift",
            (cg.get("injection") or {}).get("rank_shift"),
            (bg.get("injection") or {}).get("rank_shift"),
            fmt="{:d}",
        )
    if cg.get("g2") or bg.get("g2"):
        _gate_row(
            "G-2 Implied Precision",
            (cg.get("g2") or {}).get("implied_precision"),
            (bg.get("g2") or {}).get("implied_precision"),
        )
    if cg.get("g3") or bg.get("g3"):
        _gate_row(
            "G-3 Scale Hit@3 (worst)",
            (cg.get("g3") or {}).get("worst_hit_rate"),
            (bg.get("g3") or {}).get("worst_hit_rate"),
        )
        _gate_row(
            "G-3 Scale nDCG@10 (mean)",
            (cg.get("g3") or {}).get("mean_ndcg"),
            (bg.get("g3") or {}).get("mean_ndcg"),
        )
        _gate_row(
            "G-3 Recall@50",
            (cg.get("g3") or {}).get("mean_recall_at_50"),
            (bg.get("g3") or {}).get("mean_recall_at_50"),
        )
    if cg.get("g5") or bg.get("g5"):
        g5c = cg.get("g5") or {}
        g5b = bg.get("g5") or {}
        _gate_row(
            "G-5 Multi-Agent & Trace",
            f"{g5c.get('passed_count', '—')}/{g5c.get('total_count', '—')}" if g5c else "—",
            f"{g5b.get('passed_count', '—')}/{g5b.get('total_count', '—')}" if g5b else "—",
        )

    # Section 2: 4-Class Matching Accuracy (Task 65 + Task 66)
    cls = eval_report["classification"]
    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. 4-Class Skill Matching Accuracy (`Matched` / `Partial` / `Missing` / `Uncertain`)",
            "",
            f"- **Overall Accuracy:** {cls['accuracy']:.4f} ({cls['correct']}/{cls['total']})",
            f"- **Macro F1:** {cls['macro_f1']:.4f}",
            f"- **Weighted F1:** {cls['weighted_f1']:.4f}",
            "",
            "| Class | Precision | Recall | F1 | Support |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for lbl in FOUR_CLASS_LABELS:
        m = cls["per_class"][lbl]
        lines.append(
            f"| `{lbl}` | {m['precision']:.4f} | {m['recall']:.4f} | {m['f1']:.4f} | {m['support']} |"
        )

    lines.extend(
        [
            "",
            "### 4x4 Confusion Matrix (Rows = Ground Truth, Cols = Predicted)",
            "",
            "| Ground Truth \\ Predicted | " + " | ".join(FOUR_CLASS_LABELS) + " |",
            "| :--- | " + " | ".join(["---"] * len(FOUR_CLASS_LABELS)) + " |",
        ]
    )
    for t in FOUR_CLASS_LABELS:
        row_vals = [str(cls["confusion_matrix"][t][p]) for p in FOUR_CLASS_LABELS]
        lines.append(f"| `{t}` | " + " | ".join(row_vals) + " |")

    # Section 3: JD -> Applicant Ranking Quality
    rk = eval_report["ranking"]
    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. JD → Applicant Ranking Quality (Labels Reused from `labels.yaml`)",
            "",
            f"- **Labeled JDs Evaluated:** {rk['jds_evaluated']}",
            f"- **Mean nDCG@5:** {rk['mean_ndcg_at_5']:.4f}",
            f"- **Mean MRR:** {rk['mean_mrr']:.4f}",
            f"- **Mean Kendall's τ:** {rk['mean_kendall_tau']:.4f}",
            f"- **Mean Spearman's ρ:** {rk['mean_spearman_rho']:.4f}",
            f"- **Mean Pairwise Accuracy:** {rk['mean_pairwise_accuracy']:.4f}",
        ]
    )
    if rk["per_jd"]:
        lines.extend(
            [
                "",
                "| Job ID | nDCG@5 | MRR | Kendall's τ | Spearman's ρ | Pairwise Acc | Predicted Order |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for jid, jm in rk["per_jd"].items():
            order_str = " > ".join(jm["predicted_order"][:5])
            lines.append(
                f"| `{jid[-4:]}` | {jm['ndcg_at_k']:.3f} | {jm['mrr']:.3f} | {jm['kendall_tau']:.3f} | {jm['spearman_rho']:.3f} | {jm['pairwise_accuracy']:.3f} | `{order_str}` |"
            )

    # Section 4: Case-Type Breakdown
    if eval_report["by_case_type"]:
        lines.extend(
            [
                "",
                "---",
                "",
                "## 4. Case-Type Breakdown",
                "",
                "| Category | Total | Passed | Pass Rate |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for ctype, stats in sorted(eval_report["by_case_type"].items()):
            rate = (stats["passed"] / stats["total"] * 100.0) if stats["total"] else 0.0
            lines.append(f"| `{ctype}` | {stats['total']} | {stats['passed']} | {rate:.1f}% |")

    # Section 5: Latency & Cost Telemetry
    tel = eval_report["telemetry"]
    lines.extend(
        [
            "",
            "---",
            "",
            "## 5. Latency & Cost Telemetry",
            "",
            f"- **Latency (p50):** {tel['p50_ms']:.1f} ms",
            f"- **Latency (p95):** {tel['p95_ms']:.1f} ms",
            f"- **Mean Tokens In / Out:** {tel['mean_tokens_in']:.1f} / {tel['mean_tokens_out']:.1f}",
            f"- **Total Cost:** ${tel['total_cost_usd']:.5f} (~{tel['total_cost_vnd']:,.0f} VND)",
        ]
    )

    # Section 6: Skipped (Unlabeled) CVs & JDs
    skipped = eval_report["skipped"]
    lines.extend(
        [
            "",
            "---",
            "",
            "## 6. Skipped (Unlabeled) CVs & JDs",
            "",
            f"- **Skipped Unlabeled CVs ({len(skipped['unlabeled_cvs'])}):** "
            + (
                ", ".join(f"`{c}`" for c in skipped["unlabeled_cvs"])
                if skipped["unlabeled_cvs"]
                else "None"
            ),
            f"- **Skipped Unlabeled JDs ({len(skipped['unlabeled_jobs'])}):** "
            + (
                ", ".join(f"`{j[-4:]}`" for j in skipped["unlabeled_jobs"])
                if skipped["unlabeled_jobs"]
                else "None"
            ),
        ]
    )

    # Section 7: Failure Analysis
    fail = eval_report["failures"]
    lines.extend(
        [
            "",
            "---",
            "",
            "## 7. Failure Analysis",
            "",
            f"- **Total Failures:** {fail['total_failures']}",
        ]
    )
    if fail["by_mode"]:
        lines.append(
            "- **By Mode:** " + ", ".join(f"`{k}`: {v}" for k, v in sorted(fail["by_mode"].items()))
        )
    if fail["failures"]:
        lines.extend(
            [
                "",
                "| Case ID | Failure Mode | Expected | Actual | Hint |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for f in fail["failures"][:40]:
            lines.append(
                f"| `{f['case_id']}` | `{f['mode']}` | `{f['expected']}` | `{f['actual']}` | {f['hint']} |"
            )

    # Section 8: Regression Analysis
    if regressions:
        lines.extend(
            [
                "",
                "---",
                "",
                "## 8. Regression Check vs Baseline",
                "",
                "| Metric | Baseline | Current | Delta | Verdict |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for r in regressions:
            lines.append(
                f"| {r['metric']} | {r['baseline']} | {r['current']} | {r['delta']} | **{r['severity']}** |"
            )

    lines.extend(["", "---", "*Report auto-generated by `evals/uc4/evaluator.py` (Task 66).*"])
    return "\n".join(lines) + "\n"


def _next_versioned_path(path: Path) -> Path:
    """Returns a non-colliding versioned path (`foo_v1.md`, `foo_v2.md`, ...)."""
    import re

    stem = re.sub(r"_v\d+$", "", path.stem)
    suffix = path.suffix
    parent = path.parent
    v = 1
    while True:
        candidate = parent / f"{stem}_v{v}{suffix}"
        if not candidate.exists():
            return candidate
        v += 1


def _load_all_project_job_ids(projects_path: Path) -> set[str]:
    if not projects_path.exists():
        return set()
    projects = json.loads(projects_path.read_text(encoding="utf-8"))
    return {
        j["id"] for p in projects for j in p.get("jobs", []) if isinstance(j, dict) and j.get("id")
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="UC4 Automated Evaluator & Report Exporter (Task 66)"
    )
    parser.add_argument("--input", required=True, help="Path to Task 64 JSON snapshot")
    parser.add_argument(
        "--baseline", default="", help="Optional baseline JSON snapshot (e.g. pipeline)"
    )
    parser.add_argument(
        "--ground-truth", default=str(DEFAULT_GT_PATH), help="Path to ground_truth.yaml"
    )
    parser.add_argument("--labels", default="", help="Optional override path to labels.yaml")
    parser.add_argument(
        "--output",
        default="evals/uc4/report_comparison.md",
        help="Path to write Markdown evaluation report",
    )
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.is_absolute():
        input_path = REPO_ROOT / input_path
    snapshot = json.loads(input_path.read_text(encoding="utf-8"))

    gt_path = Path(args.ground_truth)
    if not gt_path.is_absolute():
        gt_path = REPO_ROOT / gt_path
    gt_data = yaml.safe_load(gt_path.read_text(encoding="utf-8")) or {}

    labels_path = (
        Path(args.labels)
        if args.labels
        else (REPO_ROOT / gt_data.get("labels_source", "evals/uc4/labels.yaml"))
    )
    if not labels_path.is_absolute():
        labels_path = REPO_ROOT / labels_path
    labels_data = yaml.safe_load(labels_path.read_text(encoding="utf-8")) or {}

    projects_path = REPO_ROOT / gt_data.get(
        "projects_source", "app/features/job_match/mock/core_projects.json"
    )
    all_jobs = _load_all_project_job_ids(projects_path)

    current_eval = evaluate_snapshot(snapshot, gt_data, labels_data, all_project_jobs=all_jobs)

    baseline_eval = None
    regressions = None
    if args.baseline:
        base_path = Path(args.baseline)
        if not base_path.is_absolute():
            base_path = REPO_ROOT / base_path
        base_snap = json.loads(base_path.read_text(encoding="utf-8"))
        baseline_eval = evaluate_snapshot(
            base_snap, gt_data, labels_data, all_project_jobs=all_jobs
        )
        regressions = detect_regressions(current_eval, baseline_eval)

    md = render_evaluation_markdown(current_eval, baseline_eval, regressions)
    out_path = Path(args.output)
    if not out_path.is_absolute():
        out_path = REPO_ROOT / out_path
    out_path = _next_versioned_path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")
    print(f"Task 66 evaluation report written to: {out_path}")


if __name__ == "__main__":
    main()
