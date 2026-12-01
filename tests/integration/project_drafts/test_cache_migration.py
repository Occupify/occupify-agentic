import os
import uuid

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_additive_cache_migration_preserves_old_records_and_is_idempotent(tmp_path, backend):
    from app.db.migrations.chat_cache_identity_v1 import upgrade

    schema = "cache_migration_" + uuid.uuid4().hex
    if backend == "postgresql":
        url = os.environ.get("TEST_PG_URL")
        if not url:
            pytest.skip("TEST_PG_URL not set; PostgreSQL cache migration unverified")
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old-cache.db'}")
    try:
        async with engine.begin() as conn:
            if backend == "postgresql":
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            else:
                await conn.execute(text("PRAGMA foreign_keys=ON"))
            await conn.execute(text("CREATE TABLE chat_sessions(id VARCHAR(36) PRIMARY KEY)"))
            await conn.execute(
                text(
                    "CREATE TABLE chat_messages(id VARCHAR(36) PRIMARY KEY, session_id VARCHAR(36) REFERENCES chat_sessions(id), seq INTEGER, role TEXT, display_text TEXT, model_messages JSON, client_message_id VARCHAR(64))"
                )
            )
            await conn.execute(
                text(
                    "CREATE INDEX ix_chat_messages_session_client_id ON chat_messages(session_id,client_message_id)"
                )
            )
            await conn.execute(text("INSERT INTO chat_sessions VALUES ('old')"))
            await conn.execute(
                text(
                    "INSERT INTO chat_messages VALUES ('u','old',1,'user','Old text','[]','old-id')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO chat_messages VALUES ('a','old',2,'assistant','Old response','[]',NULL)"
                )
            )
            query = "SELECT id,session_id,seq,role,display_text,model_messages,client_message_id FROM chat_messages ORDER BY seq"
            before = (await conn.execute(text(query))).all()
            await upgrade(conn)
            await upgrade(conn)
            assert (await conn.execute(text(query))).all() == before
            assert (
                await conn.execute(text("SELECT request_identity FROM chat_messages"))
            ).all() == [(None,), (None,)]
            indexes = await conn.run_sync(lambda c: inspect(c).get_indexes("chat_messages"))
            assert any(i["name"] == "ix_chat_messages_session_client_id" for i in indexes)
            columns = await conn.run_sync(lambda c: inspect(c).get_columns("chat_messages"))
            added = next(c for c in columns if c["name"] == "request_identity")
            assert added["nullable"] and added["default"] is None
            if backend == "sqlite":
                assert not (await conn.execute(text("PRAGMA foreign_key_check"))).all()
    finally:
        if backend == "postgresql":
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
