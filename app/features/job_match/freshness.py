import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


async def _check_single_project_freshness(
    item: dict[str, Any],
    rpc: Any,
) -> tuple[dict[str, Any] | None, str | None, bool]:
    """Checks freshness of a single project item against core.project.get.

    Returns (verified_item_or_none, warning_code_or_none, is_partial).
    """
    pid = item.get("project_id") or item.get("projectId") or item.get("id")
    if not pid:
        return None, None, False

    try:
        reply = await rpc.call("core.project.get", {"projectId": pid})
    except Exception as exc:
        logger.warning("RPC error fetching project %s: %s", pid, type(exc).__name__)
        reply = {"ok": False, "error": {"code": "RPC_ERROR", "message": str(exc)}}

    if not reply.get("ok"):
        err = reply.get("error") or {}
        if err.get("code") == "PROJECT_NOT_FOUND":
            return None, None, False
        item_copy = dict(item)
        item_copy["verified"] = False
        return item_copy, "JOBS_UNVERIFIED", True

    data_wrapper = reply.get("data") or {}
    core_proj = data_wrapper
    if "data" in data_wrapper and isinstance(data_wrapper["data"], dict):
        core_proj = data_wrapper["data"]

    if core_proj.get("status") != "OPEN":
        return None, None, False

    core_jobs = core_proj.get("jobs") or []
    core_job_status = {}
    for cj in core_jobs:
        jid = cj.get("id") or cj.get("job_id")
        if jid:
            core_job_status[jid] = cj.get("status")

    active_jobs = []
    for j in item.get("jobs", []):
        jid = j.get("job_id") or j.get("id") or j.get("jobId")
        if core_job_status.get(jid) == "RECRUITING":
            active_jobs.append(j)

    if not active_jobs:
        return None, None, False

    item_copy = dict(item)
    item_copy["jobs"] = active_jobs
    item_copy["verified"] = True
    return item_copy, None, False


async def check_projects_freshness_concurrent(
    projects: list[dict[str, Any]],
    rpc: Any,
    concurrency: int = 8,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """Concurrently checks freshness of all candidate projects against core.project.get.

    Preserves input order, drops CLOSED/non-RECRUITING/PROJECT_NOT_FOUND items,
    and degrades gracefully (verified=False, JOBS_UNVERIFIED) on RPC failures.
    """
    if not projects:
        return [], [], False

    deduped: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    for item in projects:
        pid = item.get("project_id") or item.get("projectId") or item.get("id")
        if not pid or pid in seen_pids:
            continue
        seen_pids.add(pid)
        deduped.append(item)

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _bounded_check(item: dict[str, Any]):
        async with sem:
            try:
                return await _check_single_project_freshness(item, rpc)
            except Exception as exc:
                pid = item.get("project_id") or item.get("projectId") or item.get("id")
                logger.warning(
                    "Unexpected freshness error for project %s: %s", pid, type(exc).__name__
                )
                item_copy = dict(item)
                item_copy["verified"] = False
                return item_copy, "JOBS_UNVERIFIED", True

    results = await asyncio.gather(*(_bounded_check(it) for it in deduped))

    verified_items: list[dict[str, Any]] = []
    warnings: list[str] = []
    is_partial = False
    for verified_item, warn_code, partial in results:
        if warn_code and warn_code not in warnings:
            warnings.append(warn_code)
        if partial:
            is_partial = True
        if verified_item is not None:
            verified_items.append(verified_item)

    return verified_items, warnings, is_partial


async def check_projects_freshness(
    shortlisted: list[dict[str, Any]],
    rpc: Any,
    limit: int | None = None,
    all_candidates: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """S8 Freshness check against core.project.get concurrently.

    CLOSED, non-RECRUITING or PROJECT_NOT_FOUND -> drop and refill from next ranked candidates.
    RPC_TIMEOUT or other RPC failure -> keep items with verified=False,
    warning JOBS_UNVERIFIED, and is_partial=True.
    """
    if not shortlisted and not all_candidates:
        return [], [], False

    target_limit = limit if limit is not None else len(shortlisted)
    candidates = list(all_candidates) if all_candidates else list(shortlisted)
    warnings: list[str] = []
    is_partial: bool = False
    verified_items: list[dict[str, Any]] = []
    checked_pids: set[str] = set()

    for item in candidates:
        pid = item.get("project_id") or item.get("projectId") or item.get("id")
        if not pid or pid in checked_pids:
            continue
        checked_pids.add(pid)

        try:
            reply = await rpc.call("core.project.get", {"projectId": pid})
        except Exception as exc:
            logger.warning("RPC error fetching project %s: %s", pid, type(exc).__name__)
            reply = {"ok": False, "error": {"code": "RPC_ERROR", "message": str(exc)}}

        # Check if RPC succeeded
        if not reply.get("ok"):
            err = reply.get("error") or {}
            err_code = err.get("code")
            if err_code == "PROJECT_NOT_FOUND":
                # Dropped, do not mark as unverified, refill from next candidate
                continue
            else:
                # RPC failure / timeout -> keep item as unverified
                item_copy = dict(item)
                item_copy["verified"] = False
                verified_items.append(item_copy)
                if "JOBS_UNVERIFIED" not in warnings:
                    warnings.append("JOBS_UNVERIFIED")
                is_partial = True
                if len(verified_items) >= target_limit:
                    break
                continue

        # RPC succeeded -> inspect core project data
        data_wrapper = reply.get("data") or {}
        core_proj = data_wrapper
        if "data" in data_wrapper and isinstance(data_wrapper["data"], dict):
            core_proj = data_wrapper["data"]

        # Check project status: must be OPEN
        proj_status = core_proj.get("status")
        if proj_status != "OPEN":
            # Project is CLOSED / PAUSED / etc. -> drop and refill
            continue

        # Filter jobs: must be RECRUITING
        core_jobs = core_proj.get("jobs") or []
        core_job_status = {}
        for cj in core_jobs:
            jid = cj.get("id") or cj.get("job_id")
            if jid:
                core_job_status[jid] = cj.get("status")

        active_jobs = []
        for j in item.get("jobs", []):
            jid = j.get("job_id") or j.get("id") or j.get("jobId")
            status = core_job_status.get(jid)
            if status == "RECRUITING":
                active_jobs.append(j)

        if active_jobs:
            item_copy = dict(item)
            item_copy["jobs"] = active_jobs
            item_copy["verified"] = True
            verified_items.append(item_copy)
            if len(verified_items) >= target_limit:
                break

    return verified_items, warnings, is_partial
