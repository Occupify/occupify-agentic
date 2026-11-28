from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.features.job_match.index.sync import ensure_project_in_db
from app.messaging.consumers import _unwrap_project_reply


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, initial_rows, after_rows=None):
        self.calls = 0
        self.initial_rows = initial_rows
        self.after_rows = after_rows if after_rows is not None else initial_rows

    async def execute(self, stmt):
        self.calls += 1
        return _FakeResult(self.initial_rows if self.calls == 1 else self.after_rows)


def _sample_db_row(project_id="proj-1", job_id="job-1"):
    return SimpleNamespace(
        job_id=job_id,
        project_id=project_id,
        project_title="Backend API",
        project_description="FastAPI project",
        job_title="Python Dev",
        job_description="Build APIs",
        skills=["Python", "FastAPI"],
        requirements=["3+ years Python"],
        salary_type="FIXED",
        budget_min=1000,
        budget_max=2000,
        experience_level="INTERMEDIATE",
        period="MONTH",
        hours_per_day=4.0,
        project_status="OPEN",
        job_status="RECRUITING",
        doc_text="Python Dev FastAPI",
    )


def test_unwrap_project_reply_handles_nested_contract_shape():
    reply = {
        "ok": True,
        "data": {
            "statusCode": 200,
            "data": {"id": "proj-1", "title": "API", "status": "OPEN", "jobs": []},
        },
    }
    unwrapped = _unwrap_project_reply(reply)
    assert unwrapped["id"] == "proj-1"
    assert _unwrap_project_reply({"ok": False, "error": {"code": "NOT_FOUND"}}) == {}


@pytest.mark.asyncio
async def test_ensure_project_in_db_cache_hit_skips_rpc():
    session = _FakeSession(initial_rows=[_sample_db_row()])
    core_rpc = AsyncMock()

    rows = await ensure_project_in_db(session, "proj-1", core_rpc=core_rpc)

    assert len(rows) == 1
    assert rows[0].project_id == "proj-1"
    core_rpc.call.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_project_in_db_cache_miss_triggers_producer_and_upserts():
    synced_row = _sample_db_row("proj-2", "job-2")
    session = _FakeSession(initial_rows=[], after_rows=[synced_row])

    core_rpc = AsyncMock()
    core_rpc.call.return_value = {
        "ok": True,
        "data": {
            "statusCode": 200,
            "data": {
                "id": "proj-2",
                "title": "Backend API",
                "status": "OPEN",
                "jobs": [{"id": "job-2", "title": "Python Dev", "status": "RECRUITING"}],
            },
        },
    }

    with (
        patch(
            "app.features.job_match.index.sync.publish_event", new_callable=AsyncMock
        ) as mock_pub,
        patch(
            "app.features.job_match.index.sync.sync_single_project", new_callable=AsyncMock
        ) as mock_sync,
    ):
        mock_sync.return_value = 1
        rows = await ensure_project_in_db(session, "proj-2", core_rpc=core_rpc)

    mock_pub.assert_awaited_once()
    core_rpc.call.assert_awaited_once_with("core.project.get", {"projectId": "proj-2"})
    mock_sync.assert_awaited_once()
    assert len(rows) == 1
    assert rows[0].job_id == "job-2"
