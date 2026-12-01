from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.deps import AgentDeps
from app.core.security import CurrentUser
from app.documents.cv_text import CvText, cache_cv_text
from app.features.applicant_ranking.chat_tool import (
    rank_applicants_for_job,
    render_applicant_ranking_markdown,
)
from app.features.applicant_ranking.schemas import (
    ApplicantRankingResult,
    JobRankingBoard,
    MatchClassification,
    VerifiedRankedApplicant,
)
from app.features.chat.agent import chat_agent
from app.features.job_match.schemas import RunOutcome, RunStatus


def test_rank_applicants_tool_registered_on_chat_agent():
    tool_names = set(chat_agent._function_toolset.tools.keys())
    assert "rank_applicants_for_job" in tool_names
    assert "match_jobs_for_cv" in tool_names


def test_render_applicant_ranking_markdown_formats_board_and_invalid_cvs():
    res = ApplicantRankingResult(
        run_id="r1",
        trace_id="t1",
        status=RunStatus.SUCCEEDED,
        outcome=RunOutcome.OK,
        boards=[
            JobRankingBoard(
                project_id="p1",
                job_id="j1",
                project_title="Hospital Platform",
                job_title="Java Backend",
                fitting_count=1,
                ranked_applicants=[
                    VerifiedRankedApplicant(
                        rank=1,
                        applicant_id="app-1",
                        label="Ứng viên #1",
                        project_id="p1",
                        job_id="j1",
                        job_title="Java Backend",
                        match_score=86,
                        fits=True,
                        classification=MatchClassification.STRONG_MATCH,
                        matched_skills=["Java", "Spring Boot"],
                        missing_skills=[],
                        explanation="Rất phù hợp.",
                    )
                ],
            )
        ],
        invalid_applicants=[
            {"applicant_id": "app-2", "label": "Ứng viên #2", "reason": "NOT_A_CV"}
        ],
    )
    md = render_applicant_ranking_markdown(res, lang="vi", pagination_info=(1, 5, 12))
    assert "Bảng xếp hạng ứng viên" in md
    assert "Java Backend — Hospital Platform" in md
    assert "#1. Ứng viên #1 — Độ phù hợp: 86% (✅ Rất phù hợp)" in md
    assert "STRONG_MATCH" not in md
    assert "**Hồ sơ không hợp lệ (bỏ qua):** Ứng viên #2" in md
    assert "Đang hiển thị vị trí 1–5/12" in md
    assert 'nhắn **"tiếp tục"**' in md


@pytest.mark.asyncio
async def test_rank_applicants_for_job_forwards_scope_and_renders_block():
    user = CurrentUser(user_id="pm-1", role="ROLE_USER", email="pm@example.com")
    await cache_cv_text(
        "sha-uc3-1", CvText(text="# SKILLS\nJava, Spring Boot\n# EXPERIENCE\n4y Java", removed={})
    )

    ctx = MagicMock()
    ctx.deps = AgentDeps(user=user, turn_documents=["sha-uc3-1"])

    fake_result = ApplicantRankingResult(
        run_id="r1",
        trace_id="t1",
        status=RunStatus.SUCCEEDED,
        outcome=RunOutcome.OK,
        boards=[
            JobRankingBoard(
                project_id="p1",
                job_id="j1",
                project_title="Hospital Platform",
                job_title="Java Backend",
                fitting_count=1,
                ranked_applicants=[
                    VerifiedRankedApplicant(
                        rank=1,
                        applicant_id="app-1",
                        label="Ứng viên #1",
                        project_id="p1",
                        job_id="j1",
                        job_title="Java Backend",
                        match_score=88,
                        fits=True,
                        classification=MatchClassification.STRONG_MATCH,
                        matched_skills=["Java"],
                    )
                ],
            )
        ],
        tokens_in=4000,
        tokens_out=600,
        cost_usd=0.0006,
    )

    with patch(
        "app.features.applicant_ranking.chat_tool.ApplicantRankingCoordinator.execute",
        new_callable=AsyncMock,
        return_value=fake_result,
    ) as mock_exec:
        summary = await rank_applicants_for_job(
            ctx, scope="all_posted", project_query="", lang="vi"
        )

    assert summary["outcome"] == "OK"
    assert summary["boardCount"] == 1
    assert summary["applicantCount"] == 1
    assert ctx.deps.job_match_block is not None
    assert "Ứng viên #1" in ctx.deps.job_match_block
    called_task = mock_exec.call_args.kwargs["task"]
    assert called_task.scope == "all_posted"


