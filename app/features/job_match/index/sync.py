import asyncio
import logging
import time
from typing import Any

from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.logging import log_step
from app.db.models import IndexMetaModel, JobIndexRow, utc_now
from app.db.session import get_sessionmaker
from app.features.job_match.index.store import (
    delete_job_by_id,
    delete_jobs_by_project,
    get_expected_index_source,
    upsert_jobs,
)
from app.features.job_match.ports import IndexRow
from app.features.job_match.sanitize import DOC_TEXT_VERSION, sanitize_project
from app.messaging.broker import publish_event
from app.messaging.core_client import get_core_rpc
from app.messaging.topology import PROJECT_SYNC_REQUEST_ROUTING_KEY
from app.ml import get_embedder

logger = logging.getLogger(__name__)


async def sync_single_project(
    project: dict[str, Any],
    embedder: Any = None,
) -> int:
    """
    Sanitizes, embeds, and atomically upserts/deletes a single project and its jobs in job_index.
    Called when a project.created or project.updated event arrives over RabbitMQ.
    """
    proj_id = str(project.get("id") or project.get("projectId") or "")
    if not proj_id:
        return 0

    proj_status = str(project.get("status") or "OPEN").upper()

    session_maker = get_sessionmaker()
    async with session_maker() as session:
        if proj_status != "OPEN":
            # Project is closed/archived; remove all associated jobs from active search index
            deleted = await delete_jobs_by_project(session, proj_id)
            log_step("job_sync.project_deactivated", project_id=proj_id, deleted=deleted)
            return 0

        # Sanitize project and jobs
        rows = sanitize_project(project)
        recruiting_rows = [r for r in rows if r.job_status == "RECRUITING"]
        closed_job_ids = [r.job_id for r in rows if r.job_status != "RECRUITING"]

        # Remove any jobs that are filled or closed
        for cjid in closed_job_ids:
            await delete_job_by_id(session, cjid)

        if not recruiting_rows:
            await delete_jobs_by_project(session, proj_id)
            return 0

        if embedder is None:
            embedder = await asyncio.to_thread(get_embedder)

        texts = [r.doc_text for r in recruiting_rows]
        vectors = await asyncio.to_thread(embedder.embed, texts)

        upserted = await upsert_jobs(session, recruiting_rows, vectors)
        log_step("job_sync.project_upserted", project_id=proj_id, jobs_n=upserted)
        return upserted


async def sync_all_jobs_in_background(
    batch_size: int | None = None,
    core_rpc: Any = None,
    embedder: Any = None,
) -> int:
    """
    Background worker that queries core_rpc (paged), sanitizes projects,
    generates embeddings in small batches, and atomically upserts
    into PostgreSQL job_index without wiping the table or blocking API requests.
    """
    import gc

    from app.ml import wait_for_models_loaded

    settings = get_settings()
    eff_batch_size = max(1, int(batch_size or settings.STARTUP_JOB_SYNC_BATCH_SIZE))
    t0 = time.perf_counter()
    logger.info("Starting background batch sync of job index (batch_size=%d)...", eff_batch_size)

    if embedder is None:
        # Wait for background model loader to finish so we never double-load bge-m3 concurrently
        await wait_for_models_loaded()
        embedder = await asyncio.to_thread(get_embedder)
    if core_rpc is None:
        core_rpc = get_core_rpc()

    page = 0
    all_recruiting_rows: list[IndexRow] = []

    while True:
        try:
            reply = await core_rpc.call("core.project.search", {"page": page, "size": 50})
        except Exception as exc:
            logger.warning("Background sync RPC call failed on page %d: %s", page, exc)
            break

        if not reply or not reply.get("ok"):
            break

        projects = reply.get("data", {}).get("data", [])
        if not projects:
            break

        for p in projects:
            proj_status = str(p.get("status") or "OPEN").upper()
            if proj_status != "OPEN":
                continue
            sanitized_rows = sanitize_project(p)
            for r in sanitized_rows:
                if r.project_status == "OPEN" and r.job_status == "RECRUITING":
                    all_recruiting_rows.append(r)

        paging = reply.get("data", {}).get("paging", {})
        total_pages = paging.get("totalPages", 1)
        if page >= total_pages - 1:
            break
        page += 1

    if not all_recruiting_rows:
        logger.info("Background sync found 0 recruiting jobs to sync.")
        return 0

    session_maker = get_sessionmaker()

    # Incremental diff: skip jobs already embedded with identical doc_text
    existing_docs: dict[str, str] = {}
    async with session_maker() as session:
        existing_res = await session.execute(select(JobIndexRow.job_id, JobIndexRow.doc_text))
        existing_docs = {str(jid): str(doc or "") for jid, doc in existing_res.all()}

    rows_to_embed = [r for r in all_recruiting_rows if existing_docs.get(r.job_id) != r.doc_text]
    skipped_n = len(all_recruiting_rows) - len(rows_to_embed)
    if skipped_n > 0:
        logger.info(
            "Background sync incremental check: %d unchanged (skipped), %d new/updated to embed.",
            skipped_n,
            len(rows_to_embed),
        )

    # Batch embedding and upsert (small batches + periodic GC to keep RSS flat on 200+ live projects)
    total_synced = 0
    for batch_idx, i in enumerate(range(0, len(rows_to_embed), eff_batch_size)):
        batch = rows_to_embed[i : i + eff_batch_size]
        texts = [r.doc_text for r in batch]
        # create_task schedules a coroutine on the API loop; encoding must leave
        # that loop free to consume streaming LLM responses and serve requests.
        vectors = await asyncio.to_thread(embedder.embed, texts)

        async with session_maker() as session:
            await upsert_jobs(session, batch, vectors)
            total_synced += len(batch)

        if (batch_idx + 1) % 4 == 0:
            gc.collect()
        await asyncio.sleep(0.02)

    # Update index_meta
    settings = get_settings()
    async with session_maker() as session:
        meta_res = await session.execute(select(IndexMetaModel).where(IndexMetaModel.id == 1))
        meta_row = meta_res.scalar_one_or_none()
        cnt_res = await session.execute(select(func.count(JobIndexRow.job_id)))
        current_jobs_count = cnt_res.scalar() or total_synced

        if meta_row is None:
            meta_row = IndexMetaModel(
                id=1,
                embed_model=settings.EMBEDDER_MODEL,
                dim=settings.EMBEDDING_DIM,
                source=get_expected_index_source(),
                doc_text_version=DOC_TEXT_VERSION,
                built_at=utc_now(),
                jobs_n=current_jobs_count,
            )
            session.add(meta_row)
        else:
            meta_row.embed_model = settings.EMBEDDER_MODEL
            meta_row.dim = settings.EMBEDDING_DIM
            meta_row.source = get_expected_index_source()
            meta_row.doc_text_version = DOC_TEXT_VERSION
            meta_row.built_at = utc_now()
            meta_row.jobs_n = current_jobs_count
        await session.commit()

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    logger.info("Background sync complete: %d jobs synced in %d ms", total_synced, elapsed_ms)
    log_step("index.sync_complete", jobs_n=total_synced, ms=elapsed_ms)
    return total_synced


