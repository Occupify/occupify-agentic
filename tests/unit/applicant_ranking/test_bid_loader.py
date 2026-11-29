from unittest.mock import AsyncMock

import pytest

from app.core.security import CurrentUser
from app.features.applicant_ranking.bid_loader import (
    bids_to_applicants,
    chunk_applicants,
    fetch_bids_via_rpc,
    merge_batch_results,
    parse_weekly_hours_to_daily,
)
from app.features.applicant_ranking.schemas import (
    ApplicantInput,
    ApplicantRankingResult,
    JobRankingBoard,
    MatchClassification,
    VerifiedRankedApplicant,
)
from app.features.job_match.schemas import RunOutcome, RunStatus
from app.messaging.mock_core import MockCoreRpc


def test_parse_weekly_hours_to_daily():
    assert parse_weekly_hours_to_daily("35 hours/week") == 7.0
    assert parse_weekly_hours_to_daily("20-30 hours/week") == 5.0
    assert parse_weekly_hours_to_daily(40) == 8.0
    assert parse_weekly_hours_to_daily(None) is None
    assert parse_weekly_hours_to_daily("flexible") is None


@pytest.mark.asyncio
async def test_mock_core_bid_list_returns_persona_bids_for_java_job():
    mock_rpc = MockCoreRpc()
    bids = await fetch_bids_via_rpc(
        mock_rpc,
        job_id="b1000000-0000-0000-0000-000000000301",
        status="PENDING",
    )
    assert len(bids) == 4
    assert all(b["job"]["id"] == "b1000000-0000-0000-0000-000000000301" for b in bids)
    assert all(str(b["attachmentCvUrl"]).startswith("file://") for b in bids)
    assert all(b["proposedRate"] > 0 for b in bids)


@pytest.mark.asyncio
async def test_fetch_bids_via_rpc_paginates_and_deduplicates():
    rpc = AsyncMock()
    rpc.call.side_effect = [
        {
            "ok": True,
            "data": {
                "data": [{"id": "b1"}, {"id": "b2"}],
                "paging": {"page": 0, "limit": 2, "total": 3, "totalPages": 2},
            },
        },
        {
            "ok": True,
            "data": {
                "data": [{"id": "b2"}, {"id": "b3"}],
                "paging": {"page": 1, "limit": 2, "total": 3, "totalPages": 2},
            },
        },
    ]
    bids = await fetch_bids_via_rpc(rpc, job_id="j1", page_size=2)
    assert [b["id"] for b in bids] == ["b1", "b2", "b3"]
    assert rpc.call.await_count == 2


@pytest.mark.asyncio
async def test_bids_to_applicants_falls_back_to_proposal_message_without_url():
    user = CurrentUser(user_id="pm-1", role="ROLE_USER", email="pm@test.com")
    bids = [
        {
            "id": "bid-1",
            "freelancer": {"id": "f1", "fullName": "Alice Dev"},
            "attachmentCvUrl": "",
            "message": "5 years Java Spring Boot and PostgreSQL experience.",
            "proposedRate": 28_000_000,
            "weeklyCommitmentHours": "30 hours/week",
        }
    ]
    apps = await bids_to_applicants(bids, user=user, lang="en")
    assert len(apps) == 1
    assert apps[0].applicant_id == "bid-1"
    assert apps[0].label == "Alice Dev"
    assert "Java Spring Boot" in apps[0].cv_text
    assert apps[0].proposed_budget == 28_000_000.0
    assert apps[0].proposed_hours_per_day == 6.0


def test_chunk_applicants_and_merge_batch_results_reranks_globally():
    apps = [ApplicantInput(applicant_id=f"a{i}", cv_text=f"CV {i}") for i in range(1, 8)]
    chunks = chunk_applicants(apps, batch_size=3)
    assert [len(c) for c in chunks] == [3, 3, 1]

    res1 = ApplicantRankingResult(
        run_id="r1",
        trace_id="t1",
        status=RunStatus.SUCCEEDED,
        outcome=RunOutcome.OK,
        boards=[
            JobRankingBoard(
                project_id="p1",
                job_id="j1",
                project_title="Hospital",
                job_title="Java Backend",
                fitting_count=1,
                ranked_applicants=[
                    VerifiedRankedApplicant(
                        rank=1,
                        applicant_id="a1",
                        label="App 1",
                        project_id="p1",
                        job_id="j1",
                        job_title="Java Backend",
                        match_score=72,
                        fits=True,
                        classification=MatchClassification.PARTIAL_MATCH,
                    )
                ],
            )
        ],
        tokens_in=1000,
        tokens_out=200,
        cost_usd=0.001,
    )
    res2 = ApplicantRankingResult(
        run_id="r2",
        trace_id="t1",
        status=RunStatus.SUCCEEDED,
        outcome=RunOutcome.OK,
        boards=[
            JobRankingBoard(
                project_id="p1",
                job_id="j1",
                project_title="Hospital",
                job_title="Java Backend",
                fitting_count=1,
                ranked_applicants=[
                    VerifiedRankedApplicant(
                        rank=1,
                        applicant_id="a2",
                        label="App 2",
                        project_id="p1",
                        job_id="j1",
                        job_title="Java Backend",
                        match_score=91,
                        fits=True,
                        classification=MatchClassification.STRONG_MATCH,
                    )
                ],
            )
        ],
        tokens_in=1200,
        tokens_out=300,
        cost_usd=0.0015,
    )

    merged = merge_batch_results([res1, res2])
    assert merged.outcome == RunOutcome.OK
    assert merged.tokens_in == 2200
    assert merged.tokens_out == 500
    assert merged.cost_usd == pytest.approx(0.0025)
    ranked = merged.boards[0].ranked_applicants
    assert [(a.rank, a.applicant_id, a.match_score) for a in ranked] == [
        (1, "a2", 91),
        (2, "a1", 72),
    ]
