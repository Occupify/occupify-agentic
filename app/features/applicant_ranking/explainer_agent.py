import asyncio
import logging
from typing import Any

from app.agents.role_policy import AgentRole, authorize_skill, authorize_tool
from app.core.config import get_settings
from app.core.logging import log_step
from app.features.applicant_ranking.schemas import (
    ApplicantExplanation,
    ClassifiedApplicantMatch,
    ExplainerAgentOutput,
    MatchingAgentOutput,
    OrchestratorBrief,
)
from app.features.job_match.assessment import assess_single_project
from app.features.job_match.validators import clean_output_pii

logger = logging.getLogger(__name__)


class ApplicantExplainerAgent:
    """
    Level 3b Parallel Specialist Agent (role: explainer) for UC3.
    Double-checks requirement citations using `assess-job-fit` per (applicant, project)
    concurrently, rejects fabricated citations, scrubs PII, and produces grounded
    hiring explanations highlighting strengths and missing requirements.
    """

    role = AgentRole.EXPLAINER

    async def run(
        self,
        matching_output: MatchingAgentOutput,
        brief: OrchestratorBrief | None = None,
        parent_run_id: str | None = None,
        run_llm_assessment: bool = True,
    ) -> ExplainerAgentOutput:
        brief = brief or OrchestratorBrief()
        candidates = list(matching_output.classified_matches)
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
        assessments_by_pair: dict[str, dict[str, Any]] = {}
        total_tokens_in = 0
        total_tokens_out = 0

        # Group by (applicant_id, project_id) so each LLM call assesses 1 applicant against 1 project's jobs
        by_app_proj: dict[tuple[str, str], list[ClassifiedApplicantMatch]] = {}
        for m in candidates:
            by_app_proj.setdefault((m.applicant_id, m.project_id), []).append(m)

        top_pairs = sorted(
            by_app_proj.items(),
            key=lambda kv: max((j.skill_coverage for j in kv[1]), default=0.0),
            reverse=True,
        )[:15]

        if run_llm_assessment and top_pairs:
            sem = asyncio.Semaphore(max(get_settings().JOB_MATCH_LLM_CONCURRENCY, 6))

            async def _assess_one(
                app_id: str, pid: str, matches_list: list[ClassifiedApplicantMatch]
            ):
                async with sem:
                    proj_usage: dict[str, int] = {"tokens_in": 0, "tokens_out": 0}
                    profile = matches_list[0].profile
                    proj_payload = {
                        "project_id": pid,
                        "jobs": [
                            {
                                **m.raw_job,
                                "job_id": m.job_id,
                                "title": m.job_title,
                                "matched_skills": [
                                    ms.get("name", str(ms)) if isinstance(ms, dict) else str(ms)
                                    for ms in m.matched_skills
                                ],
                                "missing_skills": m.missing_skills,
                            }
                            for m in matches_list
                        ],
                    }
                    assessed_proj, a_warnings = await assess_single_project(
                        project_item=proj_payload,
                        profile=profile,
                        lang=brief.lang,
                        parent_run_id=parent_run_id,
                        usage_out=proj_usage,
                    )
                    return app_id, assessed_proj, a_warnings, proj_usage

            results = await asyncio.gather(
                *(_assess_one(aid, pid, mlist) for (aid, pid), mlist in top_pairs),
                return_exceptions=True,
            )
            for res in results:
                if isinstance(res, Exception):
                    warnings.append({"code": "ASSESSMENT_FALLBACK", "message": str(res)})
                    continue
                app_id, assessed_proj, a_warnings, proj_usage = res
                total_tokens_in += proj_usage.get("tokens_in", 0)
                total_tokens_out += proj_usage.get("tokens_out", 0)
                for aw in a_warnings:
                    warnings.append({"code": aw, "message": aw})
                    if "INVALID" in aw or "UNVERIFIED" in aw:
                        rejected_hallucinations += 1
                for aj in assessed_proj.get("jobs", []):
                    jid = aj.get("job_id") or aj.get("id")
                    if jid:
                        assessments_by_pair[f"{jid}::{app_id}"] = aj

        explanations: dict[str, ApplicantExplanation] = {}
        for item in candidates:
            pair_key = f"{item.job_id}::{item.applicant_id}"
            asmt = assessments_by_pair.get(pair_key, {})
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

            explanations[pair_key] = ApplicantExplanation(
                applicant_id=item.applicant_id,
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
            explained_n=len(explanations),
            rejected_hallucinations=rejected_hallucinations,
            tokens_in=total_tokens_in,
            tokens_out=total_tokens_out,
        )
        return ExplainerAgentOutput(
            explanations=explanations,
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
        item: ClassifiedApplicantMatch,
        asmt: dict[str, Any],
        matched_reqs: list[str],
        lang: str,
    ) -> str:
        summary = str(asmt.get("summary") or "").strip()
        if summary:
            return summary

        matched_str = ", ".join(matched_reqs[:5]) if matched_reqs else ""
        missing_str = ", ".join(item.missing_skills[:5]) if item.missing_skills else ""
        if lang.lower() == "vi":
            if not matched_str:
                missing_part = f" Thiếu các kỹ năng: {missing_str}." if missing_str else ""
                return f"Hồ sơ chưa đáp ứng các kỹ năng chính của vị trí này.{missing_part}"
            missing_part = f" Cần bổ sung: {missing_str}." if missing_str else ""
            return f"Đáp ứng các kỹ năng: {matched_str}.{missing_part}"
        if not matched_str:
            missing_part = f" Missing skills: {missing_str}." if missing_str else ""
            return (
                f"Profile does not match the core skills required for this position.{missing_part}"
            )
        missing_part = f" Missing: {missing_str}." if missing_str else ""
        return f"Matches skills: {matched_str}.{missing_part}"
