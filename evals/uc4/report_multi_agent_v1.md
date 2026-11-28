# UC4 CV-Job Matching Evaluation Report (v2 / v3)

**Date:** 2026-11-27 17:16:47 UTC  
**Git Commit:** `8d3c9dcc158bb2ab76f8f306e3a34b6bf0531226`  
**Overall Verdict:** 🟢 PASS  
**Orchestrator:** `multi_agent`  
**Mode:** Fresh run, no cache  

---

## 1. Executive Summary & Gates Table (Plan v3 §5 & §8.1)

| Gate / Scope | Metric | Target Threshold | Actual Result | Status |
| :--- | :--- | :--- | :--- | :--- |

---

## 6. 50 Sampled Silver Labels (Human Reviewer Audit)

Sampled from `evals/uc4/data/labels_sample_50.yaml` for owner audit. Approval column is left empty for reviewer verification.

| # | Persona | Job ID | Job Title | Family | Seniority | Grade | Hard Neg? | Owner Verification |
|---|---|---|---|---|---|---|---|---|
| 1 | `p-07` | `g027-j01` | Entry Ui Ux Specialist | ui_ux | ENTRY | 1 | No | |
| 2 | `cv-c` | `g164-j03` | Entry Data Ai Specialist | data_ai | ENTRY | 1 | No | |
| 3 | `l-07` | `g207-j03` | Expert Ui Ux Specialist | ui_ux | EXPERT | 1 | No | |
| 4 | `l-03` | `g072-j04` | Intermediate Frontend Specialist | frontend | INTERMEDIATE | 1 | No | |
| 5 | `p-12` | `g222-j04` | Expert Frontend Specialist | frontend | EXPERT | 1 | No | |
| 6 | `p-06` | `g089-j02` | Expert Finance Accounting Specialis | finance_accounting | EXPERT | 1 | No | |
| 7 | `p-04` | `g092-j01` | Expert Frontend Specialist | frontend | EXPERT | 1 | No | |
| 8 | `p-12` | `g231-j03` | Intermediate Backend Specialist | backend | INTERMEDIATE | 1 | No | |
| 9 | `p-01` | `g105-j01` | Expert Devops Cloud Specialist | devops_cloud | EXPERT | 1 | No | |
| 10 | `p-12` | `g235-j02` | Expert Devops Cloud Specialist | devops_cloud | EXPERT | 1 | No | |
| 11 | `p-08` | `g241-j02` | Intermediate Backend Specialist | backend | INTERMEDIATE | 1 | No | |
| 12 | `cv-d` | `g001-j03` | React Native & JS Developer | frontend | INTERMEDIATE | 1 | Yes | |
| 13 | `cv-h` | `g033-j02` | Expert Mobile Specialist | mobile | EXPERT | 1 | No | |
| 14 | `x-01` | `g077-j01` | Expert Ui Ux Specialist | ui_ux | EXPERT | 1 | No | |
| 15 | `p-12` | `g007-j01` | Lập trình viên C/C++ Nhúng | backend | ENTRY | 1 | Yes | |
| 16 | `l-04` | `g044-j03` | Intermediate Data Ai Specialist | data_ai | INTERMEDIATE | 1 | No | |
| 17 | `p-05` | `g140-j01` | Entry Admin Va Specialist | admin_va | ENTRY | 1 | No | |
| 18 | `p-06` | `g198-j04` | Intermediate Marketing Content Spec | marketing_content | INTERMEDIATE | 1 | No | |
| 19 | `p-06` | `g170-j03` | Intermediate Admin Va Specialist | admin_va | INTERMEDIATE | 1 | No | |
| 20 | `cv-d` | `g057-j01` | Entry Ui Ux Specialist | ui_ux | ENTRY | 1 | No | |
| 21 | `l-08` | `g003-j04` | Print & Banner Graphic Designer | ui_ux | EXPERT | 1 | Yes | |
| 22 | `p-08` | `g007-j03` | Java Spring Boot Developer | backend | EXPERT | 1 | Yes | |
| 23 | `p-12` | `g234-j02` | Intermediate Data Ai Specialist | data_ai | INTERMEDIATE | 1 | No | |
| 24 | `p-06` | `g078-j04` | Entry Marketing Content Specialist | marketing_content | ENTRY | 1 | No | |
| 25 | `l-04` | `g122-j03` | Intermediate Frontend Specialist | frontend | INTERMEDIATE | 1 | No | |
| 26 | `p-05` | `g237-j02` | Expert Ui Ux Specialist | ui_ux | EXPERT | 1 | No | |
| 27 | `l-08` | `g112-j03` | Intermediate Frontend Specialist | frontend | INTERMEDIATE | 1 | No | |
| 28 | `l-02` | `g251-j02` | Expert Backend Specialist | backend | EXPERT | 1 | No | |
| 29 | `l-03` | `g104-j04` | Intermediate Data Ai Specialist | data_ai | INTERMEDIATE | 1 | No | |
| 30 | `p-04` | `g084-j02` | Entry Data Ai Specialist | data_ai | ENTRY | 1 | No | |
| 31 | `l-04` | `g045-j04` | Entry Devops Cloud Specialist | devops_cloud | ENTRY | 1 | No | |
| 32 | `l-05` | `g152-j03` | Entry Frontend Specialist | frontend | ENTRY | 1 | No | |
| 33 | `cv-h` | `g221-j04` | Expert Backend Specialist | backend | EXPERT | 1 | No | |
| 34 | `l-07` | `g148-j01` | Intermediate Marketing Content Spec | marketing_content | INTERMEDIATE | 1 | No | |
| 35 | `l-04` | `g091-j03` | Expert Backend Specialist | backend | EXPERT | 2 | No | |
| 36 | `l-08` | `g028-j01` | Entry Marketing Content Specialist | marketing_content | ENTRY | 1 | No | |
| 37 | `p-06` | `g209-j01` | Entry Finance Accounting Specialist | finance_accounting | ENTRY | 1 | No | |
| 38 | `l-01` | `g195-j01` | Entry Devops Cloud Specialist | devops_cloud | ENTRY | 1 | No | |
| 39 | `l-08` | `g247-j03` | Expert Ui Ux Specialist | ui_ux | EXPERT | 1 | No | |
| 40 | `p-04` | `g255-j01` | Expert Devops Cloud Specialist | devops_cloud | EXPERT | 1 | No | |
| 41 | `l-02` | `g252-j02` | Entry Frontend Specialist | frontend | ENTRY | 1 | No | |
| 42 | `p-11` | `g131-j01` | Intermediate Backend Specialist | backend | INTERMEDIATE | 2 | No | |
| 43 | `l-06` | `g081-j02` | Entry Backend Specialist | backend | ENTRY | 1 | No | |
| 44 | `p-11` | `g105-j01` | Expert Devops Cloud Specialist | devops_cloud | EXPERT | 1 | No | |
| 45 | `p-10` | `g024-j03` | Intermediate Data Ai Specialist | data_ai | INTERMEDIATE | 1 | No | |
| 46 | `l-02` | `g045-j01` | Entry Devops Cloud Specialist | devops_cloud | ENTRY | 1 | No | |
| 47 | `p-05` | `g150-j01` | Expert Admin Va Specialist | admin_va | EXPERT | 1 | No | |
| 48 | `cv-h` | `g071-j01` | Intermediate Backend Specialist | backend | INTERMEDIATE | 1 | No | |
| 49 | `cv-c` | `g044-j03` | Intermediate Data Ai Specialist | data_ai | INTERMEDIATE | 1 | No | |
| 50 | `p-08` | `g151-j04` | Intermediate Backend Specialist | backend | INTERMEDIATE | 1 | No | |

---
*Report auto-generated by `evals/uc4/run_eval.py` at commit `8d3c9dcc158bb2ab76f8f306e3a34b6bf0531226`.*