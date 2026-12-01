"""UC5 V2 M2 additive upgrade; caller owns transaction/connection and target DB.

SQLite can add a column-level CHECK referencing both columns, avoiding a rebuild
of populated chat_sessions and preserving child FKs/indexes. Existing columns
without the constraint are rejected, not silently trusted or destructively rebuilt.
"""

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.models import Base, ChatSession

VERSION = "uc5_v2_m2_20261127"
TABLES = (
    "project_drafts",
    "project_draft_changes",
    "project_draft_previews",
    "project_draft_turn_receipts",
)


async def upgrade(conn: AsyncConnection) -> None:
    if conn.dialect.name not in {"sqlite", "postgresql"}:
        raise RuntimeError("Unsupported migration backend")
    columns = await conn.run_sync(
        lambda c: {x["name"] for x in inspect(c).get_columns("chat_sessions")}
    )
    check = str(
        next(c for c in ChatSession.__table__.constraints if c.name == "ck_chat_uc5_marker").sqltext
    )
    if "uc5_generation" not in columns:
        await conn.execute(
            text("ALTER TABLE chat_sessions ADD COLUMN uc5_generation SMALLINT NULL")
        )
    if "uc5_binding" not in columns:
        suffix = (
            f" CONSTRAINT ck_chat_uc5_marker CHECK ({check})"
            if conn.dialect.name == "sqlite"
            else ""
        )
        await conn.execute(
            text("ALTER TABLE chat_sessions ADD COLUMN uc5_binding VARCHAR(32) NULL" + suffix)
        )
    checks = await conn.run_sync(lambda c: inspect(c).get_check_constraints("chat_sessions"))
    if not any(c["name"] == "ck_chat_uc5_marker" for c in checks):
        if conn.dialect.name == "sqlite":
            raise RuntimeError("Existing SQLite marker columns lack CHECK; review before rollout")
        await conn.execute(
            text(f"ALTER TABLE chat_sessions ADD CONSTRAINT ck_chat_uc5_marker CHECK ({check})")
        )
    await conn.run_sync(
        lambda c: Base.metadata.create_all(c, tables=[Base.metadata.tables[n] for n in TABLES])
    )
