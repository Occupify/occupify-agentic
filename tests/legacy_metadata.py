"""Synthetic historical table metadata, not the retired runtime/evaluation fixture."""

from sqlalchemy import text


async def seed_legacy_metadata(db, session_id, owner, revision=1):
    await db.execute(
        text(
            "CREATE TABLE IF NOT EXISTS uc5_requirement_sessions "
            "(session_id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(100) NOT NULL, state JSON, revision INTEGER)"
        )
    )
    await db.execute(
        text(
            "INSERT INTO uc5_requirement_sessions(session_id,user_id,state,revision) "
            "VALUES (:session,:owner,:state,:revision)"
        ),
        {
            "session": session_id,
            "owner": owner,
            "state": '{"opaque":"historical"}',
            "revision": revision,
        },
    )
    await db.commit()
