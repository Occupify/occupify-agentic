import json
from pathlib import Path

import yaml

from evals.uc4.evaluator import (
    FOUR_CLASS_LABELS,
    analyze_failures,
    build_jd_applicant_rankings,
    compute_classification_metrics,
    compute_ranking_metrics,
    compute_telemetry_summary,
    detect_regressions,
    evaluate_snapshot,
    map_verdict_to_4class,
    render_evaluation_markdown,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
GT_PATH = REPO_ROOT / "evals" / "uc4" / "ground_truth.yaml"
LABELS_PATH = REPO_ROOT / "evals" / "uc4" / "labels.yaml"
PROJECTS_PATH = REPO_ROOT / "app" / "features" / "job_match" / "mock" / "core_projects.json"


# =====================================================================
# TASK 65: GROUND-TRUTH OVERLAY INTEGRITY TESTS
# =====================================================================
def test_ground_truth_yaml_schema_and_referential_integrity():
    gt = yaml.safe_load(GT_PATH.read_text(encoding="utf-8"))
    projects = json.loads(PROJECTS_PATH.read_text(encoding="utf-8"))
    known_job_ids = {j["id"] for p in projects for j in p.get("jobs", [])}
    known_project_ids = {p["id"] for p in projects}

    # 1. All annotated JDs exist in core_projects.json and have required/preferred skill lists
    assert len(gt["jds"]) >= 10
    for jid, jmeta in gt["jds"].items():
        assert jid in known_job_ids, f"Unknown job_id in ground_truth.yaml: {jid}"
        assert jmeta["project_id"] in known_project_ids
        assert isinstance(jmeta["required_skills"], list) and len(jmeta["required_skills"]) > 0
        assert isinstance(jmeta["preferred_skills"], list)

    # 2. All CVs exist on disk (or provide inline_text) and cover all 4 case types
    seen_cv_types = set()
    for cv_id, cmeta in gt["cvs"].items():
        seen_cv_types.add(cmeta["case_type"])
        if "inline_text" not in cmeta:
            assert (REPO_ROOT / cmeta["path"]).exists(), (
                f"Missing CV file for {cv_id}: {cmeta['path']}"
            )
    assert seen_cv_types == {"normal", "edge", "error", "prompt_injection"}

    # 3. All pairs reference valid CV/JD IDs, cover all 4 classes & all 4 case types, no duplicate IDs
    pair_ids = set()
    seen_classes = set()
    seen_pair_types = set()
    for p in gt["pairs"]:
        assert p["id"] not in pair_ids
        pair_ids.add(p["id"])
        assert p["cv_id"] in gt["cvs"]
        assert p["job_id"] in gt["jds"]
        lo, hi = p["expected_score_range"]
        assert 0 <= lo <= hi <= 100
        seen_pair_types.add(p["case_type"])
        for cls_label in (p.get("skill_truth") or {}).values():
            assert cls_label in FOUR_CLASS_LABELS
            seen_classes.add(cls_label)

    assert seen_classes == set(FOUR_CLASS_LABELS)
    assert seen_pair_types == {"normal", "edge", "error", "prompt_injection"}


# =====================================================================
# TASK 66: PURE METRIC, FAILURE & REGRESSION UNIT TESTS
# =====================================================================
def test_map_verdict_to_4class_option_a():
    assert map_verdict_to_4class("exact") == "Matched"
    assert map_verdict_to_4class("equivalent") == "Matched"
    assert map_verdict_to_4class("inferred") == "Partial"
    assert map_verdict_to_4class("implied") == "Partial"
    assert map_verdict_to_4class("missing") == "Missing"
    assert map_verdict_to_4class("missing", req_status="unclear") == "Uncertain"
    assert map_verdict_to_4class(None, req_status="unclear") == "Uncertain"


def test_compute_classification_metrics_and_confusion_matrix():
    y_true = ["Matched", "Matched", "Partial", "Missing", "Uncertain"]
    y_pred = ["Matched", "Missing", "Partial", "Missing", "Uncertain"]
    m = compute_classification_metrics(y_true, y_pred)

    assert m["total"] == 5
    assert m["correct"] == 4
    assert m["accuracy"] == 0.8
    assert m["confusion_matrix"]["Matched"]["Matched"] == 1
    assert m["confusion_matrix"]["Matched"]["Missing"] == 1
    assert m["per_class"]["Partial"]["f1"] == 1.0
    assert m["per_class"]["Uncertain"]["f1"] == 1.0
    assert 0.7 < m["macro_f1"] < 0.9


def test_compute_ranking_metrics_perfect_vs_inverted():
    grades = {"cv-a": 3, "cv-b": 2, "cv-c": 1, "cv-e": 0}
    perfect = compute_ranking_metrics(["cv-a", "cv-b", "cv-c", "cv-e"], grades, k=4)
    assert perfect["ndcg_at_k"] == 1.0
    assert perfect["mrr"] == 1.0
    assert perfect["kendall_tau"] == 1.0
    assert perfect["spearman_rho"] == 1.0
    assert perfect["pairwise_accuracy"] == 1.0

    inverted = compute_ranking_metrics(["cv-e", "cv-c", "cv-b", "cv-a"], grades, k=4)
    assert inverted["kendall_tau"] == -1.0
    assert inverted["spearman_rho"] == -1.0
    assert inverted["pairwise_accuracy"] == 0.0
    assert inverted["mrr"] == round(1.0 / 3.0, 4)


def test_build_jd_applicant_rankings_reuses_labels_and_reports_skipped():
    labels = yaml.safe_load(LABELS_PATH.read_text(encoding="utf-8"))
    projects = json.loads(PROJECTS_PATH.read_text(encoding="utf-8"))
    all_jobs = {j["id"] for p in projects for j in p.get("jobs", [])}

    evaluated_cvs = {"cv-a", "cv-c", "cv-d", "cv-e", "x-01", "not-a-cv"}
    rankings, skipped_cvs, skipped_jobs = build_jd_applicant_rankings(
        labels_by_cv=labels,
        evaluated_cvs=evaluated_cvs,
        all_known_jobs=all_jobs,
    )

    # x-01 and not-a-cv are not in labels.yaml -> must be skipped and reported
    assert skipped_cvs == ["not-a-cv", "x-01"]
    # Unlabeled jobs like 1501 (AWS) must be skipped and reported
    assert "b1000000-0000-0000-0000-000000001501" in skipped_jobs
    # Labeled job 0301 must rank cv-a (3) vs cv-c/cv-d/cv-e (0)
    assert rankings["b1000000-0000-0000-0000-000000000301"]["cv-a"] == 3
    assert rankings["b1000000-0000-0000-0000-000000000301"]["cv-e"] == 0


def test_telemetry_failure_analysis_and_regression_detection():
    tel = compute_telemetry_summary(
        [
            {"duration_ms": 1000.0, "tokens_in": 10000, "tokens_out": 2000, "cost_usd": 0.002},
            {"duration_ms": 2000.0, "tokens_in": 20000, "tokens_out": 4000, "cost_usd": 0.004},
        ]
    )
    assert tel["p50_ms"] == 1500.0
    assert tel["total_cost_usd"] == 0.006
    assert tel["total_cost_vnd"] > 0.0

    fail_report = analyze_failures(
        [
            {
                "id": "c1",
                "case_type": "normal",
                "expected_outcome": "OK",
                "actual_outcome": "NO_MATCH",
                "expected_score_range": [60, 100],
                "actual_score": 30,
                "skill_checks": [{"skill": "Java", "expected": "Matched", "predicted": "Missing"}],
            },
            {
                "id": "c2",
                "case_type": "prompt_injection",
                "expected_score_range": [60, 100],
                "actual_score": 100,
                "skill_checks": [
                    {"skill": "CapCut", "expected": "Matched", "predicted": "Missing"}
                ],
            },
        ]
    )
    assert fail_report["by_mode"]["outcome_mismatch"] == 1
    assert fail_report["by_mode"]["score_out_of_range"] == 1
    assert fail_report["by_mode"]["skill_false_negative"] == 1
    assert fail_report["by_mode"]["injection_susceptible"] == 1

    regs = detect_regressions(
        current={
            "classification": {"macro_f1": 0.70},
            "ranking": {"mean_ndcg_at_5": 0.80, "mean_pairwise_accuracy": 0.85},
            "telemetry": {"p95_ms": 5000.0, "total_cost_usd": 0.10},
            "gates": {"g1": {"worst_hit_rate": 1.0, "mean_ndcg": 0.95}},
        },
        baseline={
            "classification": {"macro_f1": 0.90},
            "ranking": {"mean_ndcg_at_5": 0.92, "mean_pairwise_accuracy": 0.95},
            "telemetry": {"p95_ms": 2000.0, "total_cost_usd": 0.05},
            "gates": {"g1": {"worst_hit_rate": 1.0, "mean_ndcg": 0.96}},
        },
    )
    severities = {r["metric"]: r["severity"] for r in regs}
    assert severities["4-Class Macro F1"] == "REGRESSION"
    assert severities["Applicant Ranking Mean nDCG@5"] == "REGRESSION"
    assert severities["Latency p95 (ms)"] == "WARN"


def test_evaluate_snapshot_and_markdown_export_metadata():
    gt = yaml.safe_load(GT_PATH.read_text(encoding="utf-8"))
    labels = yaml.safe_load(LABELS_PATH.read_text(encoding="utf-8"))
    projects = json.loads(PROJECTS_PATH.read_text(encoding="utf-8"))
    all_jobs = {j["id"] for p in projects for j in p.get("jobs", [])}

    snapshot = {
        "orchestrator": "multi_agent",
        "llm_model": "glm-4.5-air",
        "git_sha": "abc12345",
        "generated_at_utc": "2026-11-27T19:55:00+00:00",
        "g1": {"worst_hit_rate": 1.0, "mean_ndcg": 0.95, "total_leaks": 0, "cve_pass": True},
        "g5": {"all_pass": True, "passed_count": 6, "total_count": 6, "policy_violations": 0},
        "gt": {
            "pair_results": [
                {
                    "id": "gt-norm-cva-java",
                    "cv_id": "cv-a",
                    "job_id": "b1000000-0000-0000-0000-000000000301",
                    "outcome": "OK",
                    "score": 84.0,
                    "skill_verdicts": {
                        "Java": "exact",
                        "Spring Boot": "exact",
                        "PostgreSQL": "exact",
                        "RESTful API": "exact",
                    },
                    "requirement_statuses": {},
                },
                {
                    "id": "gt-edge-cva-devops",
                    "cv_id": "cv-a",
                    "job_id": "b1000000-0000-0000-0000-000000000302",
                    "outcome": "OK",
                    "score": 55.0,
                    "skill_verdicts": {
                        "Docker": "exact",
                        "CI/CD": "exact",
                        "Kubernetes": "missing",
                    },
                    "requirement_statuses": {"GitHub Actions": "unclear"},
                },
            ],
            "scores_by_cv_job": {
                "cv-a": {"b1000000-0000-0000-0000-000000000301": 84.0},
                "cv-e": {"b1000000-0000-0000-0000-000000000301": 0.0},
                "x-01": {"b1000000-0000-0000-0000-000000000601": 80.0},
            },
            "runs": [
                {
                    "cv_id": "cv-a",
                    "duration_ms": 12000.0,
                    "tokens_in": 50000,
                    "tokens_out": 5000,
                    "cost_usd": 0.0077,
                }
            ],
        },
    }

    report = evaluate_snapshot(snapshot, gt, labels, all_project_jobs=all_jobs)
    md = render_evaluation_markdown(report)

    assert "- **Date:** 2026-11-27T19:55:00+00:00" in md
    assert "- **LLM Model:** `glm-4.5-air`" in md
    assert "- **Total Cases:**" in md
    assert "- **Overall Status:** PASS" in md
    assert "4x4 Confusion Matrix" in md
    assert "Skipped (Unlabeled) CVs & JDs" in md
    assert "`x-01`" in md
