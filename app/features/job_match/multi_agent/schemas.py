from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from app.agents.budget import StopReason
from app.features.job_match.ports import MatchCriteria, RunResult
from app.skill_schemas.candidate import CandidateProfile


class MatchClassification(StrEnum):
    STRONG_MATCH = "STRONG_MATCH"
    PARTIAL_MATCH = "PARTIAL_MATCH"
    WEAK_MATCH = "WEAK_MATCH"
    NO_MATCH = "NO_MATCH"


def classify_coverage(coverage: float) -> MatchClassification:
    if coverage >= 0.75:
        return MatchClassification.STRONG_MATCH
    if coverage >= 0.40:
        return MatchClassification.PARTIAL_MATCH
    if coverage >= 0.15:
        return MatchClassification.WEAK_MATCH
    return MatchClassification.NO_MATCH


class OrchestratorBrief(BaseModel):
    """Shared contract passed by the Orchestrator to parallel subagents to prevent conflicting assumptions."""

    lang: str = "vi"
    tone: str = "professional"
    forbid_score_invention: bool = True
    focus_notes: str = ""


class CoordinatorTaskInput(BaseModel):
    cv_text: str
    criteria: MatchCriteria = Field(default_factory=MatchCriteria)
    project_id: str | None = None
    lang: str = "vi"


class ClassifiedJobMatch(BaseModel):
    project_id: str
    job_id: str
    title: str
    project_title: str = ""
    classification: MatchClassification
    skill_coverage: float
    matched_skills: list[dict[str, Any]] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    raw_job: dict[str, Any] = Field(default_factory=dict)


class MatchingAgentOutput(BaseModel):
    profile: CandidateProfile
    classified_matches: list[ClassifiedJobMatch] = Field(default_factory=list)
    pool_job_ids: list[str] = Field(default_factory=list)
    warnings: list[dict[str, str]] = Field(default_factory=list)
    stop_reason: StopReason = StopReason.MODEL_DONE
    tokens_in: int = 0
    tokens_out: int = 0


class VerifiedRankedItem(BaseModel):
    project_id: str
    job_id: str
    title: str
    project_title: str = ""
    rank: int
    match_score: int
    fits: bool
    classification: MatchClassification
    double_check_passed: bool
    matched_skills: list[str] = Field(default_factory=list)
    matched_requirements: list[str] = Field(default_factory=list)
    requirements: list[dict[str, Any]] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    explanation: str = ""
    raw_job: dict[str, Any] = Field(default_factory=dict)


class RankingAgentOutput(BaseModel):
    ranked_items: list[VerifiedRankedItem] = Field(default_factory=list)
    warnings: list[dict[str, str]] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0


class JobExplanation(BaseModel):
    job_id: str
    project_id: str
    double_check_passed: bool = True
    matched_requirements: list[str] = Field(default_factory=list)
    requirements: list[dict[str, Any]] = Field(default_factory=list)
    explanation: str = ""


class ExplainerAgentOutput(BaseModel):
    explanations_by_job: dict[str, JobExplanation] = Field(default_factory=dict)
    rejected_hallucinations: int = 0
    warnings: list[dict[str, str]] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0


class CoordinatorSynthesis(BaseModel):
    """Structured final synthesis returned by the Level-1 Orchestrator LLM."""

    status: str = "OK"
    summary: str = ""
    top_project_ids: list[str] = Field(default_factory=list)
    key_missing_skills: list[str] = Field(default_factory=list)


class CoordinatorResult(BaseModel):
    run_id: str
    trace_id: str
    matching: MatchingAgentOutput | None = None
    ranking: RankingAgentOutput | None = None
    explainer: ExplainerAgentOutput | None = None
    synthesis: CoordinatorSynthesis | None = None
    run_result: RunResult | None = None
