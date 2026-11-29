import asyncio
import logging
from typing import Any, Literal

from pydantic_ai import RunContext

from app.agents.deps import AgentDeps
from app.core.config import get_settings
from app.core.logging import log_step
from app.documents.cv_text import get_cv_text
from app.features.applicant_ranking.bid_loader import (
    BidAccessForbiddenError,
    bids_to_applicants,
    fetch_bids_via_rpc,
)
from app.features.applicant_ranking.coordinator import ApplicantRankingCoordinator
from app.features.applicant_ranking.matching_agent import ApplicantMatchingAgent
from app.features.applicant_ranking.schemas import (
    ApplicantInput,
    ApplicantRankingResult,
    ApplicantRankingTaskInput,
    JobRankingBoard,
    TargetJobSpec,
)
from app.features.job_match.ports import PipelineOptions
from app.messaging.core_client import get_core_rpc

logger = logging.getLogger(__name__)
MAX_ALL_POSTED_JOBS = 5


def _format_fit_badge(fits: bool, classification_val: str, is_vi: bool) -> str:
    """Returns a single human-friendly fit badge without raw internal enum jargon."""
    cls_upper = (classification_val or "").upper()
    if not fits or cls_upper == "NO_MATCH":
        return "❌ Chưa phù hợp" if is_vi else "❌ Not a Fit"
    if cls_upper == "STRONG_MATCH":
        return "✅ Rất phù hợp" if is_vi else "✅ Strong Fit"
    if cls_upper == "PARTIAL_MATCH":
        return "🟡 Phù hợp một phần" if is_vi else "🟡 Partial Fit"
    return "🟠 Cần cân nhắc thêm" if is_vi else "🟠 Borderline Fit"


def render_applicant_ranking_markdown(
    result: ApplicantRankingResult,
    lang: str = "vi",
    pagination_info: tuple[int, int, int] | None = None,
) -> str:
    """Renders deterministic, grounded Markdown applicant leaderboards for UC3."""
    is_vi = lang.lower() == "vi"
    lines: list[str] = ["\n"]

    outcome_val = result.outcome.value if hasattr(result.outcome, "value") else str(result.outcome)

    if outcome_val == "NOT_A_CV":
        lines.append(
            "> ⚠️ **Các tài liệu đính kèm không phải là CV hợp lệ.** Vui lòng tải lên hồ sơ CV (PDF) của ứng viên."
            if is_vi
            else "> ⚠️ **Attached documents do not appear to be valid CVs.** Please upload applicant CV PDFs."
        )
        return "\n".join(lines) + "\n"

    if not result.boards:
        lines.append(
            "### Kết quả đánh giá ứng viên\n\nKhông tìm thấy dự án/công việc mục tiêu hoặc không có hồ sơ ứng viên hợp lệ để xếp hạng."
            if is_vi
            else "### Applicant Ranking Results\n\nNo target project/job or valid applicant CVs found to rank."
        )
        return "\n".join(lines) + "\n"

    lines.append(
        "### 🏆 Bảng xếp hạng ứng viên theo mức độ phù hợp\n"
        if is_vi
        else "### 🏆 Applicant Ranking by Job Fit\n"
    )

    for board in result.boards:
        proj_part = f" — {board.project_title}" if board.project_title else ""
        if is_vi:
            lines.append(f"#### 📌 Vị trí: {board.job_title}{proj_part}")
        else:
            lines.append(f"#### 📌 Position: {board.job_title}{proj_part}")

        if not board.ranked_applicants:
            lines.append(
                "- *Chưa có ứng viên hợp lệ cho vị trí này.*\n"
                if is_vi
                else "- *No valid applicants evaluated for this position.*\n"
            )
            continue

        for app in board.ranked_applicants:
            fit_badge = _format_fit_badge(app.fits, app.classification.value, is_vi)
            matched_str = (
                ", ".join(app.matched_skills)
                if app.matched_skills
                else ("Không có" if is_vi else "None")
            )
            missing_str = (
                ", ".join(app.missing_skills)
                if app.missing_skills
                else ("Không có" if is_vi else "None")
            )
            label = app.label or app.applicant_id
            if is_vi:
                lines.append(
                    f"**#{app.rank}. {label} — Độ phù hợp: {app.match_score}% ({fit_badge})**"
                )
                lines.append(f"- **Kỹ năng phù hợp:** {matched_str}")
                lines.append(f"- **Kỹ năng còn thiếu:** {missing_str}")
                if app.explanation:
                    lines.append(f"- **Đánh giá:** {app.explanation}")
            else:
                lines.append(f"**#{app.rank}. {label} — Match: {app.match_score}% ({fit_badge})**")
                lines.append(f"- **Matched Skills:** {matched_str}")
                lines.append(f"- **Missing Skills:** {missing_str}")
                if app.explanation:
                    lines.append(f"- **Assessment:** {app.explanation}")
            lines.append("")

    if result.invalid_applicants:
        inv_labels = ", ".join(
            a.get("label") or a.get("applicant_id", "") for a in result.invalid_applicants
        )
        lines.append(
            f"> ℹ️ **Hồ sơ không hợp lệ (bỏ qua):** {inv_labels}"
            if is_vi
            else f"> ℹ️ **Skipped invalid documents (NOT_A_CV):** {inv_labels}"
        )

    if pagination_info is not None:
        start_idx, end_idx, total_n = pagination_info
        if total_n > end_idx:
            next_batch_n = min(MAX_ALL_POSTED_JOBS, total_n - end_idx)
            lines.append(
                f'> 📌 **Đang hiển thị vị trí {start_idx}–{end_idx}/{total_n}** — nhắn **"tiếp tục"** để đánh giá {next_batch_n} vị trí tiếp theo, hoặc nêu tên dự án/vị trí cụ thể.'
                if is_vi
                else f'> 📌 **Showing positions {start_idx}–{end_idx} of {total_n}** — reply **"continue"** to evaluate the next {next_batch_n}, or name a specific project/job.'
            )
        elif start_idx > 1 and total_n > 0:
            lines.append(
                f"> ✅ **Đã hiển thị xong tất cả vị trí ({start_idx}–{end_idx}/{total_n}).**"
                if is_vi
                else f"> ✅ **Finished showing all positions ({start_idx}–{end_idx} of {total_n}).**"
            )

    return "\n".join(lines) + "\n"


