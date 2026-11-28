import pytest

from app.agents.role_policy import (
    AgentRole,
    RolePermissionError,
    authorize_skill,
    authorize_tool,
)


def test_coordinator_cannot_invoke_matcher_ranker_or_explainer_tools():
    authorize_tool(AgentRole.COORDINATOR, "summon_matching_agent")
    authorize_tool(AgentRole.COORDINATOR, "summon_ranking_agent")
    authorize_tool(AgentRole.COORDINATOR, "summon_explainer_agent")
    authorize_tool(AgentRole.COORDINATOR, "summon_parallel_review_agents")
    authorize_tool(AgentRole.COORDINATOR, "aggregate_recommendations")

    with pytest.raises(RolePermissionError):
        authorize_tool(AgentRole.COORDINATOR, "retrieve_candidate_jobs")
    with pytest.raises(RolePermissionError):
        authorize_tool(AgentRole.COORDINATOR, "rerank_candidates")
    with pytest.raises(RolePermissionError):
        authorize_skill(AgentRole.COORDINATOR, "match-skills")


def test_matcher_allowed_and_restricted_tools():
    authorize_tool(AgentRole.MATCHER, "ensure_project_in_db")
    authorize_tool(AgentRole.MATCHER, "retrieve_candidate_jobs")
    authorize_skill(AgentRole.MATCHER, "extract-candidate-profile")
    authorize_skill(AgentRole.MATCHER, "match-skills")

    with pytest.raises(RolePermissionError):
        authorize_tool(AgentRole.MATCHER, "rerank_candidates")
    with pytest.raises(RolePermissionError):
        authorize_skill(AgentRole.MATCHER, "assess-job-fit")


def test_ranker_and_explainer_non_overlapping_roles():
    authorize_tool(AgentRole.RANKER, "rerank_candidates")
    authorize_tool(AgentRole.RANKER, "verify_requirement_evidence")
    authorize_tool(AgentRole.RANKER, "compute_final_ranking")

    with pytest.raises(RolePermissionError):
        authorize_tool(AgentRole.RANKER, "generate_fit_explanation")
    with pytest.raises(RolePermissionError):
        authorize_skill(AgentRole.RANKER, "assess-job-fit")

    authorize_tool(AgentRole.EXPLAINER, "generate_fit_explanation")
    authorize_skill(AgentRole.EXPLAINER, "assess-job-fit")

    with pytest.raises(RolePermissionError):
        authorize_tool(AgentRole.EXPLAINER, "rerank_candidates")
    with pytest.raises(RolePermissionError):
        authorize_tool(AgentRole.EXPLAINER, "search_more")


def test_unknown_role_is_denied():
    with pytest.raises(RolePermissionError):
        authorize_tool("unknown_role", "retrieve_candidate_jobs")