@pytest.mark.asyncio
async def test_rank_applicants_for_job_falls_back_to_session_history_attachments():
    user = CurrentUser(user_id="pm-2", role="ROLE_USER", email="pm2@example.com")
    await cache_cv_text("sha-hist-1", CvText(text="# SKILLS\nJava, Spring Boot", removed={}))
    await cache_cv_text("sha-hist-2", CvText(text="# SKILLS\nReact, TypeScript", removed={}))

    fake_msg = MagicMock()
    fake_msg.attachments = [
        {"sha256": "sha-hist-1", "filename": "cv-a.pdf"},
        {"sha256": "sha-hist-2", "filename": "cv-d.pdf"},
    ]

    ctx = MagicMock()
    ctx.deps = AgentDeps(
        user=user,
        session_id="sess-123",
        db=MagicMock(),
        turn_documents=[],
    )

    fake_result = ApplicantRankingResult(
        run_id="r2",
        trace_id="t2",
        status=RunStatus.SUCCEEDED,
        outcome=RunOutcome.OK,
        boards=[],
    )

    from app.features.applicant_ranking.schemas import TargetJobSpec

    with (
        patch(
            "app.features.applicant_ranking.chat_tool.ApplicantMatchingAgent._resolve_target_jobs",
            new_callable=AsyncMock,
            return_value=([TargetJobSpec(project_id="p1", job_id="j1", title="Java Backend")], []),
        ),
        patch(
            "app.features.applicant_ranking.chat_tool.fetch_bids_via_rpc",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.db.repositories.chat.ChatRepository.get_messages",
            new_callable=AsyncMock,
            return_value=([fake_msg], 1),
        ),
        patch(
            "app.features.applicant_ranking.chat_tool.ApplicantRankingCoordinator.execute",
            new_callable=AsyncMock,
            return_value=fake_result,
        ) as mock_exec,
    ):
        summary = await rank_applicants_for_job(
            ctx, scope="single", project_query="Java Backend", lang="vi"
        )

    assert summary["applicantCount"] == 2
    called_task = mock_exec.call_args.kwargs["task"]
    assert [a.label for a in called_task.applicants] == ["cv-a.pdf", "cv-d.pdf"]


@pytest.mark.asyncio
async def test_rank_applicants_for_job_fetches_bids_via_rpc_and_batches_without_uploads():
    from app.features.applicant_ranking.schemas import TargetJobSpec

    user = CurrentUser(user_id="pm-3", role="ROLE_USER", email="pm3@example.com")
    jd = TargetJobSpec(
        project_id="a1000000-0000-0000-0000-000000000003",
        job_id="b1000000-0000-0000-0000-000000000301",
        project_title="Hospital Platform",
        title="Backend Developer (Java Spring Boot)",
        required_skills=["Java", "Spring Boot"],
    )
    fake_bids = [
        {
            "id": f"bid-{i}",
            "freelancer": {"id": f"f-{i}", "fullName": f"Candidate {i}"},
            "attachmentCvUrl": "",
            "message": f"# SKILLS\nJava, Spring Boot\n# EXPERIENCE\n{i}y backend",
            "proposedRate": 20_000_000,
            "weeklyCommitmentHours": "30 hours/week",
        }
        for i in range(1, 8)  # 7 bids -> 2 batches (5 + 2)
    ]

    ctx = MagicMock()
    ctx.deps = AgentDeps(user=user, turn_documents=[])

    def _fake_exec(**kwargs):
        task = kwargs["task"]
        return ApplicantRankingResult(
            run_id="r-batch",
            trace_id="t-batch",
            status=RunStatus.SUCCEEDED,
            outcome=RunOutcome.OK,
            boards=[
                JobRankingBoard(
                    project_id=jd.project_id,
                    job_id=jd.job_id,
                    project_title=jd.project_title,
                    job_title=jd.title,
                    fitting_count=len(task.applicants),
                    ranked_applicants=[
                        VerifiedRankedApplicant(
                            rank=idx,
                            applicant_id=a.applicant_id,
                            label=a.label,
                            project_id=jd.project_id,
                            job_id=jd.job_id,
                            job_title=jd.title,
                            match_score=80 + idx,
                            fits=True,
                            classification=MatchClassification.STRONG_MATCH,
                        )
                        for idx, a in enumerate(task.applicants, start=1)
                    ],
                )
            ],
            tokens_in=1000,
            tokens_out=200,
            cost_usd=0.001,
        )

    with (
        patch(
            "app.features.applicant_ranking.chat_tool.ApplicantMatchingAgent._resolve_target_jobs",
            new_callable=AsyncMock,
            return_value=([jd], []),
        ),
        patch(
            "app.features.applicant_ranking.chat_tool.fetch_bids_via_rpc",
            new_callable=AsyncMock,
            return_value=fake_bids,
        ),
        patch(
            "app.features.applicant_ranking.chat_tool.ApplicantRankingCoordinator.execute",
            new_callable=AsyncMock,
            side_effect=_fake_exec,
        ) as mock_exec,
    ):
        summary = await rank_applicants_for_job(
            ctx, scope="single", project_query="Backend Developer (Java Spring Boot)", lang="vi"
        )

    assert (
        mock_exec.await_count == 1
    )  # Single central Coordinator (batches MatchingAgent internally)
    assert summary["outcome"] == "OK"
    assert summary["applicantCount"] == 7
    assert len(summary["boards"][0]["applicants"]) == 7
    assert ctx.deps.pipeline_tokens_in == 1000


