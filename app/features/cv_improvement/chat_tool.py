"""Chat tools for Use Case 2: CV Improvement and Human-in-the-Loop review."""

import json
import logging
from typing import Any, Literal

from pydantic_ai import RunContext

from app.agents.deps import AgentDeps
from app.db.repositories.cv_improvement import (
    CvDecisionType,
    CvImprovementRepository,
    CvImprovementStep,
)
from app.features.cv_improvement.tools import _resolve_latest_session_id
from app.features.cv_improvement.workflow import CvImprovementWorkflow
from app.features.job_match.chat_tool import _find_candidate_cv
from app.messaging.core_client import get_core_rpc

logger = logging.getLogger(__name__)


async def _resolve_jd_text(
    ctx: RunContext[AgentDeps],
    target_jd: str | None = None,
    job_id: str | None = None,
) -> str | None:
    """Extracts JD text from explicit string, project ID via RPC, or chat context."""
    if target_jd and target_jd.strip():
        return target_jd.strip()

    if job_id and job_id.strip():
        try:
            rpc = getattr(ctx.deps, "rpc", None) or get_core_rpc()
            res = await rpc.call("core.project.get", {"projectId": job_id.strip()})
            if isinstance(res, dict) and res.get("ok"):
                proj = res.get("data") or res.get("project") or {}
                desc_text = proj.get("description") or proj.get("title") or ""
                skills = proj.get("requiredSkills") or []
                skills_str = ", ".join(skills) if skills else ""
                return f"Tiêu đề: {proj.get('title', '')}\nMô tả: {desc_text}\nKỹ năng: {skills_str}"
        except Exception as exc:
            logger.warning("Failed to fetch project detail via RPC for job_id %s: %s", job_id, exc)

    return None


async def review_and_improve_cv(
    ctx: RunContext[AgentDeps],
    target_jd: str | None = None,
    job_id: str | None = None,
) -> str:
    """Analyze user's CV against a Job Description (JD) and produce structured improvement suggestions.

    Call this tool whenever the user asks to review, optimize, evaluate, or improve their CV
    for a job, position, or freelance project.

    CRITICAL STOPPING RULE: After presenting the suggestions returned by this tool, you MUST STOP
    your turn. Do NOT auto-approve suggestions or call finalize_and_generate_cv automatically.
    You MUST ask the user to review the suggestions (Approve, Reject, or Edit) first.
    """
    if not ctx.deps.user or not ctx.deps.user.user_id:
        return "Lỗi: Người dùng chưa được xác thực."
    if not ctx.deps.db:
        return "Lỗi: Kết nối cơ sở dữ liệu không khả dụng."

    # 1. Locate candidate CV
    cv_obj = await _find_candidate_cv(ctx)
    if cv_obj is None or not cv_obj.text.strip():
        return (
            "> ⚠️ **Vui lòng đính kèm file CV (PDF)** để mình có thể phân tích "
            "kinh nghiệm và đưa ra các đề xuất cải thiện phù hợp nhất với JD."
        )

    # 2. Locate Target JD
    jd_text = await _resolve_jd_text(ctx, target_jd=target_jd, job_id=job_id)
    if not jd_text:
        return (
            "Vui lòng cung cấp mô tả công việc (JD), vị trí tuyển dụng mục tiêu hoặc mã dự án (job_id) "
            "để mình tiến hành đối chiếu và tối ưu hóa CV cho bạn."
        )

    # 3. Create session & run analysis
    async with ctx.deps.db_lock:
        workflow = CvImprovementWorkflow(ctx.deps.db)
        session = await workflow.start_session(
            user_id=ctx.deps.user.user_id,
            original_cv_text=cv_obj.text,
            target_jd_text=jd_text,
            chat_session_id=ctx.deps.session_id,
        )
        analyzed_session = await workflow.analyze(
            session_id=session.id,
            user_id=ctx.deps.user.user_id,
            deps=ctx.deps,
        )

    proposals = analyzed_session.proposals or {}
    target_role = proposals.get("target_role") or "Vị trí mục tiêu"
    summary_text = proposals.get("summary") or "Đã phân tích hồ sơ theo tiêu chuẩn JD."
    strengths = proposals.get("strengths") or []
    missing_skills = proposals.get("missing_skills") or []
    suggestions = proposals.get("suggestions") or []

    # 4. Build Markdown Response
    lines = [
        f"### 📋 Kết Quả Phân Tích & Đề Xuất Cải Thiện CV ({target_role})\n",
        f"**Đánh giá chung:** {summary_text}\n",
    ]

    if strengths:
        lines.append("**Điểm mạnh phù hợp:**")
        for s in strengths:
            lines.append(f"- ✓ {s}")
        lines.append("")

    if missing_skills:
        lines.append("**Khoảng cách kỹ năng cần lưu ý theo JD:**")
        for m in missing_skills:
            lines.append(f"- ⚠️ {m}")
        lines.append("")

    lines.append(f"### 📝 Danh Sách Đề Xuất Chỉnh Sửa ({len(suggestions)} gợi ý)\n")
    for idx, sug in enumerate(suggestions, start=1):
        s_id = sug.get("id", f"sug-{idx}")
        section = sug.get("section", "Phần chung")
        orig = sug.get("target_original_text", "")
        revised = sug.get("suggested_revised_text", "")
        reason = sug.get("reason", "")

        lines.append(f"#### Gợi ý #{s_id} [{section}]")
        lines.append(f"- **Văn bản gốc:** *\"{orig}\"*")
        lines.append(f"- **Đề xuất mới:** **\"{revised}\"**")
        lines.append(f"- **Lý do cải thiện:** {reason}")
        lines.append("")

    # 5. Embed structured JSON block for interactive UI cards
    payload = {
        "sessionId": analyzed_session.id,
        "targetRole": target_role,
        "suggestions": suggestions,
    }
    json_block = json.dumps(payload, ensure_ascii=False)
    lines.append(f"<!-- CV_SUGGESTIONS_START\n{json_block}\nCV_SUGGESTIONS_END -->\n")

    lines.append(
        "👉 **Bước tiếp theo:** Bạn vui lòng xem các đề xuất trên và chọn **[Chấp thuận]**, "
        "**[Từ chối]** hoặc **[Chỉnh sửa]** trực tiếp trên thẻ tương tác (hoặc phản hồi qua tin nhắn chat). "
        "Sau khi duyệt xong, bạn có thể bấm **[Áp dụng & Xuất PDF]** để tạo file CV hoàn chỉnh."
    )

    return "\n".join(lines)


