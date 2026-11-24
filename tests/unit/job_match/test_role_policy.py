import pytest

from app.agents.role_policy import (
    AgentRole,
    RolePermissionError,
    authorize_skill,
    authorize_tool,
)


def test_coordinator_cannot_invoke_matcher_or_ranker_tools():
    authorize_tool(AgentRole.COORDINATOR, "delegate_to_matching_agent")
    authorize_tool(AgentRole.COORDINATOR, "delegate_to_ranking_agent")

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


def test_ranker_explainer_allowed_and_restricted_tools():
    authorize_tool(AgentRole.RANKER_EXPLAINER, "rerank_candidates")
    authorize_tool(AgentRole.RANKER_EXPLAINER, "verify_requirement_evidence")
    authorize_tool(AgentRole.RANKER_EXPLAINER, "score_and_explain_fit")
    authorize_skill(AgentRole.RANKER_EXPLAINER, "assess-job-fit")

    with pytest.raises(RolePermissionError):
        authorize_tool(AgentRole.RANKER_EXPLAINER, "search_more")
    with pytest.raises(RolePermissionError):
        authorize_skill(AgentRole.RANKER_EXPLAINER, "extract-candidate-profile")


def test_unknown_role_is_denied():
    with pytest.raises(RolePermissionError):
        authorize_tool("unknown_role", "retrieve_candidate_jobs")