@pytest.mark.asyncio
async def test_rank_applicants_for_job_paginates_all_posted_with_offset():
    from app.features.applicant_ranking.schemas import TargetJobSpec

    user = CurrentUser(user_id="pm-page", role="ROLE_USER", email="pmp@example.com")
    eight_jobs = [
        TargetJobSpec(project_id=f"p{i}", job_id=f"j{i}", title=f"Job {i}", required_skills=["Go"])
        for i in range(1, 9)
    ]

    def _fake_exec(**kwargs):
        t = kwargs["task"]
        return ApplicantRankingResult(
            run_id="r-p",
            trace_id="t-p",
            status=RunStatus.SUCCEEDED,
            outcome=RunOutcome.OK,
            boards=[
                JobRankingBoard(
                    project_id=j.project_id,
                    job_id=j.job_id,
                    job_title=j.title,
                    fitting_count=0,
                    ranked_applicants=[],
                )
                for j in t.target_jobs
            ],
        )

    fake_bid = [
        {
            "id": "b-1",
            "freelancer": {"id": "f1", "fullName": "Dev 1"},
            "attachmentCvUrl": "",
            "message": "Go backend developer",
        }
    ]

    with (
        patch(
            "app.features.applicant_ranking.chat_tool.ApplicantMatchingAgent._resolve_target_jobs",
            new_callable=AsyncMock,
            return_value=(eight_jobs, []),
        ),
        patch(
            "app.features.applicant_ranking.chat_tool.fetch_bids_via_rpc",
            new_callable=AsyncMock,
            return_value=fake_bid,
        ),
        patch(
            "app.features.applicant_ranking.chat_tool.ApplicantRankingCoordinator.execute",
            new_callable=AsyncMock,
            side_effect=_fake_exec,
        ),
    ):
        ctx1 = MagicMock()
        ctx1.deps = AgentDeps(user=user, turn_documents=[])
        s1 = await rank_applicants_for_job(ctx1, scope="all_posted", offset=0, lang="vi")
        assert s1["offset"] == 0
        assert s1["nextOffset"] == 5
        assert s1["totalJobs"] == 8
        assert s1["hasMore"] is True
        assert [b["jobId"] for b in s1["boards"]] == ["j1", "j2", "j3", "j4", "j5"]
        assert "1–5/8" in ctx1.deps.job_match_block

        ctx2 = MagicMock()
        ctx2.deps = AgentDeps(user=user, turn_documents=[])
        s2 = await rank_applicants_for_job(ctx2, scope="all_posted", offset=5, lang="vi")
        assert s2["offset"] == 5
        assert s2["nextOffset"] == 8
        assert s2["totalJobs"] == 8
        assert s2["hasMore"] is False
        assert [b["jobId"] for b in s2["boards"]] == ["j6", "j7", "j8"]
        assert "6–8/8" in ctx2.deps.job_match_block

        ctx3 = MagicMock()
        ctx3.deps = AgentDeps(user=user, turn_documents=[])
        s3 = await rank_applicants_for_job(ctx3, scope="all_posted", offset=8, lang="vi")
        assert s3["outcome"] == "NO_MORE_JOBS"
        assert s3["hasMore"] is False
