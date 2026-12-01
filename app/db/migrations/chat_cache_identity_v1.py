"""Additive cache binding; explicit caller-owned upgrade, no old-row backfill."""

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection

VERSION = "chat_cache_identity_v1_20261127"


async def upgrade(conn: AsyncConnection) -> None:
    if conn.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError("Unsupported migration backend")
    columns = await conn.run_sync(
        lambda c: {x["name"] for x in inspect(c).get_columns("chat_messages")}
    )
    if "request_identity" not in columns:
        await conn.execute(text("ALTER TABLE chat_messages ADD COLUMN request_identity JSON NULL"))
