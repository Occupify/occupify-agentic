"""Agent tool and helpers to finalize approved CV revisions and compile PDF."""

import re
from typing import Any, Literal

from pydantic import BaseModel
from pydantic_ai import RunContext
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deps import AgentDeps
from app.core.config import get_settings
from app.core.logging import log_step
from app.core.storage import LocalArtifactStorage
from app.db.models import CvImprovementSession
from app.db.repositories.cv_improvement import (
    CvDecisionType,
    CvImprovementRepository,
    CvImprovementStep,
)
from app.features.cv_generator.compiler import LocalCvCompiler
from app.features.cv_generator.remote_compiler import RemoteCvCompiler
from app.features.cv_generator.schemas import (
    CvContent,
    Education,
    Experience,
    GenerateCvInput,
    GenerateCvResult,
    Project,
    SkillGroup,
)
from app.features.cv_generator.service import CvGeneratorService
from app.features.cv_generator.storage import create_s3_storage
from app.features.cv_improvement.workflow import CvImprovementWorkflow


def _parse_dates(period: str | None) -> tuple[str | None, str | None, bool]:
    """Parse start_date, end_date, is_current from a loose period string."""
    if not period or not period.strip():
        return "2024", None, True

    matches = re.findall(r"\b\d{4}(?:-\d{2})?\b", period)
    is_current = any(
        kw in period.lower() for kw in ("present", "hiện", "nay", "current", "now")
    )

    if not matches:
        return "2024", None, True

    if len(matches) == 1:
        return matches[0], None, True

    start, end = matches[0], matches[1]
    if start > end:
        start, end = end, start

    if is_current:
        return start, None, True
    return start, end, False


def resume_data_to_cv_content(raw_data: dict[str, Any] | BaseModel) -> CvContent:
    """Convert raw resume dictionary or ResumeData model into strict CvContent."""
    data = raw_data.model_dump() if isinstance(raw_data, BaseModel) else dict(raw_data)

    # If data is already in CvContent format
    if "skill_groups" in data and "experience" in data:
        return CvContent.model_validate(data)

    headline = data.get("title") or data.get("full_name") or "Ứng viên"
    summary = data.get("summary") or "Chuyên viên giàu kinh nghiệm và trách nhiệm."

    # Skills mapping
    raw_skills = data.get("skills") or []
    if isinstance(raw_skills, list) and raw_skills:
        skill_groups = [
            SkillGroup(
                label="Kỹ năng chuyên môn",
                items=[str(s) for s in raw_skills if str(s).strip()][:30]
                or ["Kỹ năng chuyên môn"],
            )
        ]
    else:
        skill_groups = [
            SkillGroup(label="Kỹ năng chuyên môn", items=["Kỹ năng chuyên môn"])
        ]

    # Experience mapping
    raw_exp = data.get("experiences") or []
    experiences = []
    for exp in raw_exp:
        role = exp.get("role") or "Chuyên viên"
        company = exp.get("company") or "Doanh nghiệp"
        period = exp.get("period")
        start_date, end_date, is_current = _parse_dates(period)
        bullets = [b for b in (exp.get("bullet_points") or []) if b.strip()]
        if not bullets:
            bullets = ["Đảm nhiệm các công việc chuyên môn và dự án theo yêu cầu."]

        experiences.append(
            Experience(
                company=company,
                roles=[role],
                employment_type=None,
                location=None,
                start_date=start_date,
                end_date=end_date if not is_current else None,
                is_current=is_current,
                team_size=None,
                bullets=bullets[:30],
            )
        )

    # Project mapping
    raw_proj = data.get("projects") or []
    projects = []
    for proj in raw_proj:
        name = proj.get("name") or "Dự án"
        role = proj.get("role") or "Thành viên"
        tech = proj.get("tech_stack") or ["Công nghệ chung"]
        bullets = [b for b in (proj.get("bullet_points") or []) if b.strip()]
        if not bullets:
            bullets = ["Tham gia thiết kế, phát triển và tối ưu hóa hệ thống."]

        projects.append(
            Project(
                name=name,
                roles=[role],
                technologies=[t for t in tech if t.strip()][:30] or ["Công nghệ"],
                start_date="2024",
                end_date=None,
                is_current=False,
                team_size=None,
                bullets=bullets[:30],
            )
        )

    # Education mapping
    raw_edu = data.get("education") or []
    education = []
    for edu in raw_edu:
        inst = edu.get("institution") or "Đại học"
        degree = edu.get("degree") or "Cử nhân"
        period = edu.get("period")
        start_date, end_date, is_current = _parse_dates(period)

        education.append(
            Education(
                institution=inst,
                degree=degree,
                major=None,
                location=None,
                start_date=start_date,
                end_date=end_date if not is_current else None,
                is_current=False,
                is_expected=False,
                gpa=None,
                highlights=[],
            )
        )

    return CvContent(
        headline=headline,
        summary=summary,
        skill_groups=skill_groups,
        experience=experiences,
        projects=projects,
        education=education,
        certifications=[],
        additional_sections=[],
    )


