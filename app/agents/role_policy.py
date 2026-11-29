from enum import StrEnum

from app.core.logging import log_step


class AgentRole(StrEnum):
    PRIMARY = "primary"
    SUBAGENT = "subagent"
    COORDINATOR = "coordinator"
    MATCHER = "matcher"
    RANKER = "ranker"
    EXPLAINER = "explainer"


class RolePermissionError(PermissionError):
    """Raised when an agent attempts to invoke a tool or skill outside its role allowlist."""

    def __init__(self, role: str, target_type: str, target_name: str) -> None:
        self.role = role
        self.target_type = target_type
        self.target_name = target_name
        super().__init__(f"Role '{role}' is not authorized to use {target_type} '{target_name}'")


ROLE_TOOL_ALLOWLIST: dict[AgentRole, frozenset[str]] = {
    AgentRole.COORDINATOR: frozenset(
        {
            "summon_matching_agent",
            "summon_ranking_agent",
            "summon_explainer_agent",
            "summon_parallel_review_agents",
            "aggregate_recommendations",
        }
    ),
    AgentRole.MATCHER: frozenset(
        {
            "ensure_project_in_db",
            "load_target_jobs",
            "retrieve_candidate_jobs",
            "search_more",
            "classify_cv_jd_match",
        }
    ),
    AgentRole.RANKER: frozenset(
        {
            "rerank_candidates",
            "verify_requirement_evidence",
            "compute_final_ranking",
            "compute_applicant_ranking",
        }
    ),
    AgentRole.EXPLAINER: frozenset(
        {
            "generate_fit_explanation",
        }
    ),
}

ROLE_SKILL_ALLOWLIST: dict[AgentRole, frozenset[str]] = {
    AgentRole.COORDINATOR: frozenset(),
    AgentRole.MATCHER: frozenset(
        {
            "extract-candidate-profile",
            "match-skills",
            "plan-job-search",
        }
    ),
    AgentRole.RANKER: frozenset(),
    AgentRole.EXPLAINER: frozenset({"assess-job-fit"}),
}


def authorize_tool(role: AgentRole | str, tool_name: str) -> None:
    """Checks that `role` is permitted to invoke `tool_name`, raising RolePermissionError otherwise."""
    try:
        resolved = AgentRole(role)
    except ValueError:
        log_step("role_policy.denied", role=str(role), target_type="tool", target_name=tool_name)
        raise RolePermissionError(str(role), "tool", tool_name)

    allowed = ROLE_TOOL_ALLOWLIST.get(resolved)
    if allowed is None or tool_name not in allowed:
        log_step(
            "role_policy.denied", role=resolved.value, target_type="tool", target_name=tool_name
        )
        raise RolePermissionError(resolved.value, "tool", tool_name)


def authorize_skill(role: AgentRole | str, skill_name: str) -> None:
    """Checks that `role` is permitted to invoke `skill_name`, raising RolePermissionError otherwise."""
    try:
        resolved = AgentRole(role)
    except ValueError:
        log_step("role_policy.denied", role=str(role), target_type="skill", target_name=skill_name)
        raise RolePermissionError(str(role), "skill", skill_name)

    allowed = ROLE_SKILL_ALLOWLIST.get(resolved)
    if allowed is None or skill_name not in allowed:
        log_step(
            "role_policy.denied", role=resolved.value, target_type="skill", target_name=skill_name
        )
        raise RolePermissionError(resolved.value, "skill", skill_name)