async def rank_applicants_for_job(
    ctx: RunContext[AgentDeps],
    scope: Literal["single", "all_posted"] = "single",
    project_query: str = "",
    project_id: str = "",
    job_id: str = "",
    offset: int = 0,
    lang: str = "vi",
) -> dict[str, Any]:
    """
    UC3: Screens and ranks applicant CVs against a specific project/job (`scope="single"`
    with `project_id`, `job_id`, or `project_query` title) OR across all open posted projects
    (`scope="all_posted"`).

    Automatically fetches submitted applicant Bids (and their `attachmentCvUrl` PDFs) from
    Occupify Core via RabbitMQ (`core.bid.list`) and feeds them to the coordinator in small
    batches. If the user manually attached CV PDFs in the current turn, ranks those instead.
    """
    if ctx.deps.job_match_memo is not None:
        return ctx.deps.job_match_memo

    settings = get_settings()
    core_rpc = ctx.deps.rpc or get_core_rpc()
    coordinator = ApplicantRankingCoordinator(
        db_session=ctx.deps.db,
        core_rpc=core_rpc,
    )

    def on_stage(stage: str) -> None:
        if ctx.deps.on_progress:
            if asyncio.iscoroutinefunction(ctx.deps.on_progress):
                asyncio.create_task(ctx.deps.on_progress(stage))
            else:
                ctx.deps.on_progress(stage)

    # 1. Check if user explicitly attached CV PDFs in the current turn
    turn_shas: list[str] = list(getattr(ctx.deps, "turn_documents", None) or [])
    manual_applicants: list[ApplicantInput] = []
    if turn_shas:
        for idx, sha in enumerate(turn_shas, start=1):
            cv_obj = await get_cv_text(sha, session=ctx.deps.db)
            cv_str = cv_obj.text if cv_obj is not None else ""
            default_label = f"Ứng viên #{idx}" if lang.lower() == "vi" else f"Applicant #{idx}"
            manual_applicants.append(
                ApplicantInput(
                    applicant_id=f"app-{idx}",
                    label=default_label,
                    cv_text=cv_str,
                )
            )

    # 2. Gather target jobs & applicants, then invoke ONE central Coordinator
    #    (Coordinator internally batches MatchingAgent for large pools and aggregates centrally)
    all_applicants: list[ApplicantInput] = []
    resolved_jobs: list[TargetJobSpec] = []
    safe_offset = max(0, int(offset or 0))
    total_jobs_found = 0
    pagination_info: tuple[int, int, int] | None = None

    try:
        async with asyncio.timeout(settings.JOB_MATCH_TOOL_TIMEOUT_S):
            if manual_applicants:
                all_applicants = manual_applicants
            else:
                # Default UC3 path: resolve target jobs DB-first (Task 63), then fetch Bids via RabbitMQ
                matcher = ApplicantMatchingAgent(db_session=ctx.deps.db, core_rpc=core_rpc)
                probe_task = ApplicantRankingTaskInput(
                    scope=scope,
                    project_id=project_id.strip() or None,
                    job_id=job_id.strip() or None,
                    project_query=project_query.strip(),
                    lang=lang,
                )
                resolved_jobs, _ = await matcher._resolve_target_jobs(
                    task=probe_task, user=ctx.deps.user
                )
                total_jobs_found = len(resolved_jobs)

                if not resolved_jobs:
                    block = (
                        "\n> ⚠️ **Không tìm thấy dự án/công việc phù hợp** để đánh giá ứng viên.\n"
                        if lang.lower() == "vi"
                        else "\n> ⚠️ **No matching project or job found** to screen applicants.\n"
                    )
                    ctx.deps.job_match_block = block
                    summary = {
                        "outcome": "NO_TARGET_JOBS",
                        "boardCount": 0,
                        "applicantCount": 0,
                        "boards": [],
                        "warnings": ["NO_TARGET_JOBS"],
                    }
                    ctx.deps.job_match_memo = summary
                    return summary

                if scope == "all_posted":
                    if safe_offset >= total_jobs_found:
                        block = (
                            f"\n> ✅ **Đã đánh giá hết toàn bộ {total_jobs_found} vị trí đang mở.**\n"
                            if lang.lower() == "vi"
                            else f"\n> ✅ **All {total_jobs_found} open positions have already been evaluated.**\n"
                        )
                        ctx.deps.job_match_block = block
                        summary = {
                            "outcome": "NO_MORE_JOBS",
                            "boardCount": 0,
                            "applicantCount": 0,
                            "offset": safe_offset,
                            "nextOffset": total_jobs_found,
                            "totalJobs": total_jobs_found,
                            "hasMore": False,
                            "boards": [],
                            "warnings": ["NO_MORE_JOBS"],
                        }
                        ctx.deps.job_match_memo = summary
                        return summary
                    resolved_jobs = resolved_jobs[safe_offset : safe_offset + MAX_ALL_POSTED_JOBS]
                    if total_jobs_found > MAX_ALL_POSTED_JOBS:
                        pagination_info = (
                            safe_offset + 1,
                            safe_offset + len(resolved_jobs),
                            total_jobs_found,
                        )

                for jd in resolved_jobs:
                    bids = await fetch_bids_via_rpc(
                        core_rpc,
                        project_id=jd.project_id,
                        job_id=jd.job_id,
                        employer_id=ctx.deps.user.user_id,
                        status="PENDING",
                    )
                    if not bids:
                        continue
                    job_applicants = await bids_to_applicants(
                        bids,
                        user=ctx.deps.user,
                        db_session=ctx.deps.db,
                        lang=lang,
                    )
                    for app_in in job_applicants:
                        if not app_in.target_job_id:
                            app_in = app_in.model_copy(update={"target_job_id": jd.job_id})
                        all_applicants.append(app_in)

                # Graceful fallback: if Core had 0 bids, check previous session attachments
                if not all_applicants and ctx.deps.session_id and ctx.deps.db is not None:
                    from app.db.repositories.chat import ChatRepository

                    repo = ChatRepository(ctx.deps.db)
                    messages, _ = await repo.get_messages(
                        ctx.deps.session_id, ctx.deps.user.user_id, page=1, limit=50
                    )
                    hist_shas: list[str] = []
                    filename_by_sha: dict[str, str] = {}
                    for msg in reversed(messages):
                        for att in msg.attachments or []:
                            if isinstance(att, dict):
                                sha = att.get("sha256")
                                if sha and sha not in hist_shas:
                                    hist_shas.append(str(sha))
                                    if att.get("filename"):
                                        filename_by_sha[str(sha)] = str(att["filename"])
                        if hist_shas:
                            break
                    for idx, sha in enumerate(hist_shas, start=1):
                        cv_obj = await get_cv_text(sha, session=ctx.deps.db)
                        cv_str = cv_obj.text if cv_obj is not None else ""
                        default_label = (
                            f"Ứng viên #{idx}" if lang.lower() == "vi" else f"Applicant #{idx}"
                        )
                        all_applicants.append(
                            ApplicantInput(
                                applicant_id=f"app-{idx}",
                                label=filename_by_sha.get(sha) or default_label,
                                cv_text=cv_str,
                            )
                        )

                if not all_applicants:
                    block = (
                        "\n> ℹ️ **Chưa có hồ sơ ứng tuyển (bid) nào** cho dự án/công việc này trên hệ thống. Bạn cũng có thể đính kèm trực tiếp CV (PDF) để đánh giá.\n"
                        if lang.lower() == "vi"
                        else "\n> ℹ️ **No applicant bids found** for this project/job yet. You may also attach CV PDFs directly to screen them.\n"
                    )
                    ctx.deps.job_match_block = block
                    summary = {
                        "outcome": "NO_APPLICANTS",
                        "boardCount": 0,
                        "applicantCount": 0,
                        "boards": [],
                        "warnings": ["NO_APPLICANTS"],
                    }
                    ctx.deps.job_match_memo = summary
                    return summary

            # 3. Single centralized Coordinator run (internally batches MatchingAgent & aggregates)
            task = ApplicantRankingTaskInput(
                scope=scope,
                project_id=project_id.strip() or None,
                job_id=job_id.strip() or None,
                project_query=project_query.strip(),
                target_jobs=resolved_jobs,
                applicants=all_applicants,
                lang=lang,
            )
            result = await coordinator.execute(
                task=task,
                user=ctx.deps.user,
                deps=ctx.deps,
                options=PipelineOptions(),
                on_stage=on_stage,
            )
    except BidAccessForbiddenError:
        block = (
            "\n> 🔒 **Bạn không có quyền xem hồ sơ ứng tuyển của dự án/công việc này.** Chỉ chủ dự án mới có thể đánh giá và xếp hạng ứng viên.\n"
            if lang.lower() == "vi"
            else "\n> 🔒 **You do not have permission to view applicants for this project/job.** Only the project owner can screen and rank applicants.\n"
        )
        ctx.deps.job_match_block = block
        summary = {
            "outcome": "FORBIDDEN",
            "boardCount": 0,
            "applicantCount": 0,
            "boards": [],
            "warnings": ["FORBIDDEN"],
        }
        ctx.deps.job_match_memo = summary
        return summary
    except TimeoutError:
        block = (
            "\n> ⏱️ **Quá trình xếp hạng ứng viên vượt quá thời gian cho phép.** Vui lòng thử lại với ít CV hơn.\n"
            if lang.lower() == "vi"
            else "\n> ⏱️ **Applicant ranking timed out.** Please retry with fewer CVs.\n"
        )
        ctx.deps.job_match_block = block
        return {
            "outcome": "RUN_TIMEOUT",
            "boardCount": 0,
            "applicantCount": len(all_applicants),
            "boards": [],
            "warnings": ["RUN_TIMEOUT"],
        }
    except Exception as exc:
        logger.exception("Error executing rank_applicants_for_job: %s", exc)
        block = (
            "\n> ⚠️ **Đã xảy ra lỗi khi xếp hạng ứng viên.** Vui lòng thử lại sau.\n"
            if lang.lower() == "vi"
            else "\n> ⚠️ **An error occurred during applicant ranking.** Please try again later.\n"
        )
        ctx.deps.job_match_block = block
        return {
            "outcome": "INTERNAL_ERROR",
            "boardCount": 0,
            "applicantCount": len(all_applicants),
            "boards": [],
            "warnings": ["INTERNAL_ERROR"],
        }

    ctx.deps.pipeline_tokens_in += result.tokens_in
    ctx.deps.pipeline_tokens_out += result.tokens_out
    ctx.deps.job_match_block = render_applicant_ranking_markdown(
        result, lang=lang, pagination_info=pagination_info
    )

    log_step(
        "applicant_ranking.end",
        run_id=result.run_id,
        parent_run_id=ctx.deps.parent_run_id,
        outcome=result.outcome.value,
        boards_n=len(result.boards),
        applicants_n=len(all_applicants),
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
        cost_usd=result.cost_usd,
    )

    def _board_summary(b: JobRankingBoard) -> dict[str, Any]:
        return {
            "projectId": b.project_id,
            "jobId": b.job_id,
            "fittingCount": b.fitting_count,
            "applicants": [
                {
                    "rank": a.rank,
                    "applicantId": a.applicant_id,
                    "label": a.label,
                    "matchScore": a.match_score,
                    "fits": a.fits,
                }
                for a in b.ranked_applicants
            ],
        }

    next_offset = safe_offset + len(resolved_jobs)
    has_more = scope == "all_posted" and total_jobs_found > next_offset
    summary = {
        "outcome": result.outcome.value,
        "boardCount": len(result.boards),
        "applicantCount": len(all_applicants),
        "offset": safe_offset,
        "nextOffset": next_offset,
        "totalJobs": total_jobs_found or len(result.boards),
        "hasMore": has_more,
        "invalidApplicants": [a["applicant_id"] for a in result.invalid_applicants],
        "boards": [_board_summary(b) for b in result.boards],
        "warnings": [w.get("code", "") for w in result.warnings],
    }
    ctx.deps.job_match_memo = summary
    return summary
