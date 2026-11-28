import asyncio
import logging
from typing import Any

from app.agents.role_policy import AgentRole, authorize_skill, authorize_tool
from app.core.config import get_settings
from app.core.logging import log_step
from app.features.job_match.assessment import assess_single_project
from app.features.job_match.criteria import matches as criteria_matches
from app.features.job_match.multi_agent.schemas import (
    ClassifiedJobMatch,
    ExplainerAgentOutput,
    JobExplanation,
    MatchingAgentOutput,
    OrchestratorBrief,
)
from app.features.job_match.ports import MatchCriteria
from app.features.job_match.validators import clean_output_pii

logger = logging.getLogger(__name__)


class ExplainerAgent:
    """
    Level 3b Parallel Specialist Agent (role: explainer).
    Double-checks requirement citations using `assess-job-fit` per project concurrently,
    rejects fabricated citations, scrubs PII, and produces grounded explanations
    strictly following the Orchestrator's shared OrchestratorBrief.
    """

    role = AgentRole.EXPLAINER

    async def run(
        self,
        matching_output: MatchingAgentOutput,
        brief: OrchestratorBrief | None = None,
        parent_run_id: str | None = None,
        run_llm_assessment: bool = True,
        criteria: MatchCriteria | None = None,
    ) -> ExplainerAgentOutput:
        brief = brief or OrchestratorBrief()
        candidates = (
            [
                m
                for m in matching_output.classified_matches
                if criteria_matches(criteria, dict(m.raw_job))
            ]
            if criteria is not None
            else list(matching_output.classified_matches)
        )
        log_step(
            "multi_agent.explainer.start",
            parent_run_id=parent_run_id,
            candidates_n=len(candidates),
            lang=brief.lang,
        )

        authorize_tool(self.role, "generate_fit_explanation")
        if run_llm_assessment:
            authorize_skill(self.role, "assess-job-fit")

        warnings: list[dict[str, str]] = []
        rejected_hallucinations = 0
        assessments_by_job: dict[str, dict[str, Any]] = {}
        total_tokens_in = 0
        total_tokens_out = 0

        # Group by project and assess top projects (by skill coverage) in parallel under concurrency cap
        by_project: dict[str, list[ClassifiedJobMatch]] = {}
        for m in candidates:
            by_project.setdefault(m.project_id, []).append(m)

        top_projects = sorted(
            by_project.items(),
            key=lambda kv: max((j.skill_coverage for j in kv[1]), default=0.0),
            reverse=True,
        )[:10]

        if run_llm_assessment and top_projects:
            sem = asyncio.Semaphore(max(get_settings().JOB_MATCH_LLM_CONCURRENCY, 6))

            async def _assess_one(pid: str, proj_matches: list[ClassifiedJobMatch]):
                async with sem:
                    proj_usage: dict[str, int] = {"tokens_in": 0, "tokens_out": 0}
                    proj_payload = {
                        "project_id": pid,
                        "jobs": [
                            {
                                **m.raw_job,
                                "job_id": m.job_id,
                                "title": m.title,
                                "matched_skills": [
                                    ms.get("name", str(ms)) if isinstance(ms, dict) else str(ms)
                                    for ms in m.matched_skills
                                ],
                                "missing_skills": m.missing_skills,
                            }
                            for m in proj_matches
                        ],
                    }
                    assessed_proj, a_warnings = await assess_single_project(
                        project_item=proj_payload,
                        profile=matching_output.profile,
                        lang=brief.lang,
                        parent_run_id=parent_run_id,
                        usage_out=proj_usage,
                    )
                    return assessed_proj, a_warnings, proj_usage

            results = await asyncio.gather(
                *(_assess_one(pid, pms) for pid, pms in top_projects),
                return_exceptions=True,
            )
            for res in results:
                if isinstance(res, Exception):
                    warnings.append({"code": "ASSESSMENT_FALLBACK", "message": str(res)})
                    continue
                assessed_proj, a_warnings, proj_usage = res
                total_tokens_in += proj_usage.get("tokens_in", 0)
                total_tokens_out += proj_usage.get("tokens_out", 0)
                for aw in a_warnings:
                    warnings.append({"code": aw, "message": aw})
                    if "INVALID" in aw or "UNVERIFIED" in aw:
                        rejected_hallucinations += 1
                for aj in assessed_proj.get("jobs", []):
                    jid = aj.get("job_id") or aj.get("id")
                    if jid:
                        assessments_by_job[jid] = aj

        explanations_by_job: dict[str, JobExplanation] = {}
        for item in matching_output.classified_matches:
            asmt = assessments_by_job.get(item.job_id, {})
            matched_reqs, structured_reqs, double_check_ok, hallu_cnt = self._verify_requirements(
                raw_reqs=item.raw_job.get("requirements") or [],
                asmt=asmt,
                matched_skills=item.matched_skills,
            )
            rejected_hallucinations += hallu_cnt

            explanation = self._build_explanation(
                item=item,
                asmt=asmt,
                matched_reqs=matched_reqs,
                lang=brief.lang,
            )
            explanation = clean_output_pii(explanation)

            explanations_by_job[item.job_id] = JobExplanation(
                job_id=item.job_id,
                project_id=item.project_id,
                double_check_passed=double_check_ok,
                matched_requirements=matched_reqs,
                requirements=structured_reqs,
                explanation=explanation,
            )

        log_step(
            "multi_agent.explainer.end",
            parent_run_id=parent_run_id,
            explained_n=len(explanations_by_job),
            rejected_hallucinations=rejected_hallucinations,
            tokens_in=total_tokens_in,
            tokens_out=total_tokens_out,
        )
        return ExplainerAgentOutput(
            explanations_by_job=explanations_by_job,
            rejected_hallucinations=rejected_hallucinations,
            warnings=warnings,
            tokens_in=total_tokens_in,
            tokens_out=total_tokens_out,
        )

    @staticmethod
    def _verify_requirements(
        raw_reqs: list[Any],
        asmt: dict[str, Any],
        matched_skills: list[dict[str, Any]],
    ) -> tuple[list[str], list[dict[str, Any]], bool, int]:
        hallu_cnt = 0
        double_check_ok = True
        matched_reqs: list[str] = []
        structured_reqs: list[dict[str, Any]] = []

        asmt_reqs = asmt.get("requirement_checks") or asmt.get("requirements") or []
        valid_texts = {str(r).strip().lower() for r in raw_reqs if str(r).strip()}

        for r in asmt_reqs:
            if isinstance(r, dict):
                status = str(r.get("status", "")).upper()
                text = str(r.get("text") or r.get("requirement") or "").strip()
                ref = str(r.get("ref") or r.get("id") or "").strip()
                evidence = str(r.get("evidence") or r.get("reason") or "").strip()
                if valid_texts and text and text.lower() not in valid_texts and not ref:
                    hallu_cnt += 1
                    double_check_ok = False
                    continue
                if text:
                    structured_reqs.append(
                        {
                            "text": text,
                            "status": status.lower() if status else "unclear",
                            "evidence": clean_output_pii(evidence),
                        }
                    )
                if status == "MET" and text:
                    matched_reqs.append(text)

        if not matched_reqs and matched_skills:
            matched_reqs = [
                ms.get("name", str(ms)) if isinstance(ms, dict) else str(ms)
                for ms in matched_skills
            ]
        return matched_reqs, structured_reqs, double_check_ok, hallu_cnt

    @staticmethod
    def _build_explanation(
        item: ClassifiedJobMatch,
        asmt: dict[str, Any],
        matched_reqs: list[str],
        lang: str,
    ) -> str:
        summary = str(asmt.get("summary") or "").strip()
        if summary:
            return summary

        matched_str = ", ".join(matched_reqs[:5]) if matched_reqs else "—"
        missing_str = ", ".join(item.missing_skills[:5]) if item.missing_skills else "Không có"
        if lang.lower() == "vi":
            return (
                f"Phân loại: {item.classification.value}. "
                f"Đáp ứng: {matched_str}. Còn thiếu: {missing_str}."
            )
        return (
            f"Classification: {item.classification.value}. "
            f"Matched: {matched_str}. Missing: {missing_str}."
        )
