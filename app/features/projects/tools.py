import uuid
from typing import Any

from pydantic_ai import ModelRetry, RunContext

from app.agents.deps import AgentDeps
from app.features.projects.schemas import ProjectFilterParams, ProjectGetParams
from app.messaging.core_client import get_core_rpc


def strip_employer_recursive(obj: Any) -> Any:
    """Recursively removes any 'employer' key from dicts and lists."""
    if isinstance(obj, dict):
        return {k: strip_employer_recursive(v) for k, v in obj.items() if k != "employer"}
    elif isinstance(obj, list):
        return [strip_employer_recursive(item) for item in obj]
    return obj


async def search_filter_projects(
    ctx: RunContext[AgentDeps],
    params: ProjectFilterParams,
) -> dict[str, Any] | str:
    """
    Generic keyword/filter browsing of open projects on Occupify ONLY.
    Do NOT use this tool if the user attached a CV/PDF or asks to match, find, or recommend jobs for their CV or profile — call `match_jobs_for_cv` instead.
    To list projects posted by the currently logged-in user, pass `employer_id="me"` (automatically resolved to their authenticated user UUID).
    By default (without filters), returns the first page of projects (up to `size`, default 20) with their complete details and roles, along with paging metadata.
    """
    if getattr(ctx.deps, "turn_documents", None):
        raise ModelRetry(
            "A CV/document is attached in this turn. Call `match_jobs_for_cv` instead of `search_filter_projects`."
        )
    if (
        params.min_price is not None
        and params.max_price is not None
        and params.min_price > params.max_price
    ):
        return f"Validation error: min_price ({params.min_price}) cannot exceed max_price ({params.max_price})."

    resolved_employer_id = params.employer_id
    if resolved_employer_id and resolved_employer_id.strip().lower() in (
        "me",
        "self",
        "mine",
        "current",
        "current_user",
    ):
        resolved_employer_id = ctx.deps.user.user_id

    payload = {
        "keyword": params.keyword,
        "skills": params.skills,
        "status": params.status.value if params.status else None,
        "employerId": resolved_employer_id,
        "period": params.period.value if params.period else None,
        "experienceLevel": params.experience_level.value if params.experience_level else None,
        "minPrice": params.min_price,
        "maxPrice": params.max_price,
        "page": params.page,
        "size": params.size,
        "sort": params.sort,
    }
    payload = {k: v for k, v in payload.items() if v is not None}

    rpc = getattr(ctx.deps, "rpc", None) or get_core_rpc()
    response = await rpc.call("core.project.search", payload)

    if not response.get("ok"):
        err = response.get("error", {})
        return f"Failed to search projects: {err.get('message', 'Service error')} (code: {err.get('code', 'RPC_ERROR')})"

    return strip_employer_recursive(response.get("data", {}))


async def get_project_detail(
    ctx: RunContext[AgentDeps],
    params: ProjectGetParams,
) -> dict[str, Any] | str:
    """
    Retrieve full details for a specific project by UUID, including jobs, required skills, and employer profile.
    """
    clean_id = (params.project_id or "").strip()
    if not clean_id:
        return "Validation error: project_id is required."

    try:
        uuid.UUID(clean_id)
    except ValueError:
        return f"Validation error: '{params.project_id}' is not a valid UUID format (expected standard UUID string e.g. '123e4567-e89b-12d3-a456-426614174000')."

    rpc = getattr(ctx.deps, "rpc", None) or get_core_rpc()
    db = getattr(ctx.deps, "db", None)
    if db is not None:
        from app.features.job_match.index.sync import ensure_project_in_db

        rows = await ensure_project_in_db(session=db, project_id=clean_id, core_rpc=rpc)
        if rows:
            first = rows[0]
            return {
                "id": first.project_id,
                "title": first.project_title,
                "description": first.project_description,
                "status": first.project_status,
                "experienceLevel": first.experience_level,
                "period": first.period,
                "hoursPerDay": first.hours_per_day,
                "jobs": [
                    {
                        "id": r.job_id,
                        "title": r.job_title,
                        "description": r.job_description,
                        "skills": list(r.skills),
                        "requirements": list(r.requirements),
                        "salaryType": r.salary_type,
                        "budgetMin": float(r.budget_min) if r.budget_min is not None else None,
                        "budgetMax": float(r.budget_max) if r.budget_max is not None else None,
                        "status": r.job_status,
                    }
                    for r in rows
                ],
            }

    response = await rpc.call("core.project.get", {"projectId": clean_id})

    if not response.get("ok"):
        err = response.get("error", {})
        return f"Could not retrieve project details for ID '{clean_id}': {err.get('message', 'Project not found')} (code: {err.get('code', 'RPC_ERROR')})"

    return strip_employer_recursive(response.get("data", {}))