def _row_to_index_row(row: JobIndexRow) -> IndexRow:
    return IndexRow(
        job_id=row.job_id,
        project_id=row.project_id,
        project_title=row.project_title,
        project_description=row.project_description,
        job_title=row.job_title,
        job_description=row.job_description,
        skills=list(row.skills or []),
        requirements=list(row.requirements or []),
        salary_type=row.salary_type,
        budget_min=row.budget_min,
        budget_max=row.budget_max,
        experience_level=row.experience_level,
        period=row.period,
        hours_per_day=row.hours_per_day,
        project_status=row.project_status,
        job_status=row.job_status,
        doc_text=row.doc_text,
    )


async def ensure_project_in_db(
    session: Any,
    project_id: str,
    core_rpc: Any = None,
    embedder: Any = None,
) -> list[IndexRow]:
    """
    DB-first cache-aside lookup for a specific project_id.
    1. Checks local PostgreSQL job_index first (avoids distributed RPC to Core).
    2. On DB cache miss, publishes sync request event via RabbitMQ producer,
       fetches latest project & jobs via core.project.get RPC, upserts into DB,
       and returns the synced IndexRow list.
    """
    stmt = select(JobIndexRow).where(JobIndexRow.project_id == project_id)
    res = await session.execute(stmt)
    existing = list(res.scalars().all())
    if existing:
        log_step("job_sync.cache_hit", project_id=project_id, jobs_n=len(existing))
        return [_row_to_index_row(r) for r in existing]

    log_step("job_sync.cache_miss", project_id=project_id)
    await publish_event(
        PROJECT_SYNC_REQUEST_ROUTING_KEY,
        {"projectId": project_id, "reason": "cache_miss"},
    )

    if core_rpc is None:
        core_rpc = get_core_rpc()
    try:
        reply = await core_rpc.call("core.project.get", {"projectId": project_id})
    except Exception as exc:
        log_step(
            "job_sync.producer_error",
            project_id=project_id,
            error_type=type(exc).__name__,
        )
        return []

    if not reply or not reply.get("ok"):
        log_step("job_sync.producer_not_found", project_id=project_id)
        return []

    outer = reply.get("data") or {}
    project_data = outer.get("data") if isinstance(outer.get("data"), dict) else outer
    if not project_data or not isinstance(project_data, dict):
        return []

    upserted = await sync_single_project(project_data, embedder=embedder)
    log_step("job_sync.producer_synced", project_id=project_id, jobs_n=upserted)

    res_after = await session.execute(stmt)
    rows_after = list(res_after.scalars().all())
    return [_row_to_index_row(r) for r in rows_after]
