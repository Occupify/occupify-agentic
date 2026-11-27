"""Synthetic file SQLite and optional unique PostgreSQL schema, never app DB."""

import asyncio
import os
import uuid

import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.security import CurrentUser

OWNER = CurrentUser(user_id="draft-owner", role="USER")
OTHER = CurrentUser(user_id="other-owner", role="USER")
DIGEST = "a" * 64


@pytest.fixture(params=["sqlite", "postgresql"])
async def draft_maker(request, tmp_path, monkeypatch):
    from app.core.config import get_settings
    from app.db.models import Base, ChatSession

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    schema = "draft_test_" + uuid.uuid4().hex
    if request.param == "postgresql":
        url = os.environ.get("TEST_PG_URL")
        if not url:
            pytest.skip("TEST_PG_URL not set; PostgreSQL race evidence unavailable")
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    else:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'draft.db'}", connect_args={"timeout": 0.1}
        )

        @event.listens_for(engine.sync_engine, "connect")
        def fk_on(connection, record):
            connection.execute("PRAGMA foreign_keys=ON")

    names = (
        "chat_sessions",
        "chat_messages",
        "task_checkpoints",
        "uc5_requirement_sessions",
        "project_drafts",
        "project_draft_changes",
        "project_draft_previews",
        "project_draft_turn_receipts",
    )
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in names])
        )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                ChatSession(id="draft-chat", user_id=OWNER.user_id, title="New", uc5_generation=2),
                ChatSession(id="unmarked", user_id=OWNER.user_id, title="Old empty"),
                ChatSession(id="foreign", user_id=OTHER.user_id, title="Foreign", uc5_generation=2),
            ]
        )
        await db.commit()
    try:
        yield maker
    finally:
        if request.param == "postgresql":
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


def service(db, user=OWNER):
    from app.features.project_drafts.service import ProjectDraftService

    return ProjectDraftService(db, user)


async def initial(maker):
    async with maker() as db:
        return await service(db).bootstrap(
            "draft-chat", client_message_id="first", input_digest=DIGEST
        )


async def test_bootstrap_is_bound_atomic_and_replays_without_new_rows(draft_maker):
    from app.db.models import (
        ChatSession,
        ProjectDraft,
        ProjectDraftChange,
        ProjectDraftTurnReceipt,
        TaskCheckpoint,
    )

    first = await initial(draft_maker)
    assert first.state.revision == 1 and not first.replayed
    async with draft_maker() as db:
        replay = await service(db).bootstrap(
            "draft-chat", client_message_id="first", input_digest=DIGEST
        )
        assert replay.replayed and replay.state == first.state
        assert (await db.get(ChatSession, "draft-chat")).uc5_binding == "project_draft_v2"
        for model in (ProjectDraft, ProjectDraftChange, ProjectDraftTurnReceipt, TaskCheckpoint):
            assert await db.scalar(select(func.count()).select_from(model)) == 1
        cp = await db.scalar(select(TaskCheckpoint))
        assert cp.user_id == OWNER.user_id and cp.task_type == "project_draft_v2"


async def test_fact_commit_digest_replay_and_stale_revision(draft_maker):
    from app.features.project_drafts.routing import DraftConflict
    from app.features.project_drafts.schemas import FactCandidate

    await initial(draft_maker)
    async with draft_maker() as db:
        svc = service(db)
        candidates = [FactCandidate(field_id="title", raw_text="Salon", value="Salon")]
        changed = await svc.apply(
            "draft-chat", 1, candidates, client_message_id="edit", input_digest="b" * 64
        )
        assert changed.state.revision == 2 and changed.state.slots["title"].value == "Salon"
        replay = await svc.apply(
            "draft-chat", 1, candidates, client_message_id="edit", input_digest="b" * 64
        )
        assert replay.replayed and replay.receipt_id == changed.receipt_id
        with pytest.raises(DraftConflict):
            await svc.apply(
                "draft-chat", 2, candidates, client_message_id="edit", input_digest="c" * 64
            )
        with pytest.raises(DraftConflict):
            await svc.apply(
                "draft-chat", 1, candidates, client_message_id="new", input_digest="b" * 64
            )
        assert (await svc.get_state("draft-chat")) == changed.state
        assert len(await svc.history("draft-chat")) == 2