async def record_cv_decisions(
    ctx: RunContext[AgentDeps],
    session_id: str | None = None,
    action: Literal["approve_all", "reject_all", "custom"] = "approve_all",
    decisions: list[dict[str, Any]] | None = None,
) -> str:
    """Record user decisions (Approve, Reject, or Edit) on CV improvement suggestions.

    Call this tool when the user states their approval or rejection choices in chat
    (e.g., 'Tôi đồng ý tất cả gợi ý', 'Tôi chấp thuận gợi ý 1, từ chối gợi ý 2').
    """
    if not ctx.deps.user or not ctx.deps.user.user_id:
        return "Lỗi: Người dùng chưa được xác thực."
    if not ctx.deps.db:
        return "Lỗi: Kết nối cơ sở dữ liệu không khả dụng."

    target_session_id = session_id or await _resolve_latest_session_id(ctx)
    if not target_session_id:
        return "Không tìm thấy phiên làm việc CV nào đang mở để ghi nhận quyết định."

    async with ctx.deps.db_lock:
        workflow = CvImprovementWorkflow(ctx.deps.db)
        session = await workflow.get_session(
            target_session_id, user_id=ctx.deps.user.user_id
        )

        decisions_list: list[dict[str, Any]] = []
        suggestions = (session.proposals or {}).get("suggestions", [])

        if action == "approve_all":
            for s in suggestions:
                decisions_list.append(
                    {
                        "suggestion_id": s.get("id"),
                        "decision": CvDecisionType.APPROVED,
                    }
                )
        elif action == "reject_all":
            for s in suggestions:
                decisions_list.append(
                    {
                        "suggestion_id": s.get("id"),
                        "decision": CvDecisionType.REJECTED,
                    }
                )
        elif decisions:
            decisions_list = decisions

        if not decisions_list:
            return "Chưa có quyết định nào được chỉ định."

        await workflow.batch_decide(
            session_id=target_session_id,
            decisions=decisions_list,
            user_id=ctx.deps.user.user_id,
        )

    approved_count = sum(
        1
        for d in decisions_list
        if d.get("decision") in (CvDecisionType.APPROVED, CvDecisionType.EDITED)
    )
    return (
        f"Đã ghi nhận quyết định thành công ({approved_count}/{len(decisions_list)} gợi ý được áp dụng). "
        "Bạn có muốn mình tiến hành áp dụng thay đổi và xuất file PDF CV ngay bây giờ không?"
    )