def _get_cv_generator_service(deps: AgentDeps | None = None) -> CvGeneratorService:
    """Resolve CvGeneratorService with S3 storage or local fallback."""
    if deps and deps.cv_generator_service:
        return deps.cv_generator_service

    settings = get_settings()

    # Storage: Prefer OCI/S3, fallback to LocalArtifactStorage
    try:
        storage = create_s3_storage(settings)
    except Exception:
        storage = LocalArtifactStorage(ttl_seconds=settings.CV_GENERATOR_LINK_TTL_S)

    # Compiler: Prefer Remote compiler service if URL provided, fallback to LocalCvCompiler
    if settings.CV_COMPILER_URL:
        compiler = RemoteCvCompiler(settings.CV_COMPILER_URL)
    else:
        compiler = LocalCvCompiler()

    service = CvGeneratorService(
        compiler, storage, timeout_s=settings.CV_GENERATOR_TIMEOUT_S
    )
    if deps:
        deps.cv_generator_service = service
    return service


async def _resolve_latest_session_id(
    ctx: RunContext[AgentDeps],
) -> str | None:
    """Finds the most recent active CvImprovementSession for this chat turn."""
    if not ctx.deps.db or not ctx.deps.user:
        return None

    stmt = (
        select(CvImprovementSession.id)
        .where(CvImprovementSession.user_id == ctx.deps.user.user_id)
        .order_by(desc(CvImprovementSession.updated_at))
        .limit(1)
    )
    if ctx.deps.session_id:
        chat_stmt = stmt.where(
            CvImprovementSession.chat_session_id == ctx.deps.session_id
        )
        res = await ctx.deps.db.execute(chat_stmt)
        found_id = res.scalar_one_or_none()
        if found_id:
            return str(found_id)

    res = await ctx.deps.db.execute(stmt)
    found_id = res.scalar_one_or_none()
    return str(found_id) if found_id else None