@pytest.mark.parametrize("bootstrap", [True, False])
async def test_failure_after_flush_rolls_back_entire_transaction(
    draft_maker, monkeypatch, bootstrap
):
    from app.db.models import ChatSession, ProjectDraft, ProjectDraftChange, ProjectDraftTurnReceipt
    from app.features.project_drafts.schemas import FactCandidate

    before = None if bootstrap else (await initial(draft_maker)).state
    async with draft_maker() as db:
        svc = service(db)

        async def fail(state):
            await db.flush()
            raise RuntimeError("synthetic checkpoint failure")

        monkeypatch.setattr(svc.repo, "_checkpoint", fail)
        with pytest.raises(RuntimeError, match="synthetic checkpoint"):
            if bootstrap:
                await svc.bootstrap("draft-chat", client_message_id="first", input_digest=DIGEST)
            else:
                await svc.apply(
                    "draft-chat",
                    1,
                    [FactCandidate(field_id="title", value="A", raw_text="A")],
                    client_message_id="edit",
                    input_digest="b" * 64,
                )
    async with draft_maker() as db:
        row = await db.get(ChatSession, "draft-chat")
        assert row.uc5_binding == (None if bootstrap else "project_draft_v2")
        for model in (ProjectDraft, ProjectDraftChange, ProjectDraftTurnReceipt):
            assert await db.scalar(select(func.count()).select_from(model)) == (
                0 if bootstrap else 1
            )
        if before:
            assert await service(db).get_state("draft-chat") == before


async def test_unmarked_foreign_and_off_flag_cannot_bootstrap(draft_maker, monkeypatch):
    from app.core.config import get_settings
    from app.core.errors import AppError
    from app.db.models import ChatSession, ProjectDraft

    async with draft_maker() as db:
        for session in ("unmarked", "foreign", "absent"):
            with pytest.raises(AppError):
                await service(db).bootstrap(session, client_message_id="x", input_digest=DIGEST)
        monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", False)
        with pytest.raises(AppError) as error:
            await service(db).bootstrap("draft-chat", client_message_id="x", input_digest=DIGEST)
        assert error.value.error_code == "UC5_V2_UNAVAILABLE"
        assert await db.scalar(select(func.count()).select_from(ProjectDraft)) == 0
        assert (await db.get(ChatSession, "unmarked")).uc5_generation is None


async def test_foreign_denied_before_state_history_or_receipt_queries(draft_maker):
    from app.core.errors import AppError

    await initial(draft_maker)
    queries = []
    engine = draft_maker.kw["bind"]

    def capture(conn, cursor, statement, params, context, many):
        queries.append(statement.lower())

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with draft_maker() as db:
            svc = service(db, OTHER)
            for read in (
                svc.get_state("draft-chat"),
                svc.history("draft-chat"),
                svc.receipt("draft-chat", "first"),
            ):
                with pytest.raises(AppError):
                    await read
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert queries and all("project_draft" not in q and "task_checkpoint" not in q for q in queries)


async def test_concurrent_bootstrap_and_revision_cas_have_one_winner(draft_maker):
    from app.core.errors import AppError
    from app.db.models import ProjectDraft, ProjectDraftChange, ProjectDraftTurnReceipt
    from app.features.project_drafts.schemas import FactCandidate

    async def bootstrap():
        async with draft_maker() as db:
            try:
                return await service(db).bootstrap(
                    "draft-chat", client_message_id="first", input_digest=DIGEST
                )
            except AppError as exc:
                return exc

    results = await asyncio.gather(bootstrap(), bootstrap())
    assert any(not isinstance(r, Exception) for r in results)
    async with draft_maker() as db:
        for model in (ProjectDraft, ProjectDraftChange, ProjectDraftTurnReceipt):
            assert await db.scalar(select(func.count()).select_from(model)) == 1

    async def edit(value):
        async with draft_maker() as db:
            try:
                return await service(db).apply(
                    "draft-chat",
                    1,
                    [FactCandidate(field_id="title", value=value, raw_text=value)],
                    client_message_id=value,
                    input_digest="b" * 64,
                )
            except AppError as exc:
                return exc

    results = await asyncio.gather(edit("One"), edit("Two"))
    assert sum(not isinstance(r, Exception) for r in results) == 1
    async with draft_maker() as db:
        assert (await service(db).get_state("draft-chat")).revision == 2
        assert len(await service(db).history("draft-chat")) == 2


