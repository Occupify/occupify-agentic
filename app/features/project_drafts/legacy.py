"""Read-only retirement guard, never an ORM workflow or legacy JSON reader.

Historical tables are deliberately absent from Base.metadata. Existing tables
and data remain untouched; fresh installations need not create them.
"""

from sqlalchemy import column, inspect, select, table

from app.core.errors import AppError

_sessions = table("uc5_requirement_sessions", column("session_id"), column("user_id"))


async def legacy_session_owner(db, session_id: str) -> str | None:
    """Caller must first verify the owned ChatSession. No state/history is read."""
    connection = await db.connection()
    exists = await connection.run_sync(
        lambda conn: inspect(conn).has_table("uc5_requirement_sessions")
    )
    if not exists:
        return None
    row = (
        await db.execute(select(_sessions.c.user_id).where(_sessions.c.session_id == session_id))
    ).one_or_none()
    if row is None:
        return None
    if not row.user_id:
        raise AppError(409, "Historical workflow ownership is inconsistent", "UC5_V2_CONFLICT")
    return row.user_id
