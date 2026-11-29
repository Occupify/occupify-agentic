import asyncio
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from app.core.config import get_settings
from app.core.errors import PiiRemovalFailedError
from app.core.security import CurrentUser
from app.documents.cv_text import prepare_cv_text
from app.features.applicant_ranking.schemas import (
    ApplicantInput,
    ApplicantRankingResult,
    JobRankingBoard,
    VerifiedRankedApplicant,
)
from app.features.job_match.schemas import RunOutcome, RunStatus

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_BATCH_SIZE = 5
MAX_CV_DOWNLOAD_TIMEOUT_S = 20.0


class BidAccessForbiddenError(Exception):
    """Raised when Core Service rejects bid listing because the caller is not the project owner."""


def parse_weekly_hours_to_daily(weekly_hours: str | int | float | None) -> float | None:
    """Converts Bid.weeklyCommitmentHours (e.g. '20-30 hours/week' or '25') to hours/day."""
    if weekly_hours is None:
        return None
    if isinstance(weekly_hours, (int, float)):
        return round(float(weekly_hours) / 5.0, 2) if weekly_hours > 0 else None
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(weekly_hours))]
    if not nums:
        return None
    avg_weekly = sum(nums[:2]) / min(len(nums), 2)
    return round(avg_weekly / 5.0, 2) if avg_weekly > 0 else None


async def fetch_bids_via_rpc(
    core_rpc: Any,
    *,
    project_id: str | None = None,
    job_id: str | None = None,
    employer_id: str | None = None,
    status: str | None = "PENDING",
    page_size: int = 20,
    max_pages: int = 5,
) -> list[dict[str, Any]]:
    """
    Fetches submitted applicant Bids from Core Service via RabbitMQ RPC (`core.bid.list`).
    Handles paginated `RpcResponseFactory.page` envelopes cleanly.
    """
    if core_rpc is None:
        return []

    all_bids: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for page in range(max_pages):
        args: dict[str, Any] = {"page": page, "size": page_size}
        if project_id:
            args["projectId"] = project_id
        if job_id:
            args["jobId"] = job_id
        if employer_id:
            args["employerId"] = employer_id
        if status:
            args["status"] = status

        try:
            resp = await core_rpc.call("core.bid.list", args)
        except Exception as exc:
            logger.warning("RPC core.bid.list failed (page=%d): %s", page, exc)
            break

        if not isinstance(resp, dict) or not resp.get("ok"):
            err = resp.get("error") if isinstance(resp, dict) else None
            err_code = str((err or {}).get("code") or "").upper() if isinstance(err, dict) else ""
            err_msg = str((err or {}).get("message") or "") if isinstance(err, dict) else ""
            if "FORBIDDEN" in err_code or "permission" in err_msg.lower() or "403" in err_code:
                raise BidAccessForbiddenError(
                    err_msg or "You do not have permission to view bids for this project."
                )
            break

        outer = resp.get("data") or {}
        items = outer.get("data") if isinstance(outer, dict) else outer
        if not isinstance(items, list) or not items:
            break

        for item in items:
            if not isinstance(item, dict):
                continue
            bid_id = str(item.get("id") or "")
            if bid_id and bid_id in seen_ids:
                continue
            if bid_id:
                seen_ids.add(bid_id)
            all_bids.append(item)

        paging = outer.get("paging") if isinstance(outer, dict) else None
        if isinstance(paging, dict):
            total_pages = int(paging.get("totalPages", 1) or 1)
            if page + 1 >= total_pages:
                break
        elif len(items) < page_size:
            break

    return all_bids


async def _fetch_pdf_bytes(cv_url: str, max_bytes: int) -> bytes | None:
    """Downloads CV bytes from HTTP(S) URL (live Core S3/OCI) or repo-local file:// (mock Core)."""
    url = (cv_url or "").strip()
    if not url:
        return None

    parsed = urlparse(url)
    if parsed.scheme == "file":
        local_path = Path(unquote(parsed.path)).resolve()
        try:
            local_path.relative_to(REPO_ROOT)
        except ValueError:
            logger.warning("Refusing file:// CV URL outside repo root: %s", local_path)
            return None
        if not local_path.is_file():
            logger.warning("Local mock CV file not found: %s", local_path)
            return None
        data = await asyncio.to_thread(local_path.read_bytes)
        return data if len(data) <= max_bytes else None

    if parsed.scheme in ("http", "https"):
        try:
            async with httpx.AsyncClient(
                timeout=MAX_CV_DOWNLOAD_TIMEOUT_S, follow_redirects=True
            ) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                if len(resp.content) > max_bytes:
                    logger.warning(
                        "CV download exceeded max_bytes (%d > %d): %s",
                        len(resp.content),
                        max_bytes,
                        url,
                    )
                    return None
                return resp.content
        except Exception as exc:
            logger.warning("Failed to download CV from %s: %s", url, exc)
            return None

    return None