async def test_invalid_and_date_candidates_are_persisted_as_issues(draft_maker):
    from app.features.project_drafts.schemas import FactCandidate

    await initial(draft_maker)
    async with draft_maker() as db:
        result = await service(db).apply(
            "draft-chat",
            1,
            [
                FactCandidate(field_id="title", value="Salon", raw_text="Salon"),
                FactCandidate(field_id="due_date", value="tomorrow", raw_text="tomorrow"),
            ],
            client_message_id="facts",
            input_digest="b" * 64,
        )
    async with draft_maker() as db:
        state = await service(db).get_state("draft-chat")
        assert state == result.state
        assert state.slots["title"].value == "Salon"
        assert state.slots["due_date"].status == "UNSET"
        assert state.issues[-1].raw_text == "tomorrow"
        assert state.issues[-1].code == "DATE_POLICY_UNAVAILABLE"


async def test_history_preview_immutability_and_state_identity_guard(draft_maker):
    from app.db.models import ProjectDraft, ProjectDraftChange, ProjectDraftPreview

    first = await initial(draft_maker)
    async with draft_maker() as db:
        history = await db.scalar(select(ProjectDraftChange))
        history.operation = "tampered"
        with pytest.raises(ValueError, match="immutable"):
            await db.commit()
        await db.rollback()
        preview = ProjectDraftPreview(
            draft_id=first.state.draft_id,
            version=1,
            source_revision=1,
            bound_revision=2,
            content_hash="a" * 64,
            snapshot={"synthetic": True},
        )
        db.add(preview)
        await db.commit()
        preview.snapshot = {"tampered": True}
        with pytest.raises(ValueError, match="immutable"):
            await db.commit()
        await db.rollback()
        bad = first.state.model_dump(mode="json") | {"owner_id": OTHER.user_id}
        await db.execute(update(ProjectDraft).values(state=bad))
        await db.commit()
        from app.features.project_drafts.routing import DraftConflict

        with pytest.raises(DraftConflict, match="identity"):
            await service(db).get_state("draft-chat")


