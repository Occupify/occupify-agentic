import json
from pathlib import Path

import yaml

from evals.uc3.evaluator import (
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
GT_PATH = REPO_ROOT / "evals" / "uc3" / "ground_truth.yaml"
LABELS_PATH = REPO_ROOT / "evals" / "uc4" / "labels.yaml"
PROJECTS_PATH = REPO_ROOT / "app" / "features" / "job_match" / "mock" / "core_projects.json"


def test_uc3_ground_truth_yaml_integrity():
    gt = yaml.safe_load(GT_PATH.read_text(encoding="utf-8"))
    projects = json.loads(PROJECTS_PATH.read_text(encoding="utf-8"))
    known_jobs = {j["id"] for p in projects for j in p.get("jobs", [])}

    assert len(gt["jds"]) >= 10
    for jid, jmeta in gt["jds"].items():
        assert jid in known_jobs
        assert len(jmeta["required_skills"]) > 0

    assert len(gt["batches"]) >= 5
    for b in gt["batches"]:
        assert b["job_id"] in gt["jds"]
        for cid in b["applicants"]:
            assert cid in gt["cvs"]

    seen_classes = set()
    seen_types = set()
    for p in gt["pairs"]:
        assert p["cv_id"] in gt["cvs"]
        assert p["job_id"] in gt["jds"]
        seen_types.add(p["case_type"])
        for cls_lbl in (p.get("skill_truth") or {}).values():
            assert cls_lbl in FOUR_CLASS_LABELS
            seen_classes.add(cls_lbl)
    assert seen_classes == set(FOUR_CLASS_LABELS)
    assert seen_types == {"normal", "edge", "error", "prompt_injection"}


def test_uc3_evaluator_metrics_and_markdown_export():
    assert map_verdict_to_4class("exact") == "Matched"
    assert map_verdict_to_4class("inferred") == "Partial"
    assert map_verdict_to_4class("missing", req_status="unclear") == "Uncertain"

    cls = compute_classification_metrics(
        ["Matched", "Partial", "Missing", "Uncertain"],
        ["Matched", "Partial", "Missing", "Uncertain"],
    )
    assert cls["accuracy"] == 1.0
    assert cls["macro_f1"] == 1.0

    rk = compute_ranking_metrics(["cv-a", "cv-b", "cv-e"], {"cv-a": 3, "cv-b": 1, "cv-e": 0}, k=3)
    assert rk["ndcg_at_k"] == 1.0
    assert rk["kendall_tau"] == 1.0

    labels = yaml.safe_load(LABELS_PATH.read_text(encoding="utf-8"))
    projects = json.loads(PROJECTS_PATH.read_text(encoding="utf-8"))
    all_jobs = {j["id"] for p in projects for j in p.get("jobs", [])}
    scores_map = {
        "cv-a": {"b1000000-0000-0000-0000-000000000301": 86.0},
        "cv-e": {"b1000000-0000-0000-0000-000000000301": 12.0},
        "not-a-cv": {"b1000000-0000-0000-0000-000000000301": 0.0},
    }
    rankings, skipped_cvs, skipped_jobs = build_jd_applicant_rankings(labels, scores_map, all_jobs)
    assert skipped_cvs == ["not-a-cv"]
    assert "b1000000-0000-0000-0000-000000000301" in rankings
    assert "b1000000-0000-0000-0000-000000001501" in skipped_jobs

    tel = compute_telemetry_summary(
        [{"duration_ms": 1500.0, "tokens_in": 5000, "tokens_out": 800, "cost_usd": 0.001}]
    )
    assert tel["total_cost_usd"] == 0.001

    fails = analyze_failures(
        [
            {
                "id": "f1",
                "case_type": "normal",
                "expected_outcome": "OK",
                "actual_outcome": "NO_MATCH",
            }
        ]
    )
    assert fails["by_mode"]["outcome_mismatch"] == 1

    gt = yaml.safe_load(GT_PATH.read_text(encoding="utf-8"))
    snap = {
        "orchestrator": "multi_agent",
        "llm_model": "glm-4.5-air",
        "git_sha": "abc1234",
        "generated_at_utc": "2026-11-29T01:40:00Z",
        "uc3_cases": {"all_pass": True, "passed_count": 7, "total_count": 7, "cases": []},
        "gt": {
            "pair_results": [
                {
                    "id": "gt-norm-cva-java",
                    "cv_id": "cv-a",
                    "job_id": "b1000000-0000-0000-0000-000000000301",
                    "outcome": "OK",
                    "score": 86.0,
                    "skill_verdicts": {
                        "Java": "exact",
                        "Spring Boot": "exact",
                        "PostgreSQL": "exact",
                        "RESTful API": "exact",
                    },
                    "requirement_statuses": {},
                }
            ],
            "scores_by_cv_job": scores_map,
            "runs": [
                {"duration_ms": 12000.0, "tokens_in": 15000, "tokens_out": 2000, "cost_usd": 0.0024}
            ],
        },
    }
    report = evaluate_snapshot(snap, gt, labels, all_jobs)
    regs = detect_regressions(report, report)
    md = render_evaluation_markdown(report, report, regs)
    assert "- **Date:** 2026-11-29T01:40:00Z" in md
    assert "- **LLM Model:** `glm-4.5-air`" in md
    assert "- **Overall Status:** PASS" in md
    assert "Skipped (Unlabeled) CVs & JDs" in md
