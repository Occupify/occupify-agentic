"""Ordinary JSON-object understanding loaded from the UC5 skill registry, no business tools."""

import json
from dataclasses import asdict
from pathlib import Path

from pydantic_ai import Agent, PromptedOutput

from app.agents.skill_registry import SkillMeta, SkillRegistry
from app.agents.subagent import get_skill_registry
from app.features.project_drafts.guidance import FIELD_GUIDANCE
from app.features.project_drafts.understanding import Understanding
from app.llm.glm import get_model

SKILL_NAME = "understand-project-draft"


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

# Static catalogue/version precede history; never repeat them in the changing suffix.
INSTRUCTIONS = (
    _SKILL_META.prompt
    + "\n\nGuidance contract v1; field_guidance:\n"
    + json.dumps(
        {field: asdict(guide) for field, guide in FIELD_GUIDANCE.items()},
        ensure_ascii=False,
        sort_keys=True,
    )
)

draft_agent = Agent(
    get_model(),
    instructions=INSTRUCTIONS,
    output_type=PromptedOutput(Understanding),
    retries=1,
)
