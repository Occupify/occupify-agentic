"""One bounded composition run loaded from the UC5 skill registry, no business tools."""

from pathlib import Path

from pydantic_ai import Agent, ModelRetry

from app.agents.skill_registry import SkillMeta, SkillRegistry
from app.agents.subagent import get_skill_registry
from app.features.project_drafts.schemas import utf16_length
from app.llm.glm import get_model
from app.skill_schemas.project_drafts import ProjectDescriptionOutput

SKILL_NAME = "compose-project-description"


def _load_skill_meta() -> SkillMeta:
    registry = get_skill_registry()
    meta = registry.get(SKILL_NAME)
    if meta is None:
        fallback_registry = SkillRegistry()
        fallback_registry.scan(Path(__file__).resolve().parents[3] / "skills")
        meta = fallback_registry.get(SKILL_NAME)
    if meta is None:
        raise RuntimeError(f"Required UC5 skill '{SKILL_NAME}' is missing from skills/")
    return meta


_SKILL_META = _load_skill_meta()
SKILL_VERSION = _SKILL_META.skill_version
INSTRUCTIONS = _SKILL_META.prompt

description_agent = Agent(
    get_model(),
    output_type=str,
    retries=1,
    instructions=INSTRUCTIONS,
)


@description_agent.output_validator
def valid_description(text: str) -> str:
    raw = text.strip()
    if raw.startswith("{"):
        try:
            return ProjectDescriptionOutput.model_validate_json(raw).description
        except Exception:
            pass
    if not raw or utf16_length(raw) > 5000:
        raise ModelRetry("Description must be nonblank and <=5000 UTF-16 units")
    return raw
