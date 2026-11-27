"""Historical V1 fixture writer for isolated eval/test databases ONLY.

Not imported by app code and not a request/bootstrap bypass. Frozen #72 cases,
artifacts and scores remain unchanged; this recreates the old initial fixture
after production intentionally stopped creating new V1 workflows.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import CurrentUser
from app.db.models import ChatSession, UC5RequirementChange, UC5RequirementSession
from app.db.repositories.project_requirements import UC5Repository
from app.features.project_requirements.schemas import UC5State


async def seed_historical_v1(db: AsyncSession, user: CurrentUser, session_id: str) -> None:
    chat = await db.get(ChatSession, session_id)
    if (
        chat is None
        or chat.user_id != user.user_id
        or chat.uc5_generation is not None
        or chat.uc5_binding is not None
    ):
        raise ValueError("Historical fixture requires an owned, unmarked synthetic ChatSession")
    if await db.get(UC5RequirementSession, session_id):
        raise ValueError("Historical fixture already exists")
    state = UC5State(session_id=session_id, user_id=user.user_id)
    db.add(
        UC5RequirementSession(
            session_id=session_id,
            user_id=user.user_id,
            state=state.model_dump(mode="json"),
            revision=1,
        )
    )
    await db.flush()
    db.add(
        UC5RequirementChange(
            session_id=session_id,
            revision=1,
            operation="initialize",
            actor_type="EMPLOYER",
            actor_id=user.user_id,
            old_value=None,
            new_value={"stage": state.stage.value},
        )
    )
    await UC5Repository(db, user)._checkpoint(state)
    await db.commit()