async def test_migration_preserves_populated_legacy_database_and_is_idempotent(tmp_path):
    from app.db.migrations.uc5_v2_m2 import upgrade

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA foreign_keys=ON"))
        await conn.execute(
            text(
                "CREATE TABLE chat_sessions (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(100) NOT NULL, title VARCHAR(255) NOT NULL, message_count INTEGER, busy_since DATETIME, created_at DATETIME, updated_at DATETIME)"
            )
        )
        await conn.execute(
            text("CREATE INDEX ix_chat_sessions_user_updated ON chat_sessions(user_id,updated_at)")
        )
        await conn.execute(
            text(
                "CREATE TABLE chat_messages(id VARCHAR(36) PRIMARY KEY, session_id VARCHAR(36) REFERENCES chat_sessions(id) ON DELETE CASCADE, display_text TEXT)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE uc5_requirement_sessions(session_id VARCHAR(36) PRIMARY KEY REFERENCES chat_sessions(id), user_id TEXT, state JSON, revision INTEGER)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE uc5_requirement_changes(id TEXT PRIMARY KEY, session_id TEXT REFERENCES uc5_requirement_sessions(session_id), old_value JSON)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE uc5_specification_versions(session_id TEXT REFERENCES uc5_requirement_sessions(session_id), version INTEGER, specification JSON, PRIMARY KEY(session_id,version))"
            )
        )
        for session in ("legacy", "old-general", "empty"):
            await conn.execute(
                text(
                    "INSERT INTO chat_sessions(id,user_id,title,message_count) VALUES (:s,'owner','old',0)"
                ),
                {"s": session},
            )
        await conn.execute(
            text("INSERT INTO chat_messages VALUES ('message','legacy','Old advice')")
        )
        await conn.execute(
            text(
                "INSERT INTO uc5_requirement_sessions VALUES ('legacy','owner','{\"schema\":\"v1\"}',7)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO uc5_requirement_changes VALUES ('history','legacy','{\"raw\":\"old\"}')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO uc5_specification_versions VALUES ('legacy',3,'{\"title\":\"old spec\"}')"
            )
        )
        before = {
            t: (await conn.execute(text(f"SELECT * FROM {t}"))).all()
            for t in (
                "chat_messages",
                "uc5_requirement_sessions",
                "uc5_requirement_changes",
                "uc5_specification_versions",
            )
        }
        await upgrade(conn)
        await upgrade(conn)
        for table, rows in before.items():
            assert (await conn.execute(text(f"SELECT * FROM {table}"))).all() == rows
        assert (
            await conn.execute(
                text("SELECT id,uc5_generation,uc5_binding FROM chat_sessions ORDER BY id")
            )
        ).all() == [("empty", None, None), ("legacy", None, None), ("old-general", None, None)]
        assert not (await conn.execute(text("PRAGMA foreign_key_check"))).all()
        assert "ix_chat_sessions_user_updated" in [
            r[1] for r in (await conn.execute(text("PRAGMA index_list(chat_sessions)"))).all()
        ]
    await engine.dispose()


async def test_sqlite_busy_does_not_initialize_or_rewrite_state(draft_maker):
    from app.db.models import ChatSession, ProjectDraft
    from app.features.project_drafts.routing import DraftConflict

    if draft_maker.kw["bind"].dialect.name != "sqlite":
        pytest.skip("SQLite contention contract; PostgreSQL concurrent CAS covered separately")
    async with draft_maker() as holder, draft_maker() as attempt:
        await holder.execute(
            update(ChatSession).where(ChatSession.id == "draft-chat").values(title="Held lock")
        )
        with pytest.raises(DraftConflict):
            await service(attempt).bootstrap(
                "draft-chat", client_message_id="busy", input_digest=DIGEST
            )
        await holder.rollback()
    async with draft_maker() as db:
        row = await db.get(ChatSession, "draft-chat")
        assert row.title == "New" and row.uc5_binding is None
        assert await db.scalar(select(func.count()).select_from(ProjectDraft)) == 0


async def test_missing_client_id_does_not_deduplicate_different_turns(draft_maker):
    from app.features.project_drafts.schemas import FactCandidate

    await initial(draft_maker)
    async with draft_maker() as db:
        svc = service(db)
        data = [FactCandidate(field_id="title", value="Salon", raw_text="Salon")]
        first = await svc.apply("draft-chat", 1, data, client_message_id=None, input_digest=DIGEST)
        second = await svc.apply("draft-chat", 2, data, client_message_id=None, input_digest=DIGEST)
        assert first.receipt_id != second.receipt_id
        assert not second.replayed
        assert first.state.revision == second.state.revision == 2
        assert len(await svc.history("draft-chat")) == 2


