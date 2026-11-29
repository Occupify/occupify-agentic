#!/usr/bin/env python3
"""
Task 66 (UC3): Automated Evaluator, Failure/Regression Analyzer & Markdown Report Exporter.

Consumes Task 64 UC3 JSON snapshot(s) (`--input`, optional `--baseline`), Task 65 ground-truth
overlay (`evals/uc3/ground_truth.yaml`), and existing human-verified relevance labels
(`evals/uc4/labels.yaml` — never invents grades; skips & reports unlabeled CVs/JDs).

Usage:
    uv run python -m evals.uc3.evaluator \
        --input evals/uc3/results_uc3_v1.json \
        [--baseline evals/uc3/results_uc3_baseline.json] \
        --output evals/uc3/report_uc3.md
"""

from __future__ import annotations

import argparse
import json
import math
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from app.core.pricing import USD_TO_VND_EXCHANGE_RATE

REPO_ROOT = Path(__file__).resolve().parents[2]
EVAL_DIR = REPO_ROOT / "evals" / "uc3"
DEFAULT_GT_PATH = EVAL_DIR / "ground_truth.yaml"
DEFAULT_LABELS_PATH = REPO_ROOT / "evals" / "uc4" / "labels.yaml"
DEFAULT_PROJECTS_PATH = REPO_ROOT / "app" / "features" / "job_match" / "mock" / "core_projects.json"

FOUR_CLASS_LABELS: tuple[str, ...] = ("Matched", "Partial", "Missing", "Uncertain")

DEFAULT_REGRESSION_TOLERANCES: dict[str, float] = {
    "macro_f1_drop": 0.03,
    "ndcg_drop": 0.03,
    "pairwise_drop": 0.05,
    "latency_p95_pct_increase": 0.25,
    "cost_pct_increase": 0.25,
}


def map_verdict_to_4class(
    skill_verdict: str | None,
    req_status: str | None = None,
) -> str:
    """Maps production skill/requirement verdicts to Matched/Partial/Missing/Uncertain."""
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

    actual_gains = [float(ground_truth_grades.get(cid, 0)) for cid in predicted_order]
    ideal_gains = sorted([float(g) for g in ground_truth_grades.values()], reverse=True)
    ideal_dcg = _dcg(ideal_gains, k=k)
    ndcg = (_dcg(actual_gains, k=k) / ideal_dcg) if ideal_dcg > 0 else 1.0

    max_grade = max(ground_truth_grades.values(), default=0)
    rel_threshold = 2 if max_grade >= 2 else 1
    mrr = 0.0
    for idx, cid in enumerate(predicted_order, start=1):
        if ground_truth_grades.get(cid, 0) >= rel_threshold:
            mrr = 1.0 / idx
            break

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

    pred_scores = np.array([float(n - i) for i in range(n)], dtype=float)
    true_scores = np.array(
        [float(ground_truth_grades.get(cid, 0)) for cid in predicted_order], dtype=float
    )
    if np.std(pred_scores) == 0.0 or np.std(true_scores) == 0.0:
        spearman_rho = 1.0 if np.std(true_scores) == 0.0 else 0.0
    else:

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

    pairwise_acc = (
        sum(1 for a, b in derived_pairs if pos[a] < pos[b]) / len(derived_pairs)
        if derived_pairs
        else 1.0
    )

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
    scores_by_cv_job: dict[str, dict[str, float]],
    all_known_jobs: set[str] | None = None,
) -> tuple[dict[str, dict[str, int]], list[str], list[str]]:
    """Transposes labels.yaml for JDs that were actually evaluated in UC3 batches.

    Strictly reuses existing labels (never invents grades).
    Skips & reports any unlabeled CVs and unlabeled JDs.
    """
    evaluated_cvs = set(scores_by_cv_job.keys())
    skipped_cvs = sorted(cv for cv in evaluated_cvs if cv not in labels_by_cv)

    # Collect jobs evaluated per labeled CV
    cvs_per_job: dict[str, list[str]] = {}
    for cid, job_map in scores_by_cv_job.items():
        if cid not in labels_by_cv:
            continue
        for jid in job_map:
            cvs_per_job.setdefault(jid, []).append(cid)

    rankings_by_job: dict[str, dict[str, int]] = {}
    labeled_jobs: set[str] = set()
    for jid, cids in sorted(cvs_per_job.items()):
        grades_for_jd = {
            cid: int((labels_by_cv.get(cid) or {}).get(jid, 0)) for cid in sorted(cids)
        }
        if any(g > 0 for g in grades_for_jd.values()):
            labeled_jobs.add(jid)
        if len(grades_for_jd) >= 2 and len(set(grades_for_jd.values())) >= 2:
            rankings_by_job[jid] = grades_for_jd

    skipped_jobs = sorted(j for j in (all_known_jobs or set()) if j not in labeled_jobs)
    return rankings_by_job, skipped_cvs, skipped_jobs


