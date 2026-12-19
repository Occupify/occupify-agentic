"""Shared sanitization helpers for tool, RPC, and pipeline dev logs.

Strips PII patterns (email/phone/ID/URL) and redacts forbidden keys before
structured metadata is written to dev log buffers or SSE streams.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from app.core.config import get_settings
from app.privacy.detectors import remove_patterns

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "api_key",
        "apikey",
        "token",
        "secret",
        "password",
        "prompt",
        "message",
        "exception",
        "employer",
        "cv_text",
        "raw_text",
        "cleaned_text",
        "jd_text",
        "fact",
        "content_raw",
        "pdf_bytes",
        "file_bytes",
    }
)

_SKIP_PROJECT_KEYS: frozenset[str] = frozenset(
    {"employer", "description", "project_description", "projectDescription", "job_description", "jobDescription", "doc_text"}
)

_MAX_DEPTH = 3
_MAX_LIST_ITEMS = 12
_MAX_DICT_KEYS = 20


def sanitize_text(val: str, max_len: int = 240) -> str:
    """Remove PII patterns and truncate text safely for structured logs."""
    if not isinstance(val, str):
        val = str(val)
    if _UUID_RE.fullmatch(val.strip()):
        return val.strip()
    cleaned, _ = remove_patterns(val)
    cleaned = " ".join(cleaned.split())
    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 1)] + "…"
    return cleaned


def _is_forbidden_key(key: str) -> bool:
    return key.lower() in FORBIDDEN_KEYS


def _sanitize_value(val: Any, *, depth: int = 0, max_str: int = 200) -> Any:
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return round(val, 4)
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, str):
        return sanitize_text(val, max_len=max_str)
    if isinstance(val, (bytes, bytearray)):
        return f"[redacted bytes len={len(val)}]"
    if hasattr(val, "model_dump") and callable(val.model_dump):
        try:
            val = val.model_dump(exclude_none=True, mode="json")
        except Exception:
            return sanitize_text(str(val), max_len=max_str)
    elif hasattr(val, "value") and isinstance(getattr(val, "value"), (str, int, float)):
        return _sanitize_value(val.value, depth=depth, max_str=max_str)

    if depth >= _MAX_DEPTH:
        return sanitize_text(str(val), max_len=120)

    if isinstance(val, (list, tuple, set)):
        seq = list(val)
        return [_sanitize_value(item, depth=depth + 1, max_str=max_str) for item in seq[:_MAX_LIST_ITEMS]]

    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= _MAX_DICT_KEYS:
                break
            ks = str(k)
            if _is_forbidden_key(ks):
                out[ks] = f"[redacted len={len(str(v))}]"
            else:
                out[ks] = _sanitize_value(v, depth=depth + 1, max_str=max_str)
        return out

    return sanitize_text(str(val), max_len=max_str)


def _summarize_job(job: dict[str, Any]) -> dict[str, Any]:
    j_id = job.get("id") or job.get("jobId") or job.get("job_id") or ""
    j_title = job.get("title") or job.get("jobTitle") or job.get("job_title") or ""
    raw_skills = job.get("skills") or []
    skills: list[str] = []
    if isinstance(raw_skills, list):
        for s in raw_skills[:8]:
            if isinstance(s, dict):
                s_name = s.get("name") or s.get("skill") or ""
            else:
                s_name = str(s)
            if s_name:
                skills.append(sanitize_text(s_name, 40))

    b_min = job.get("budgetMin") if "budgetMin" in job else job.get("budget_min")
    b_max = job.get("budgetMax") if "budgetMax" in job else job.get("budget_max")
    if isinstance(b_min, Decimal):
        b_min = float(b_min)
    if isinstance(b_max, Decimal):
        b_max = float(b_max)

    summary: dict[str, Any] = {
        "id": str(j_id),
        "title": sanitize_text(str(j_title), 100),
    }
    status = job.get("status") or job.get("jobStatus") or job.get("job_status")
    if status is not None:
        summary["status"] = sanitize_text(str(status), 40)
    salary_type = job.get("salaryType") or job.get("salary_type")
    if salary_type is not None:
        summary["salaryType"] = sanitize_text(str(salary_type), 40)
    if b_min is not None:
        summary["budgetMin"] = b_min
    if b_max is not None:
        summary["budgetMax"] = b_max
    if skills:
        summary["skills"] = skills
    return summary


def _looks_like_project_dict(obj: dict[str, Any]) -> bool:
    if not isinstance(obj, dict):
        return False
    has_id = any(k in obj for k in ("id", "projectId", "project_id"))
    has_proj_marker = any(
        k in obj for k in ("jobs", "title", "projectTitle", "project_title", "period", "experienceLevel", "experience_level")
    )
    return has_id and (has_proj_marker or len(obj) <= 3)


def _summarize_project(proj: dict[str, Any]) -> dict[str, Any]:
    p_id = proj.get("id") or proj.get("projectId") or proj.get("project_id") or ""
    p_title = proj.get("title") or proj.get("projectTitle") or proj.get("project_title") or ""
    summary: dict[str, Any] = {
        "id": str(p_id),
        "title": sanitize_text(str(p_title), 100),
    }
    status = proj.get("status") or proj.get("projectStatus") or proj.get("project_status")
    if status is not None:
        summary["status"] = sanitize_text(str(status), 40)
    exp = proj.get("experienceLevel") or proj.get("experience_level")
    if exp is not None:
        summary["experienceLevel"] = sanitize_text(str(exp), 40)
    period = proj.get("period")
    if period is not None:
        summary["period"] = sanitize_text(str(period), 40)

    raw_jobs = proj.get("jobs")
    if isinstance(raw_jobs, list):
        summary["jobs"] = [_summarize_job(j) for j in raw_jobs[:6] if isinstance(j, dict)]
    return summary


def _is_paged_core_dict(data: dict[str, Any]) -> bool:
    for key in ("content", "data", "items", "projects"):
        val = data.get(key)
        if isinstance(val, list):
            return True
    return False


def summarize_project_or_job_payload(data: Any, max_items: int = 8) -> Any:
    """Summarize Core RPC project/job payloads without employer or long descriptions."""
    if data is None:
        return None

    if isinstance(data, list):
        projects = [_summarize_project(p) for p in data[:max_items] if isinstance(p, dict)]
        return {"total": len(data), "projects": projects}

    if isinstance(data, dict):
        # Unwrap nested {"data": ...} for paged responses OR single project envelopes
        inner = data
        if isinstance(data.get("data"), dict) and (
            _is_paged_core_dict(data["data"]) or _looks_like_project_dict(data["data"])
        ):
            inner = data["data"]

        total = inner.get("totalElements")
        if total is None:
            total = inner.get("total_elements")
        if total is None:
            total = inner.get("total")
        if total is None and data is not inner:
            total = data.get("totalElements") or data.get("total")

        for list_key in ("content", "data", "projects"):
            items = inner.get(list_key)
            if isinstance(items, list):
                dict_items = [p for p in items if isinstance(p, dict)]
                result: dict[str, Any] = {
                    "projects": [_summarize_project(p) for p in dict_items[:max_items]]
                }
                if total is not None:
                    result["total"] = total
                else:
                    result["total"] = len(items)
                return result

        if _looks_like_project_dict(inner):
            return {"total": 1, "projects": [_summarize_project(inner)]}

        # Fallback: generic dict without forbidden/description fields
        clean: dict[str, Any] = {}
        for idx, (k, v) in enumerate(inner.items()):
            if idx >= _MAX_DICT_KEYS:
                break
            ks = str(k)
            if ks in _SKIP_PROJECT_KEYS:
                continue
            if _is_forbidden_key(ks):
                clean[ks] = f"[redacted len={len(str(v))}]"
            else:
                clean[ks] = _sanitize_value(v, depth=1, max_str=160)
        return clean

    return sanitize_text(str(data), max_len=240)


def sanitize_tool_args(args: Any) -> dict[str, Any]:
    """Sanitize PydanticAI ToolCallPart.args or RPC args into a safe JSON dict."""
    if args is None:
        return {}
    parsed = args
    if isinstance(args, str):
        stripped = args.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except Exception:
            return {"preview": sanitize_text(stripped, 200)}
    elif hasattr(args, "model_dump") and callable(args.model_dump):
        try:
            parsed = args.model_dump(exclude_none=True, mode="json")
        except Exception:
            return {"preview": sanitize_text(str(args), 200)}

    if not isinstance(parsed, dict):
        return {"value": _sanitize_value(parsed, depth=1, max_str=200)}

    out: dict[str, Any] = {}
    for idx, (k, v) in enumerate(parsed.items()):
        if idx >= _MAX_DICT_KEYS:
            break
        ks = str(k)
        if _is_forbidden_key(ks):
            out[ks] = "[redacted]"
        else:
            out[ks] = _sanitize_value(v, depth=1, max_str=200)
    return out


def sanitize_tool_output(tool_name: str, content: Any) -> Any:
    """Sanitize PydanticAI ToolReturnPart.content for safe UI observability."""
    if content is None:
        return None
    if isinstance(content, (bool, int, float)):
        return content
    if isinstance(content, Decimal):
        return float(content)
    if isinstance(content, str):
        return {"preview": sanitize_text(content, 280), "chars": len(content)}

    raw = content
    if hasattr(content, "model_dump") and callable(content.model_dump):
        try:
            raw = content.model_dump(exclude_none=True, mode="json")
        except Exception:
            text = str(content)
            return {"preview": sanitize_text(text, 280), "chars": len(text)}

    if isinstance(raw, dict):
        is_project_tool = tool_name in (
            "search_filter_projects",
            "get_project_detail",
            "get_project",
            "search_projects",
        )
        if is_project_tool or _is_paged_core_dict(raw) or (
            tool_name not in ("match_jobs_for_cv", "rank_applicants_for_job")
            and _looks_like_project_dict(raw)
        ):
            # If the dict already looks like match_jobs_for_cv summary, preserve its structure
            if "outcome" in raw or "itemCount" in raw:
                return _sanitize_value(raw, depth=0, max_str=160)
            return summarize_project_or_job_payload(raw)
        return _sanitize_value(raw, depth=0, max_str=160)

    if isinstance(raw, list):
        if raw and isinstance(raw[0], dict) and _looks_like_project_dict(raw[0]):
            return summarize_project_or_job_payload(raw)
        return _sanitize_value(raw, depth=0, max_str=160)

    text = str(raw)
    return {"preview": sanitize_text(text, 280), "chars": len(text)}


def should_include_dev_payloads() -> bool:
    """Return True only in local dev when payload preview logging is explicitly enabled."""
    s = get_settings()
    return s.APP_ENV == "local" and bool(s.DEV_LOG_INCLUDE_PAYLOADS)


def _strip_employer_and_sanitize(
    val: Any,
    *,
    depth: int = 0,
    max_str: int = 300,
    max_list: int = 15,
) -> Any:
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return round(val, 4)
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, str):
        return sanitize_text(val, max_len=max_str)
    if isinstance(val, (bytes, bytearray)):
        return f"[redacted bytes len={len(val)}]"
    if hasattr(val, "model_dump") and callable(val.model_dump):
        try:
            val = val.model_dump(mode="json")
        except Exception:
            return sanitize_text(str(val), max_len=max_str)
    elif hasattr(val, "value") and isinstance(getattr(val, "value"), (str, int, float)):
        return _strip_employer_and_sanitize(
            val.value, depth=depth, max_str=max_str, max_list=max_list
        )

    if depth >= 4:
        return sanitize_text(str(val), max_len=max_str)

    if isinstance(val, (list, tuple, set)):
        seq = list(val)
        return [
            _strip_employer_and_sanitize(item, depth=depth + 1, max_str=max_str, max_list=max_list)
            for item in seq[:max_list]
        ]

    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= _MAX_DICT_KEYS:
                break
            ks = str(k)
            if _is_forbidden_key(ks):
                continue
            out[ks] = _strip_employer_and_sanitize(
                v, depth=depth + 1, max_str=max_str, max_list=max_list
            )
        return out

    return sanitize_text(str(val), max_len=max_str)


def sanitize_payload_preview(val: Any, max_len: int = 1200) -> Any:
    """Sanitize LLM prompt or output payloads for local-only dev log inspection."""
    if val is None:
        return None
    if isinstance(val, str):
        cleaned, _ = remove_patterns(val)
        lines = [
            line
            for line in cleaned.splitlines()
            if not line.strip().startswith(("<CV_DATA_", "</CV_DATA_", "<BOUNDARY_", "</BOUNDARY_"))
        ]
        result = "\n".join(lines).strip()
        if max_len > 0 and len(result) > max_len:
            return result[: max(0, max_len - 1)] + "…"
        return result
    if hasattr(val, "model_dump") and callable(val.model_dump):
        try:
            dumped = val.model_dump(mode="json")
        except Exception:
            return sanitize_text(str(val), max_len=max_len)
        return _strip_employer_and_sanitize(dumped, depth=0, max_str=300, max_list=15)
    if isinstance(val, (dict, list, tuple, set)):
        return _strip_employer_and_sanitize(val, depth=0, max_str=300, max_list=15)
    return sanitize_text(str(val), max_len=max_len)
