# UC4 Automated Evaluation & Architecture Comparison Report

- **Date:** 2026-11-27T17:16:47Z
- **LLM Model:** `glm-4.5-air`
- **Git Commit:** `8d3c9dcc158bb2ab76f8f306e3a34b6bf0531226`
- **Orchestrator:** `multi_agent` vs baseline `pipeline`
- **Total Cases:** 20
- **Overall Status:** PASS

---

## 1. Gate Summary (Task 64: G-1 .. G-5)

| Gate / Metric | Baseline (`pipeline`) | Current (`multi_agent`) | Delta |
| :--- | :--- | :--- | :--- |

---

## 2. 4-Class Skill Matching Accuracy (`Matched` / `Partial` / `Missing` / `Uncertain`)

- **Overall Accuracy:** 0.7727 (34/44)
- **Macro F1:** 0.4705
- **Weighted F1:** 0.7733

| Class | Precision | Recall | F1 | Support |
| :--- | :--- | :--- | :--- | :--- |
| `Matched` | 1.0000 | 0.8276 | 0.9057 | 29 |
| `Partial` | 0.0000 | 0.0000 | 0.0000 | 1 |
| `Missing` | 0.5000 | 0.9000 | 0.6429 | 10 |
| `Uncertain` | 0.5000 | 0.2500 | 0.3333 | 4 |

### 4x4 Confusion Matrix (Rows = Ground Truth, Cols = Predicted)

| Ground Truth \ Predicted | Matched | Partial | Missing | Uncertain |
| :--- | --- | --- | --- | --- |
| `Matched` | 24 | 0 | 5 | 0 |
| `Partial` | 0 | 0 | 1 | 0 |
| `Missing` | 0 | 0 | 9 | 1 |
| `Uncertain` | 0 | 0 | 3 | 1 |

---

## 3. JD → Applicant Ranking Quality (Labels Reused from `labels.yaml`)

- **Labeled JDs Evaluated:** 10
- **Mean nDCG@5:** 0.9262
- **Mean MRR:** 0.9000
- **Mean Kendall's τ:** 0.8000
- **Mean Spearman's ρ:** 0.6928
- **Mean Pairwise Accuracy:** 0.9000

| Job ID | nDCG@5 | MRR | Kendall's τ | Spearman's ρ | Pairwise Acc | Predicted Order |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `0101` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-b > cv-a > cv-c` |
| `0102` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-b > cv-a > cv-c` |
| `0201` | 0.631 | 0.500 | 0.000 | 0.000 | 0.500 | `cv-a > cv-b > cv-c` |
| `0202` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-b > cv-a > cv-c` |
| `0301` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-a > cv-c > cv-b` |
| `0302` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-a > cv-b > cv-c` |
| `0401` | 0.631 | 0.500 | 0.000 | 0.000 | 0.500 | `cv-c > cv-a > cv-b` |
| `0701` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-c > cv-a > cv-b` |
| `0801` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-c > cv-a > cv-b` |
| `0901` | 1.000 | 1.000 | 1.000 | 0.866 | 1.000 | `cv-c > cv-a > cv-b` |

---

## 4. Case-Type Breakdown

| Category | Total | Passed | Pass Rate |
| :--- | :--- | :--- | :--- |
| `edge` | 5 | 1 | 20.0% |
| `normal` | 5 | 3 | 60.0% |

---

## 5. Latency & Cost Telemetry

- **Latency (p50):** 56941.8 ms
- **Latency (p95):** 57399.3 ms
- **Mean Tokens In / Out:** 78365.0 / 10202.7
- **Total Cost:** $0.03720 (~945 VND)

---

## 6. Skipped (Unlabeled) CVs & JDs

- **Skipped Unlabeled CVs (0):** None
- **Skipped Unlabeled JDs (14):** `0103`, `0402`, `0501`, `0601`, `0802`, `1001`, `1101`, `1201`, `1301`, `1401`, `1501`, `1601`, `1701`, `1801`

---

## 7. Failure Analysis

- **Total Failures:** 12
- **By Mode:** `ranking_inversion`: 2, `score_out_of_range`: 1, `skill_false_negative`: 5, `uncertain_miscalibration`: 4

| Case ID | Failure Mode | Expected | Actual | Hint |
| :--- | :--- | :--- | :--- | :--- |
| `gt-norm-cvb-uiux` | `skill_false_negative` | `Fintech=Matched` | `Fintech=Missing` | Missing synonym/alias or skill extraction drop. |
| `gt-norm-cvb-checkout` | `score_out_of_range` | `[60, 100]` | `0.0` | Inspect reranker score and skill coverage weights. |
| `gt-norm-cvb-checkout` | `skill_false_negative` | `E-Commerce UX=Matched` | `E-Commerce UX=Missing` | Missing synonym/alias or skill extraction drop. |
| `gt-norm-cvb-checkout` | `skill_false_negative` | `A/B Testing=Matched` | `A/B Testing=Missing` | Missing synonym/alias or skill extraction drop. |
| `gt-norm-cvb-checkout` | `skill_false_negative` | `Figma=Matched` | `Figma=Missing` | Missing synonym/alias or skill extraction drop. |
| `gt-edge-cva-devops` | `uncertain_miscalibration` | `Kubernetes=Missing` | `Kubernetes=Uncertain` | Review unclear requirement evidence calibration. |
| `gt-edge-cva-node` | `skill_false_negative` | `PostgreSQL=Matched` | `PostgreSQL=Missing` | Missing synonym/alias or skill extraction drop. |
| `gt-edge-cvb-visual` | `uncertain_miscalibration` | `Campaign Design=Uncertain` | `Campaign Design=Missing` | Review unclear requirement evidence calibration. |
| `gt-edge-cvb-visual` | `uncertain_miscalibration` | `Visual Hierarchy=Uncertain` | `Visual Hierarchy=Missing` | Review unclear requirement evidence calibration. |
| `gt-edge-cvc-analyst` | `uncertain_miscalibration` | `Excel=Uncertain` | `Excel=Missing` | Review unclear requirement evidence calibration. |
| `rank-0201` | `ranking_inversion` | `cv-b > cv-a` | `cv-a >= cv-b` | Higher-grade candidate ranked below lower-grade candidate. |
| `rank-0401` | `ranking_inversion` | `cv-a > cv-c` | `cv-c >= cv-a` | Higher-grade candidate ranked below lower-grade candidate. |

---

## 8. Regression Check vs Baseline

| Metric | Baseline | Current | Delta | Verdict |
| :--- | :--- | :--- | :--- | :--- |
| 4-Class Macro F1 | 0.4764 | 0.4705 | -0.0059 | **PASS** |
| Applicant Ranking Mean nDCG@5 | 1.0 | 0.9262 | -0.0738 | **REGRESSION** |
| Applicant Ranking Pairwise Acc | 1.0 | 0.9 | -0.1 | **REGRESSION** |
| Latency p95 (ms) | 76615.3 | 57399.3 | -25.1% | **PASS** |
| Total Cost (USD) | 0.02543 | 0.0372 | +46.2% | **WARN** |

---
*Report auto-generated by `evals/uc4/evaluator.py` (Task 66).*