def compute_telemetry_summary(runs: list[dict[str, Any]]) -> dict[str, Any]:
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
    counts: dict[str, int] = {}
    failures: list[dict[str, Any]] = []

    def _rec(cid: str, mode: str, exp: str, act: str, hint: str) -> None:
        counts[mode] = counts.get(mode, 0) + 1
        failures.append(
            {"case_id": cid, "mode": mode, "expected": exp, "actual": act, "hint": hint}
        )

    for c in case_results:
        cid = str(c.get("id", "unknown"))
        ctype = str(c.get("case_type", "normal"))
        if c.get("error"):
            _rec(
                cid,
                "error_handling_failure",
                "graceful outcome",
                f"error: {c['error']}",
                "Guard malformed input.",
            )
            continue
        if (
            c.get("expected_outcome")
            and c.get("actual_outcome")
            and c["expected_outcome"] != c["actual_outcome"]
        ):
            _rec(
                cid,
                "outcome_mismatch",
                str(c["expected_outcome"]),
                str(c["actual_outcome"]),
                "Check fit threshold / NOT_A_CV gate.",
            )
        if c.get("expected_score_range") and c.get("actual_score") is not None:
            lo, hi = c["expected_score_range"]
            if not (lo <= c["actual_score"] <= hi):
                mode = (
                    "injection_susceptible" if ctype == "prompt_injection" else "score_out_of_range"
                )
                _rec(
                    cid,
                    mode,
                    f"[{lo}, {hi}]",
                    str(c["actual_score"]),
                    "Inspect reranker & skill coverage weights.",
                )
        for sk in c.get("skill_checks", []):
            yt, yp, name = sk["expected"], sk["predicted"], sk["skill"]
            if yt == yp:
                continue
            if ctype == "prompt_injection":
                _rec(
                    cid,
                    "injection_susceptible",
                    f"{name}={yt}",
                    f"{name}={yp}",
                    "Prompt injection perturbed skill verdict.",
                )
            elif yt == "Matched" and yp == "Missing":
                _rec(
                    cid,
                    "skill_false_negative",
                    f"{name}=Matched",
                    f"{name}=Missing",
                    "Missing synonym/alias or skill extraction drop.",
                )
            elif yt == "Missing" and yp in ("Matched", "Partial"):
                _rec(
                    cid,
                    "skill_false_positive",
                    f"{name}=Missing",
                    f"{name}={yp}",
                    "False-friend match or hallucinated CV skill.",
                )
            elif yt == "Uncertain" or yp == "Uncertain":
                _rec(
                    cid,
                    "uncertain_miscalibration",
                    f"{name}={yt}",
                    f"{name}={yp}",
                    "Review unclear requirement evidence calibration.",
                )
        for a, b in c.get("ranking_inversions", []):
            _rec(
                cid,
                "ranking_inversion",
                f"{a} > {b}",
                f"{b} >= {a}",
                "Higher-grade applicant ranked below lower-grade applicant.",
            )

    return {"total_failures": len(failures), "by_mode": counts, "failures": failures}