async def test_postgres_migration_is_additive_on_populated_old_schema():
    from app.db.migrations.uc5_v2_m2 import upgrade

    url = os.environ.get("TEST_PG_URL")
    if not url:
        pytest.skip("TEST_PG_URL not set; PostgreSQL migration not executed")
    schema = "draft_migration_" + uuid.uuid4().hex
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(
                text(
                    "CREATE TABLE chat_sessions(id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(100), title VARCHAR(255))"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE chat_messages(id VARCHAR(36) PRIMARY KEY, session_id VARCHAR(36) REFERENCES chat_sessions(id))"
                )
            )
            await conn.execute(
                text(
                    "CREATE TABLE uc5_requirement_sessions(session_id VARCHAR(36) REFERENCES chat_sessions(id), state JSON)"
                )
            )
            await conn.execute(text("INSERT INTO chat_sessions VALUES ('legacy','owner','Old')"))
            await conn.execute(
                text("INSERT INTO uc5_requirement_sessions VALUES ('legacy','{\"raw\":\"old\"}')")
            )
            await upgrade(conn)
            await upgrade(conn)
            assert (
                await conn.execute(text("SELECT id,uc5_generation,uc5_binding FROM chat_sessions"))
            ).all() == [("legacy", None, None)]
            assert (
                await conn.execute(text("SELECT state->>'raw' FROM uc5_requirement_sessions"))
            ).scalar_one() == "old"
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest.mark.parametrize("boundary", ["draft", "history", "receipt", "checkpoint"])
async def test_each_bootstrap_write_boundary_rolls_back_parent_binding(draft_maker, boundary):
    from app.db.models import (
        ChatSession,
        ProjectDraft,
        ProjectDraftChange,
        ProjectDraftTurnReceipt,
        TaskCheckpoint,
    )

    table = {
        "draft": "project_drafts",
        "history": "project_draft_changes",
        "receipt": "project_draft_turn_receipts",
        "checkpoint": "task_checkpoints",
    }[boundary]
    engine = draft_maker.kw["bind"]

    def fail(conn, cursor, statement, parameters, context, many):
        if statement.lower().startswith("insert into " + table + " "):
            raise RuntimeError("synthetic write boundary")

    event.listen(engine.sync_engine, "before_cursor_execute", fail)
    try:
        async with draft_maker() as db:
            with pytest.raises(RuntimeError, match="synthetic write boundary"):
                await service(db).bootstrap(
                    "draft-chat", client_message_id="first", input_digest=DIGEST
                )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", fail)
    async with draft_maker() as db:
        assert (await db.get(ChatSession, "draft-chat")).uc5_binding is None
        for model in (ProjectDraft, ProjectDraftChange, ProjectDraftTurnReceipt, TaskCheckpoint):
            assert await db.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize("bad_field,bad_value", [("owner_id", "foreign"), ("schema_version", 99)])
async def test_persisted_state_identity_or_schema_conflict_is_409(
    draft_maker, bad_field, bad_value
):
    from app.core.errors import AppError
    from app.db.models import ProjectDraft

    first = await initial(draft_maker)
    async with draft_maker() as db:
        bad = first.state.model_dump(mode="json") | {bad_field: bad_value}
        await db.execute(update(ProjectDraft).values(state=bad))
        await db.commit()
        with pytest.raises(AppError) as error:
            await service(db).get_state("draft-chat")
        assert error.value.status_code == 409


async def test_commit_json_trace_inherits_correlation_without_raw_content(draft_maker):
    import io
    import json
    import logging

    from app.core.logging import JSONFormatter, log_context, setup_logging
    from app.features.project_drafts.schemas import FactCandidate

    setup_logging()
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(JSONFormatter())
    logging.getLogger().addHandler(handler)
    try:
        with log_context(run_id="m2-run", case_id="V2-19", case_run_id="V2-19-1", user_id=None):
            await initial(draft_maker)
            async with draft_maker() as db:
                await service(db).apply(
                    "draft-chat",
                    1,
                    [
                        FactCandidate(
                            field_id="title",
                            value="synthetic-private-title",
                            raw_text="synthetic-private-title",
                        )
                    ],
                    client_message_id="edit",
                    input_digest="b" * 64,
                )
    finally:
        logging.getLogger().removeHandler(handler)
    events = [json.loads(line) for line in buffer.getvalue().splitlines()]
    commits = [e for e in events if e["event"] == "uc5_v2.mutation_committed"]
    assert [e["revision_after"] for e in commits] == [1, 2]
    assert all(
        e["run_id"] == "m2-run" and e["case_id"] == "V2-19" and e["case_run_id"] == "V2-19-1"
        for e in commits
    )
    assert "synthetic-private-title" not in buffer.getvalue()
