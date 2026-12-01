"""The background index must leave the HTTP event loop available to chat/streaming."""

import asyncio
import threading
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.health import router
from app.features.job_match.index import sync


@pytest.mark.parametrize("worker", ["batch", "single"])
@pytest.mark.parametrize("phase", ["loading", "encoding"])
async def test_index_work_does_not_block_health_requests(test_db, monkeypatch, worker, phase):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocking_work():
        entered.set()
        release.wait(timeout=2)  # Safety release so the old implementation fails rather than hangs.
        finished.set()

    class Embedder:
        def embed(self, texts):
            if phase == "encoding":
                blocking_work()
            return [[0.0] * 1024 for _ in texts]

    def load_embedder():
        if phase == "loading":
            blocking_work()
        return Embedder()

    project = {
        "id": "synthetic-project",
        "title": "Website",
        "status": "OPEN",
        "jobs": [{"id": "synthetic-job", "title": "Developer", "status": "RECRUITING"}],
    }
    rpc = AsyncMock()
    rpc.call.return_value = {"ok": True, "data": {"data": [project], "paging": {"totalPages": 1}}}
    maker = async_sessionmaker(test_db.bind, expire_on_commit=False)
    monkeypatch.setattr(sync, "get_sessionmaker", lambda: maker)
    monkeypatch.setattr(sync, "get_embedder", load_embedder)
    # PostgreSQL vector upsert is external to this event-loop regression; metadata is real SQLite.
    monkeypatch.setattr(sync, "upsert_jobs", AsyncMock(return_value=1))
    monkeypatch.setattr(sync, "get_expected_index_source", lambda: "synthetic")
    app = FastAPI()
    app.include_router(router)

    job = asyncio.create_task(
        sync.sync_all_jobs_in_background(core_rpc=rpc)
        if worker == "batch"
        else sync.sync_single_project(project)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health")
        assert response.status_code == 200
        assert not finished.is_set(), (
            "HTTP could only respond after synchronous index work blocked the event loop"
        )
    finally:
        release.set()
        result = await job
    assert result == 1


@pytest.mark.parametrize("provided", [False, True])
async def test_batch_waits_before_threaded_loader_and_preserves_injected_embedder(
    monkeypatch, provided
):
    import app.ml

    events = []
    loop_thread = threading.get_ident()
    injected = object()

    async def wait():
        events.append("wait")

    def load():
        events.append("load")
        assert threading.get_ident() != loop_thread
        return injected

    class RPC:
        async def call(self, method, payload):
            events.append("rpc")
            return {"ok": True, "data": {"data": []}}

    def rpc():
        events.append("resolve_rpc")
        return RPC()

    monkeypatch.setattr(app.ml, "wait_for_models_loaded", wait)
    monkeypatch.setattr(sync, "get_embedder", load)
    monkeypatch.setattr(sync, "get_core_rpc", rpc)
    result = await sync.sync_all_jobs_in_background(embedder=injected if provided else None)
    assert result == 0
    assert events == (
        ["resolve_rpc", "rpc"] if provided else ["wait", "load", "resolve_rpc", "rpc"]
    )