async def bids_to_applicants(
    bids: list[dict[str, Any]],
    *,
    user: CurrentUser,
    db_session: Any = None,
    lang: str = "vi",
    concurrency: int = 4,
) -> list[ApplicantInput]:
    """Downloads, extracts, PII-scrubs, and maps Core Bid dicts into ApplicantInput records."""
    settings = get_settings()
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _convert(idx: int, bid: dict[str, Any]) -> ApplicantInput:
        bid_id = str(bid.get("id") or f"bid-{idx}")
        freelancer = bid.get("freelancer") or {}
        freelancer_name = str(freelancer.get("fullName") or "").strip()
        default_label = f"Ứng viên #{idx}" if lang.lower() == "vi" else f"Applicant #{idx}"
        label = freelancer_name or default_label

        cv_url = str(bid.get("attachmentCvUrl") or "").strip()
        proposal_msg = str(bid.get("message") or "").strip()

        cv_text = ""
        if cv_url:
            async with sem:
                raw_bytes = await _fetch_pdf_bytes(cv_url, max_bytes=settings.PDF_MAX_BYTES)
                if raw_bytes:
                    try:
                        cv_obj = await prepare_cv_text(raw_bytes, user=user, session=db_session)
                        cv_text = cv_obj.text if hasattr(cv_obj, "text") else str(cv_obj)
                    except PiiRemovalFailedError:
                        logger.warning("PII removal failed for bid=%s CV", bid_id)
                        cv_text = ""
                    except Exception as exc:
                        logger.warning("CV extraction failed for bid=%s: %s", bid_id, exc)
                        cv_text = ""

        if not cv_text and proposal_msg:
            cv_text = proposal_msg

        proposed_rate = bid.get("proposedRate")
        expected_budget: float | None = None
        if proposed_rate is not None:
            try:
                expected_budget = float(proposed_rate)
            except (TypeError, ValueError):
                expected_budget = None

        daily_hours = parse_weekly_hours_to_daily(bid.get("weeklyCommitmentHours"))
        duration = str(bid.get("commitmentDuration") or "").strip() or None
        bid_job = bid.get("job") or {}
        bid_job_id = str(bid_job.get("id") or "").strip() or None

        return ApplicantInput(
            applicant_id=bid_id,
            label=label,
            cv_text=cv_text,
            target_job_id=bid_job_id,
            proposed_budget=expected_budget,
            proposed_hours_per_day=daily_hours,
            proposed_duration=duration,
        )

    tasks = [_convert(i, b) for i, b in enumerate(bids, start=1)]
    return list(await asyncio.gather(*tasks))


def chunk_applicants(
    applicants: list[ApplicantInput],
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> list[list[ApplicantInput]]:
    """Splits a list of applicants into small coordinator batches."""
    size = max(1, batch_size)
    return [applicants[i : i + size] for i in range(0, len(applicants), size)]


def merge_batch_results(
    batch_results: list[ApplicantRankingResult],
) -> ApplicantRankingResult:
    """
    Merges multiple small-batch ApplicantRankingResult objects into a single unified result,
    re-ranking applicants per job by match_score desc and aggregating token/cost telemetry.
    """
    if not batch_results:
        return ApplicantRankingResult(
            run_id="",
            trace_id="",
            status=RunStatus.SUCCEEDED,
            outcome=RunOutcome.NO_MATCH,
        )
    if len(batch_results) == 1:
        return batch_results[0]

    first = batch_results[0]
    boards_by_job: dict[str, JobRankingBoard] = {}
    apps_by_job: dict[str, list[VerifiedRankedApplicant]] = {}
    seen_app_per_job: dict[str, set[str]] = {}
    invalid_applicants: list[dict[str, str]] = []
    seen_invalid: set[str] = set()
    warnings: list[dict[str, Any]] = []

    total_tokens_in = 0
    total_tokens_out = 0
    total_cost_usd = 0.0

    for res in batch_results:
        total_tokens_in += res.tokens_in
        total_tokens_out += res.tokens_out
        total_cost_usd += res.cost_usd
        warnings.extend(res.warnings)

        for inv in res.invalid_applicants:
            aid = str(inv.get("applicant_id", ""))
            if aid and aid not in seen_invalid:
                seen_invalid.add(aid)
                invalid_applicants.append(inv)

        for board in res.boards:
            jid = board.job_id
            if jid not in boards_by_job:
                boards_by_job[jid] = JobRankingBoard(
                    project_id=board.project_id,
                    job_id=jid,
                    project_title=board.project_title,
                    job_title=board.job_title,
                )
                apps_by_job[jid] = []
                seen_app_per_job[jid] = set()

            for app in board.ranked_applicants:
                if app.applicant_id not in seen_app_per_job[jid]:
                    seen_app_per_job[jid].add(app.applicant_id)
                    apps_by_job[jid].append(app)

    merged_boards: list[JobRankingBoard] = []
    any_fitting = False
    any_valid = False
    for jid, board in boards_by_job.items():
        ranked = sorted(
            apps_by_job[jid],
            key=lambda a: (
                a.match_score,
                a.score_breakdown.get("coverage", 0.0),
                a.score_breakdown.get("rerank", 0.0),
            ),
            reverse=True,
        )
        reranked_list = [
            app.model_copy(update={"rank": idx}) for idx, app in enumerate(ranked, start=1)
        ]
        fitting_n = sum(1 for a in reranked_list if a.fits)
        if fitting_n > 0:
            any_fitting = True
        if reranked_list:
            any_valid = True
        merged_boards.append(
            board.model_copy(
                update={"ranked_applicants": reranked_list, "fitting_count": fitting_n}
            )
        )

    if any_fitting:
        outcome = RunOutcome.OK
    elif any_valid:
        outcome = RunOutcome.NO_MATCH
    elif invalid_applicants:
        outcome = RunOutcome.NOT_A_CV
    else:
        outcome = RunOutcome.NO_MATCH

    return ApplicantRankingResult(
        run_id=first.run_id,
        trace_id=first.trace_id,
        status=RunStatus.SUCCEEDED,
        outcome=outcome,
        boards=merged_boards,
        invalid_applicants=invalid_applicants,
        matching=first.matching,
        ranking=first.ranking,
        explainer=first.explainer,
        synthesis=first.synthesis,
        tokens_in=total_tokens_in,
        tokens_out=total_tokens_out,
        cost_usd=round(total_cost_usd, 6),
        warnings=warnings,
    )
