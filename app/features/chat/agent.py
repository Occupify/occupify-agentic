from pydantic_ai import Agent, RunContext, ToolDefinition

from app.agents.deps import AgentDeps
from app.agents.subagent import invoke_subagent
from app.features.applicant_ranking.chat_tool import rank_applicants_for_job
from app.features.career_rag.chat_tool import consult_career_knowledge
from app.features.chat.prompts import CHAT_SYSTEM_PROMPT
from app.features.cv_improvement.chat_tool import (
    record_cv_decisions,
    review_and_improve_cv,
)
from app.features.cv_improvement.tools import finalize_and_generate_cv
from app.features.job_match.chat_tool import match_jobs_for_cv
from app.features.projects.tools import get_project_detail, search_filter_projects
from app.llm.glm import get_model
from app.state.tools import record_user_memory, update_consulting_progress


async def _hide_when_cv_attached(
    ctx: RunContext[AgentDeps],
    tool_def: ToolDefinition,
) -> ToolDefinition | None:
    """Hides generic project browsing when the user attached a CV/PDF in this turn."""
    if getattr(ctx.deps, "turn_documents", None):
        return None
    return tool_def


async def _hide_after_job_match_completed(
    ctx: RunContext[AgentDeps],
    tool_def: ToolDefinition,
) -> ToolDefinition | None:
    """Hides match_jobs_for_cv once it has already run in this turn so the LLM cannot loop."""
    if getattr(ctx.deps, "job_match_memo", None) is not None:
        return None
    return tool_def


def get_chat_agent() -> Agent[AgentDeps, str]:
    model = get_model()
    agent = Agent(
        model=model,
        system_prompt=CHAT_SYSTEM_PROMPT,
        deps_type=AgentDeps,
        retries=2,
    )
    agent.tool(search_filter_projects, prepare=_hide_when_cv_attached)
    agent.tool(get_project_detail)
    agent.tool(invoke_subagent, prepare=_hide_when_cv_attached)
    agent.tool(match_jobs_for_cv, prepare=_hide_after_job_match_completed)
    agent.tool(rank_applicants_for_job, prepare=_hide_after_job_match_completed)
    agent.tool(consult_career_knowledge)
    agent.tool(record_user_memory)
    agent.tool(update_consulting_progress)
    agent.tool(review_and_improve_cv)
    agent.tool(record_cv_decisions)
    agent.tool(finalize_and_generate_cv)
    return agent


chat_agent = get_chat_agent()
