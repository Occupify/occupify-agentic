from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agents.budget import StopReason
from app.features.job_match.schemas import RunOutcome, RunStatus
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
    """Shared contract passed by the Coordinator to parallel L3 subagents."""

    lang: str = "vi"
    tone: str = "professional"
    forbid_score_invention: bool = True
    focus_notes: str = ""


class ApplicantInput(BaseModel):
    applicant_id: str
    label: str = ""
    cv_text: str
    target_job_id: str | None = None
    proposed_budget: float | None = None
    proposed_hours_per_day: float | None = None
    proposed_duration: str | None = None


class TargetJobSpec(BaseModel):
    project_id: str
    job_id: str
    project_title: str = ""
    title: str
    description: str = ""
    required_skills: list[str] = Field(default_factory=list)
    preferred_skills: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)
    experience_level: str | None = None
    salary_type: str | None = None
    budget_min: float | None = None
    budget_max: float | None = None
    hours_per_day: float | None = None
    period: str | None = None
    doc_text: str = ""

    @property
    def all_skills(self) -> list[str]:
        return list(dict.fromkeys(list(self.required_skills) + list(self.preferred_skills)))


class ApplicantRankingTaskInput(BaseModel):
    scope: Literal["single", "all_posted"] = "single"
    project_id: str | None = None
    job_id: str | None = None
    project_query: str = ""
    target_jobs: list[TargetJobSpec] = Field(default_factory=list)
    applicants: list[ApplicantInput] = Field(default_factory=list)
    lang: str = "vi"


class ClassifiedApplicantMatch(BaseModel):
    applicant_id: str
    label: str = ""
    project_id: str
    job_id: str
    project_title: str = ""
    job_title: str = ""
    classification: MatchClassification
    skill_coverage: float
    matched_skills: list[dict[str, Any]] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    profile: CandidateProfile | None = None
    proposed_budget: float | None = None
    proposed_hours_per_day: float | None = None
    raw_job: dict[str, Any] = Field(default_factory=dict)


class MatchingAgentOutput(BaseModel):
    target_jobs: list[TargetJobSpec] = Field(default_factory=list)
    classified_matches: list[ClassifiedApplicantMatch] = Field(default_factory=list)
    invalid_applicants: list[dict[str, str]] = Field(default_factory=list)
    warnings: list[dict[str, str]] = Field(default_factory=list)
    stop_reason: StopReason = StopReason.MODEL_DONE
    tokens_in: int = 0
    tokens_out: int = 0


class VerifiedRankedApplicant(BaseModel):
    rank: int
    applicant_id: str
    label: str = ""
    project_id: str
    job_id: str
    project_title: str = ""
    job_title: str = ""
    match_score: int
    fits: bool
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    classification: MatchClassification
    double_check_passed: bool = True
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    matched_requirements: list[str] = Field(default_factory=list)
    requirements: list[dict[str, Any]] = Field(default_factory=list)
    explanation: str = ""


class JobRankingBoard(BaseModel):
    project_id: str
    job_id: str
    project_title: str = ""
    job_title: str = ""
    ranked_applicants: list[VerifiedRankedApplicant] = Field(default_factory=list)
    fitting_count: int = 0


class RankingAgentOutput(BaseModel):
    boards: list[JobRankingBoard] = Field(default_factory=list)
    warnings: list[dict[str, str]] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0


class ApplicantExplanation(BaseModel):
    applicant_id: str
    job_id: str
    project_id: str
    double_check_passed: bool = True
    matched_requirements: list[str] = Field(default_factory=list)
    requirements: list[dict[str, Any]] = Field(default_factory=list)
    explanation: str = ""


class ExplainerAgentOutput(BaseModel):
    explanations: dict[str, ApplicantExplanation] = Field(default_factory=dict)
    rejected_hallucinations: int = 0
    warnings: list[dict[str, str]] = Field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0


class CoordinatorSynthesis(BaseModel):
    """Structured final synthesis returned by the Level-1 UC3 Orchestrator LLM."""

    status: str = "OK"
    summary: str = ""
    top_applicant_ids: list[str] = Field(default_factory=list)
    key_gaps: list[str] = Field(default_factory=list)


class ApplicantRankingResult(BaseModel):
    run_id: str
    trace_id: str
    status: RunStatus = RunStatus.SUCCEEDED
    outcome: RunOutcome = RunOutcome.OK
    boards: list[JobRankingBoard] = Field(default_factory=list)
    invalid_applicants: list[dict[str, str]] = Field(default_factory=list)
    warnings: list[dict[str, str]] = Field(default_factory=list)
    matching: MatchingAgentOutput | None = None
    ranking: RankingAgentOutput | None = None
    explainer: ExplainerAgentOutput | None = None
    synthesis: CoordinatorSynthesis | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