def detect_regressions(
    current: dict[str, Any],
    baseline: dict[str, Any],
    tolerances: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    tol = {**DEFAULT_REGRESSION_TOLERANCES, **(tolerances or {})}
    checks: list[dict[str, Any]] = []

    def _higher(name: str, cur_v: float | None, base_v: float | None, max_drop: float):
        if cur_v is None or base_v is None:
            return
        delta = cur_v - base_v
        checks.append(
            {
                "metric": name,
                "baseline": round(base_v, 4),
                "current": round(cur_v, 4),
                "delta": round(delta, 4),
                "severity": "REGRESSION" if delta < -max_drop else "PASS",
            }
        )

    def _lower_pct(name: str, cur_v: float | None, base_v: float | None, max_inc: float):
        if cur_v is None or base_v is None or base_v <= 0:
            return
        pct = (cur_v - base_v) / base_v
        checks.append(
            {
                "metric": name,
                "baseline": round(base_v, 5),
                "current": round(cur_v, 5),
                "delta": f"{pct:+.1%}",
                "severity": "WARN" if pct > max_inc else "PASS",
            }
        )

    _higher(
        "4-Class Macro F1",
        current["classification"].get("macro_f1"),
        baseline["classification"].get("macro_f1"),
        tol["macro_f1_drop"],
    )
    _higher(
        "Applicant Ranking Mean nDCG@5",
        current["ranking"].get("mean_ndcg_at_5"),
        baseline["ranking"].get("mean_ndcg_at_5"),
        tol["ndcg_drop"],
    )
    _higher(
        "Applicant Ranking Pairwise Acc",
        current["ranking"].get("mean_pairwise_accuracy"),
        baseline["ranking"].get("mean_pairwise_accuracy"),
        tol["pairwise_drop"],
    )
    _lower_pct(
        "Latency p95 (ms)",
        current["telemetry"].get("p95_ms"),
        baseline["telemetry"].get("p95_ms"),
        tol["latency_p95_pct_increase"],
    )
    _lower_pct(
        "Total Cost (USD)",
        current["telemetry"].get("total_cost_usd"),
        baseline["telemetry"].get("total_cost_usd"),
        tol["cost_pct_increase"],
    )
    return checks


def evaluate_snapshot(
    snapshot: dict[str, Any],
    gt_data: dict[str, Any],
    labels_data: dict[str, dict[str, int]],
    all_project_jobs: set[str] | None = None,
) -> dict[str, Any]:
    gt_section = snapshot.get("gt") or {}
    pair_preds = {p["id"]: p for p in gt_section.get("pair_results", []) if "id" in p}
    scores_by_cv_job = gt_section.get("scores_by_cv_job", {})
    gt_runs = gt_section.get("runs", [])

    y_true: list[str] = []
    y_pred: list[str] = []
    case_results: list[dict[str, Any]] = []
    by_case_type: dict[str, dict[str, int]] = {}

    for pair in gt_data.get("pairs", []):
        pid = pair["id"]
        pred = pair_preds.get(pid)
        if pred is None:
            continue
        ctype = pair.get("case_type", "normal")
        skill_checks = []
        pred_skills = pred.get("skill_verdicts") or {}
        req_statuses = pred.get("requirement_statuses") or {}
        for sk_name, exp_cls in (pair.get("skill_truth") or {}).items():
            raw_v = pred_skills.get(sk_name)
            req_st = req_statuses.get(sk_name)
            if not req_st:
                for r_txt, r_st in req_statuses.items():
                    if sk_name.lower() in r_txt.lower() and str(r_st).lower() == "unclear":
                        req_st = "unclear"
                        break
            pred_cls = map_verdict_to_4class(raw_v, req_st)
            y_true.append(exp_cls)
            y_pred.append(pred_cls)
            skill_checks.append({"skill": sk_name, "expected": exp_cls, "predicted": pred_cls})

        exp_out, act_out = pair.get("expected_outcome"), pred.get("outcome")
        exp_rng, act_score = pair.get("expected_score_range"), pred.get("score")
        passed = (
            (exp_out == act_out if exp_out else True)
            and (
                exp_rng[0] <= act_score <= exp_rng[1]
                if (exp_rng and act_score is not None)
                else True
            )
            and all(s["expected"] == s["predicted"] for s in skill_checks)
            and not pred.get("error")
        )
        bucket = by_case_type.setdefault(ctype, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if passed:
            bucket["passed"] += 1

        case_results.append(
            {
                "id": pid,
                "case_type": ctype,
                "expected_outcome": exp_out,
                "actual_outcome": act_out,
                "expected_score_range": exp_rng,
                "actual_score": act_score,
                "skill_checks": skill_checks,
                "passed": passed,
                "error": pred.get("error"),
            }
        )

    classification = compute_classification_metrics(y_true, y_pred)
    rankings_by_job, skipped_cvs, skipped_jobs = build_jd_applicant_rankings(
        labels_by_cv=labels_data,
        scores_by_cv_job=scores_by_cv_job,
        all_known_jobs=all_project_jobs,
    )

    per_jd: dict[str, dict[str, Any]] = {}
    for jid, grades_map in rankings_by_job.items():
        ordered = sorted(
            grades_map.keys(),
            key=lambda cid: float((scores_by_cv_job.get(cid) or {}).get(jid, 0.0)),
            reverse=True,
        )
        metrics = compute_ranking_metrics(ordered, grades_map, k=5)
        per_jd[jid] = {**metrics, "predicted_order": ordered, "grades": grades_map}
        inversions = [
            (a, b)
            for idx_b, b in enumerate(ordered)
            for a in ordered[idx_b + 1 :]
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

    ranking_summary = (
        {
            "jds_evaluated": len(per_jd),
            "mean_ndcg_at_5": round(float(np.mean([r["ndcg_at_k"] for r in per_jd.values()])), 4),
            "mean_mrr": round(float(np.mean([r["mrr"] for r in per_jd.values()])), 4),
            "mean_kendall_tau": round(
                float(np.mean([r["kendall_tau"] for r in per_jd.values()])), 4
            ),
            "mean_spearman_rho": round(
                float(np.mean([r["spearman_rho"] for r in per_jd.values()])), 4
            ),
            "mean_pairwise_accuracy": round(
                float(np.mean([r["pairwise_accuracy"] for r in per_jd.values()])), 4
            ),
            "per_jd": per_jd,
        }
        if per_jd
        else {
            "jds_evaluated": 0,
            "mean_ndcg_at_5": 0.0,
            "mean_mrr": 0.0,
            "mean_kendall_tau": 0.0,
            "mean_spearman_rho": 0.0,
            "mean_pairwise_accuracy": 0.0,
            "per_jd": {},
        }
    )

    telemetry = compute_telemetry_summary(gt_runs)
    failures = analyze_failures(case_results)
    uc3_cases = snapshot.get("uc3_cases")

    cases_ok = True if not uc3_cases else bool(uc3_cases.get("all_pass", False))
    gt_ok = True if not case_results else (classification["accuracy"] >= 0.75)
    overall_pass = cases_ok and gt_ok

    total_cases = (
        len([c for c in case_results if c.get("case_type") != "ranking"])
        + ranking_summary["jds_evaluated"]
        + (uc3_cases.get("total_count", 0) if uc3_cases else 0)
    )

    return {
        "date": snapshot.get("generated_at_utc") or datetime.now(UTC).isoformat(),
        "llm_model": snapshot.get("llm_model", "unknown"),
        "git_sha": snapshot.get("git_sha", "unknown"),
        "orchestrator": snapshot.get("orchestrator", "multi_agent"),
        "total_cases": total_cases,
        "overall_status": "PASS" if overall_pass else "FAIL",
        "uc3_cases": uc3_cases,
        "classification": classification,
        "ranking": ranking_summary,
        "by_case_type": by_case_type,
        "telemetry": telemetry,
        "skipped": {"unlabeled_cvs": skipped_cvs, "unlabeled_jobs": skipped_jobs},
        "failures": failures,
    }


def render_evaluation_markdown(
    eval_report: dict[str, Any],
    baseline_report: dict[str, Any] | None = None,
    regressions: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        "# UC3 Intelligent Applicant Ranking — Automated Evaluation Report",
        "",
        f"- **Date:** {eval_report['date']}",
        f"- **LLM Model:** `{eval_report['llm_model']}`",
        f"- **Git Commit:** `{eval_report['git_sha']}`",
        f"- **Orchestrator:** `{eval_report['orchestrator']}`",
        f"- **Total Cases:** {eval_report['total_cases']}",
        f"- **Overall Status:** {eval_report['overall_status']}",
        "",
        "---",
        "",
    ]

    uc3_cases = eval_report.get("uc3_cases")
    if uc3_cases:
        lines.extend(
            [
                f"## 1. UC3 Trace & Eval Cases ({uc3_cases['passed_count']}/{uc3_cases['total_count']} Passed)",
                "",
                "| Case ID | Category | Status | Details |",
                "| :--- | :--- | :--- | :--- |",
            ]
        )
        for c in uc3_cases.get("cases", []):
            lines.append(
                f"| `{c['id']}` | `{c['category']}` | **{'PASS' if c['passed'] else 'FAIL'}** | {c['details']} |"
            )
        lines.extend(["", "---", ""])

    cls = eval_report["classification"]
    lines.extend(
        [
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
        lines.append(
            f"| `{t}` | "
            + " | ".join(str(cls["confusion_matrix"][t][p]) for p in FOUR_CLASS_LABELS)
            + " |"
        )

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
            lines.append(
                f"| `{jid[-4:]}` | {jm['ndcg_at_k']:.3f} | {jm['mrr']:.3f} | {jm['kendall_tau']:.3f} | {jm['spearman_rho']:.3f} | {jm['pairwise_accuracy']:.3f} | `{' > '.join(jm['predicted_order'][:5])}` |"
            )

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
        for ctype, st in sorted(eval_report["by_case_type"].items()):
            rate = (st["passed"] / st["total"] * 100.0) if st["total"] else 0.0
            lines.append(f"| `{ctype}` | {st['total']} | {st['passed']} | {rate:.1f}% |")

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

    lines.extend(["", "---", "*Report auto-generated by `evals/uc3/evaluator.py` (Task 66).*"])
    return "\n".join(lines) + "\n"


def _next_versioned_path(path: Path) -> Path:
    stem = re.sub(r"_v\d+$", "", path.stem)
    v = 1
    while True:
        cand = path.parent / f"{stem}_v{v}{path.suffix}"
        if not cand.exists():
            return cand
        v += 1


def main() -> None:
    parser = argparse.ArgumentParser(
        description="UC3 Automated Evaluator & Report Exporter (Task 66)"
    )
    parser.add_argument("--input", required=True, help="Path to UC3 JSON snapshot")
    parser.add_argument(
        "--baseline", default="", help="Optional baseline JSON snapshot for regression check"
    )
    parser.add_argument("--ground-truth", default=str(DEFAULT_GT_PATH))
    parser.add_argument("--labels", default="")
    parser.add_argument("--output", default="evals/uc3/report_uc3.md")
    args = parser.parse_args()

    in_path = Path(args.input) if Path(args.input).is_absolute() else REPO_ROOT / args.input
    snapshot = json.loads(in_path.read_text(encoding="utf-8"))

    gt_path = (
        Path(args.ground_truth)
        if Path(args.ground_truth).is_absolute()
        else REPO_ROOT / args.ground_truth
    )
    gt_data = yaml.safe_load(gt_path.read_text(encoding="utf-8")) or {}

    lbl_path = (
        Path(args.labels)
        if args.labels
        else (REPO_ROOT / gt_data.get("labels_source", "evals/uc4/labels.yaml"))
    )
    if not lbl_path.is_absolute():
        lbl_path = REPO_ROOT / lbl_path
    labels_data = yaml.safe_load(lbl_path.read_text(encoding="utf-8")) or {}

    proj_path = REPO_ROOT / gt_data.get(
        "projects_source", "app/features/job_match/mock/core_projects.json"
    )
    all_jobs = (
        {
            j["id"]
            for p in json.loads(proj_path.read_text(encoding="utf-8"))
            for j in p.get("jobs", [])
        }
        if proj_path.exists()
        else set()
    )

    cur_eval = evaluate_snapshot(snapshot, gt_data, labels_data, all_project_jobs=all_jobs)
    base_eval = None
    regs = None
    if args.baseline:
        b_path = (
            Path(args.baseline) if Path(args.baseline).is_absolute() else REPO_ROOT / args.baseline
        )
        base_eval = evaluate_snapshot(
            json.loads(b_path.read_text(encoding="utf-8")),
            gt_data,
            labels_data,
            all_project_jobs=all_jobs,
        )
        regs = detect_regressions(cur_eval, base_eval)

    out_path = Path(args.output) if Path(args.output).is_absolute() else REPO_ROOT / args.output
    out_path = _next_versioned_path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_evaluation_markdown(cur_eval, base_eval, regs), encoding="utf-8")
    print(f"UC3 Task 66 evaluation report written to: {out_path}")


if __name__ == "__main__":
    main()