async def execute_cv_finalization(
    db: AsyncSession,
    session_id: str,
    user_id: str,
    deps: AgentDeps | None = None,
    template_id: Literal["classic"] = "classic",
    language: Literal["vi", "en"] = "vi",
    service: CvGeneratorService | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Core logic to finalize CV improvement session and generate PDF artifacts."""
    workflow = CvImprovementWorkflow(db)
    session = await workflow.get_session(session_id, user_id=user_id)

    # Step 1: Apply approved revisions if not already applied
    if not session.revised_resume_data:
        if not session.user_decisions:
            # If user asks to finalize without manual itemized choices, auto-approve proposals
            suggestions = (session.proposals or {}).get("suggestions", [])
            if suggestions:
                auto_decisions = [
                    {"suggestion_id": s.get("id"), "decision": CvDecisionType.APPROVED}
                    for s in suggestions
                    if s.get("id")
                ]
                session = await workflow.batch_decide(
                    session_id=session.id,
                    decisions=auto_decisions,
                    user_id=user_id,
                )
            else:
                return (
                    False,
                    "Không thể xuất CV: Chưa có gợi ý nào được người dùng chấp thuận.",
                    {},
                )
        session = await workflow.resume(session_id, user_id=user_id, deps=deps)

    if not session.revised_resume_data:
        return (
            False,
            "Không thể tạo CV: Không tìm thấy dữ liệu CV sau khi áp dụng thay đổi.",
            {},
        )

    # Step 2: Convert to CvContent schema
    cv_content = resume_data_to_cv_content(session.revised_resume_data)

    # Step 3: Run CV generator service
    generator_service = service or _get_cv_generator_service(deps)
    payload = GenerateCvInput(template_id=template_id, language=language, cv=cv_content)
    result: GenerateCvResult = await generator_service.generate(
        payload, owner_id=user_id
    )

    if result.status != "succeeded":
        error_code = result.error.code if result.error else "UNKNOWN_ERROR"
        return (
            False,
            f"Quá trình sinh file PDF thất bại với mã lỗi: {error_code}.",
            {"error_code": error_code},
        )

    # Step 4: Extract artifact links
    pdf_file = next((f for f in result.files if f.format == "pdf"), None)
    tex_file = next((f for f in result.files if f.format == "tex"), None)
    pdf_url = pdf_file.download_url if pdf_file else None

    # Step 5: Update session state in DB
    repo = CvImprovementRepository(db)
    await repo.save_revised_resume(
        session_id=session.id,
        resume_data=session.revised_resume_data,
        pdf_url=pdf_url,
    )
    await repo.transition_step(session.id, CvImprovementStep.PDF_GENERATED)

    # Step 6: Construct markdown report
    approved_count = sum(
        1
        for d in (session.user_decisions or {}).values()
        if d.get("decision") in (CvDecisionType.APPROVED, CvDecisionType.EDITED)
    )

    lines = [
        "## Xuất CV Hoàn Tất",
        f"- **Trạng thái:** Thành công ({result.page_count} trang A4)",
        f"- **Số thay đổi đã áp dụng:** {approved_count} gợi ý",
    ]
    if pdf_url:
        lines.append(f"- **Tải CV (PDF):** [{pdf_file.filename}]({pdf_url})")
    if tex_file and tex_file.download_url:
        lines.append(
            f"- **Mã nguồn LaTeX (.tex):** [{tex_file.filename}]({tex_file.download_url})"
        )

    lines.append(
        "\nBạn có thể tải file PDF về để nộp hồ sơ hoặc mở file .tex để tiếp tục tùy biến theo nhu cầu."
    )
    message = "\n".join(lines)

    log_step(
        "cv_improvement.finalized",
        session_id=session_id,
        pdf_url=pdf_url,
        pages=result.page_count,
    )

    return (
        True,
        message,
        {
            "pdf_url": pdf_url,
            "page_count": result.page_count,
            "session_id": session.id,
        },
    )


async def finalize_and_generate_cv(
    ctx: RunContext[AgentDeps],
    session_id: str | None = None,
    template_id: Literal["classic"] = "classic",
    language: Literal["vi", "en"] = "vi",
) -> str:
    """Finalize approved CV improvements, compile LaTeX/PDF, and return download link.

    Call after the user has reviewed and approved CV suggestions, or when user explicitly asks
    to finalize, apply changes, and export/download the updated CV.
    """
    if not ctx.deps.user or not ctx.deps.user.user_id:
        return "Lỗi: Người dùng chưa được xác thực."

    if not ctx.deps.db:
        return "Lỗi: Kết nối cơ sở dữ liệu không khả dụng."

    target_session_id = session_id or await _resolve_latest_session_id(ctx)
    if not target_session_id:
        return "Lỗi: Không tìm thấy phiên làm việc CV nào đang mở để xuất file."

    async with ctx.deps.db_lock:
        ok, message, _ = await execute_cv_finalization(
            db=ctx.deps.db,
            session_id=target_session_id,
            user_id=ctx.deps.user.user_id,
            deps=ctx.deps,
            template_id=template_id,
            language=language,
        )
        return message

