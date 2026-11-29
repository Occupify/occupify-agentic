import json
import os
import unicodedata
from copy import deepcopy
from pathlib import Path
from typing import Any

from app.core.config import get_settings


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


class MockCoreRpc:
    """
    Mock RPC client simulating core's RabbitMQ replies for core.project.search and core.project.get.
    Returns exactly what RpcClient.call returns.
    """

    def __init__(self, mock_path: str | Path | None = None):
        settings = get_settings()
        self.mock_path = Path(mock_path or os.getenv("CORE_MOCK_PATH") or settings.CORE_MOCK_PATH)
        self._load_projects()

    def _load_projects(self) -> None:
        if not self.mock_path.is_absolute():
            # Resolve relative to repo root if possible
            base_dir = Path(__file__).resolve().parents[2]
            target = base_dir / self.mock_path
            if target.exists():
                self.mock_path = target

        if self.mock_path.exists():
            with open(self.mock_path, encoding="utf-8") as f:
                self._projects: list[dict[str, Any]] = json.load(f)
        else:
            self._projects = []

    def _get_overlay(self) -> dict[str, Any]:
        settings = get_settings()
        overlay_val = (
            os.getenv("CORE_MOCK_GET_OVERLAY") or settings.CORE_MOCK_GET_OVERLAY or ""
        ).strip()
        if not overlay_val:
            return {}
        try:
            # Check if it's a file path
            p = Path(overlay_val)
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
            # Otherwise JSON string
            return json.loads(overlay_val)
        except Exception:
            return {}

    async def call(self, routing_key: str, args: dict[str, Any]) -> dict[str, Any]:
        if routing_key == "core.project.search":
            return self._handle_search(args)
        elif routing_key == "core.project.get":
            return self._handle_get(args)
        elif routing_key == "core.bid.list":
            return self._handle_bid_list(args)
        else:
            return {
                "ok": False,
                "error": {
                    "code": "NOT_MOCKED",
                    "message": f"Routing key '{routing_key}' is not mocked.",
                },
            }

    def _handle_search(self, args: dict[str, Any]) -> dict[str, Any]:
        keyword = (args.get("keyword") or "").strip()
        status_filter = args.get("status")
        period_filter = args.get("period")
        exp_filter = args.get("experienceLevel")
        min_price = args.get("minPrice")
        max_price = args.get("maxPrice")
        skills_filter = [s.strip().lower() for s in (args.get("skills") or []) if s.strip()]

        page = int(args.get("page", 0))
        size = min(int(args.get("size", 20)), 50)

        results: list[dict[str, Any]] = []

        for p in self._projects:
            # Default search returns projects that are OPEN with >= 1 RECRUITING job
            p_status = p.get("status")
            if status_filter:
                if p_status != status_filter:
                    continue
            else:
                # Default behaviour: must be OPEN and have recruiting jobs
                if p_status != "OPEN":
                    continue

            recruiting_jobs = [j for j in p.get("jobs", []) if j.get("status") == "RECRUITING"]
            if not status_filter and len(recruiting_jobs) == 0:
                continue

            # Period
            if period_filter and p.get("period") != period_filter:
                continue

            # Experience Level
            if exp_filter and p.get("experienceLevel") != exp_filter:
                continue

            # Price overlap (on startPrice or job budgets)
            if min_price is not None or max_price is not None:
                has_overlap = False
                for j in p.get("jobs", []):
                    b_min = j.get("budgetMin")
                    b_max = j.get("budgetMax")
                    if b_min is None and b_max is None:
                        continue
                    min_ok = True
                    max_ok = True
                    if min_price is not None:
                        cond1 = b_max is not None and b_max >= min_price
                        cond2 = b_min is not None and b_min >= min_price
                        min_ok = cond1 or cond2
                    if max_price is not None:
                        cond1 = b_min is not None and b_min <= max_price
                        cond2 = b_max is not None and b_max <= max_price
                        max_ok = cond1 or cond2
                    if min_ok and max_ok:
                        has_overlap = True
                        break
                if not has_overlap:
                    continue

            # Skills filter (OR-ed accent-insensitive)
            if skills_filter:
                proj_skills = [
                    strip_accents(s).lower() for j in p.get("jobs", []) for s in j.get("skills", [])
                ]
                match_any_skill = any(
                    strip_accents(sf).lower() in proj_skills for sf in skills_filter
                )
                if not match_any_skill:
                    continue

            # Keyword filter (accent & case-insensitive over project & recruiting jobs)
            if keyword:
                kw_norm = strip_accents(keyword).lower()
                blob_parts = [
                    p.get("title", ""),
                    p.get("description", ""),
                ]
                for j in recruiting_jobs:
                    blob_parts.extend(
                        [
                            j.get("title", ""),
                            j.get("description", ""),
                            " ".join(j.get("skills", [])),
                        ]
                    )
                blob_norm = strip_accents(" ".join(blob_parts)).lower()
                if kw_norm not in blob_norm:
                    continue

            results.append(deepcopy(p))

        # Sort createdAt desc by default
        results.sort(key=lambda x: x.get("createdAt", ""), reverse=True)

        total = len(results)
        total_pages = (total + size - 1) // size if size > 0 else 1
        start_idx = page * size
        end_idx = start_idx + size
        paged_data = results[start_idx:end_idx]

        return {
            "ok": True,
            "data": {
                "statusCode": 200,
                "message": "Projects retrieved successfully.",
                "data": paged_data,
                "paging": {
                    "page": page,
                    "limit": size,
                    "total": total,
                    "totalPages": total_pages,
                },
            },
        }

    def _handle_get(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = str(args.get("projectId") or "").strip()
        found: dict[str, Any] | None = None
        for p in self._projects:
            if p.get("id") == project_id:
                found = deepcopy(p)
                break

        if not found:
            return {
                "ok": False,
                "error": {
                    "code": "PROJECT_NOT_FOUND",
                    "message": f"Project '{project_id}' not found.",
                },
            }

        # Apply overlay if present
        overlay = self._get_overlay()
        if project_id in overlay:
            overrides = overlay[project_id]
            for k, v in overrides.items():
                if k == "jobs" and isinstance(v, list):
                    # Merge jobs by ID
                    job_override_map = {j["id"]: j for j in v if "id" in j}
                    for j in found.get("jobs", []):
                        jid = j.get("id")
                        if jid in job_override_map:
                            j.update(job_override_map[jid])
                else:
                    found[k] = v

        return {
            "ok": True,
            "data": {
                "statusCode": 200,
                "message": "Project detail retrieved successfully.",
                "data": found,
            },
        }

    def _build_mock_bids(self) -> list[dict[str, Any]]:
        """
        Synthesizes realistic Core `BidResponse` rows linked to `core_projects.json` jobs
        and local persona PDFs in `evals/uc4/personas/`, matching `occupify-core`'s Bid schema.
        """
        base_dir = Path(__file__).resolve().parents[2]
        personas_dir = base_dir / "evals" / "uc4" / "personas"

        persona_catalog: dict[str, dict[str, Any]] = {
            "cv-a": {
                "freelancerId": "f1000000-0000-0000-0000-000000000001",
                "fullName": "Nguyễn Minh Anh (Java Backend)",
                "file": personas_dir / "cv-a.pdf",
                "rateFactor": 0.90,
                "weeklyHours": "35 hours/week",
                "duration": "3 months",
                "message": "Tôi có kinh nghiệm phát triển RESTful API với Java, Spring Boot và PostgreSQL.",
            },
            "cv-b": {
                "freelancerId": "f1000000-0000-0000-0000-000000000002",
                "fullName": "Trần Thu Hà (UI/UX Lead)",
                "file": personas_dir / "cv-b.pdf",
                "rateFactor": 0.95,
                "weeklyHours": "30 hours/week",
                "duration": "2 months",
                "message": "Chuyên sâu Figma, Design System và tối ưu UX cho Fintech & E-commerce.",
            },
            "cv-c": {
                "freelancerId": "f1000000-0000-0000-0000-000000000003",
                "fullName": "Lê Quang Huy (AI / RAG Engineer)",
                "file": personas_dir / "cv-c.pdf",
                "rateFactor": 1.00,
                "weeklyHours": "40 hours/week",
                "duration": "3 months",
                "message": "Kinh nghiệm xây dựng pipeline RAG, LLM, FastAPI và tối ưu SQL/Python.",
            },
            "cv-d": {
                "freelancerId": "f1000000-0000-0000-0000-000000000004",
                "fullName": "Phạm Đức Thắng (Frontend React/Next.js)",
                "file": personas_dir / "cv-d.pdf",
                "rateFactor": 0.85,
                "weeklyHours": "30 hours/week",
                "duration": "2 months",
                "message": "Phát triển dashboard React, Next.js, TypeScript và Tailwind CSS.",
            },
            "cv-e": {
                "freelancerId": "f1000000-0000-0000-0000-000000000005",
                "fullName": "Hoàng Thị Lan (Healthcare / Nurse)",
                "file": personas_dir / "cv-e.pdf",
                "rateFactor": 0.70,
                "weeklyHours": "20 hours/week",
                "duration": "1 month",
                "message": "Tôi muốn thử sức ứng tuyển vào dự án này.",
            },
            "cv-f": {
                "freelancerId": "f1000000-0000-0000-0000-000000000006",
                "fullName": "Võ Thành Nam (Shopify Developer)",
                "file": personas_dir / "cv-f.pdf",
                "rateFactor": 0.92,
                "weeklyHours": "25 hours/week",
                "duration": "2 months",
                "message": "Developed over 15 custom Shopify stores with Liquid and modern JS.",
            },
            "cv-h": {
                "freelancerId": "f1000000-0000-0000-0000-000000000008",
                "fullName": "Đỗ Quốc Bảo (Fullstack JS/TS)",
                "file": personas_dir / "cv-h.pdf",
                "rateFactor": 1.05,
                "weeklyHours": "35 hours/week",
                "duration": "3 months",
                "message": "Kinh nghiệm ReactJS, NextJS, TS, TailwindCSS và NodeJS/Postgres.",
            },
        }

        # Curated persona rosters per mock job (aligned with evals/uc3/ground_truth.yaml)
        job_rosters: dict[str, list[str]] = {
            "b1000000-0000-0000-0000-000000000301": ["cv-a", "cv-c", "cv-d", "cv-e"],
            "b1000000-0000-0000-0000-000000000101": ["cv-b", "cv-d", "cv-a", "cv-e"],
            "b1000000-0000-0000-0000-000000000801": ["cv-c", "cv-a", "cv-b", "cv-e"],
            "b1000000-0000-0000-0000-000000000601": ["cv-d", "cv-h", "cv-f", "cv-e"],
            "b1000000-0000-0000-0000-000000001301": ["cv-f", "cv-d", "cv-h", "cv-e"],
        }
        default_roster = ["cv-a", "cv-b", "cv-c", "cv-d"]

        bids: list[dict[str, Any]] = []
        seq = 1
        for p in self._projects:
            pid = p.get("id", "")
            ptitle = p.get("title", "")
            for j in p.get("jobs", []):
                jid = j.get("id", "")
                jtitle = j.get("title", "")
                b_min = j.get("budgetMin") or 10_000_000
                b_max = j.get("budgetMax") or b_min
                mid_budget = (float(b_min) + float(b_max)) / 2.0
                roster = job_rosters.get(jid, default_roster)

                for cv_key in roster:
                    meta = persona_catalog[cv_key]
                    cv_file: Path = meta["file"]
                    cv_url = cv_file.resolve().as_uri() if cv_file.exists() else ""
                    bids.append(
                        {
                            "id": f"bid-{jid[-4:]}-{cv_key}-{seq}",
                            "job": {"id": jid, "title": jtitle},
                            "project": {"id": pid, "title": ptitle},
                            "freelancer": {
                                "id": meta["freelancerId"],
                                "fullName": meta["fullName"],
                            },
                            "proposedSalaryType": j.get("salaryType") or "FIXED",
                            "proposedRate": round(mid_budget * meta["rateFactor"], 2),
                            "commitmentDuration": meta["duration"],
                            "weeklyCommitmentHours": meta["weeklyHours"],
                            "message": meta["message"],
                            "attachmentCvUrl": cv_url,
                            "portfolioLink": None,
                            "status": "PENDING",
                        }
                    )
                    seq += 1
        return bids

    def _handle_bid_list(self, args: dict[str, Any]) -> dict[str, Any]:
        project_id = str(args.get("projectId") or "").strip()
        job_id = str(args.get("jobId") or "").strip()
        status_filter = str(args.get("status") or "").strip().upper()
        page = max(0, int(args.get("page", 0) or 0))
        size = min(max(1, int(args.get("size", 20) or 20)), 50)

        all_bids = self._build_mock_bids()
        filtered: list[dict[str, Any]] = []
        for b in all_bids:
            if project_id and b["project"]["id"] != project_id:
                continue
            if job_id and b["job"]["id"] != job_id:
                continue
            if status_filter and str(b.get("status", "")).upper() != status_filter:
                continue
            filtered.append(b)

        total = len(filtered)
        total_pages = (total + size - 1) // size if size > 0 else 1
        start = page * size
        paged = filtered[start : start + size]

        return {
            "ok": True,
            "data": {
                "statusCode": 200,
                "message": "Bids retrieved successfully.",
                "data": paged,
                "paging": {
                    "page": page,
                    "limit": size,
                    "total": total,
                    "totalPages": total_pages,
                },
            },
        }
