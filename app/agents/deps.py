import asyncio
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import CurrentUser


@dataclass
class AgentDeps:
    user: CurrentUser
    session_id: str | None = None
    db: AsyncSession | None = None
    db_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    rpc: Any = None
    run_id: str | None = None
    case_id: str | None = None
    case_run_id: str | None = None
    parent_run_id: str | None = None
    trace_id: str | None = None
    agent_role: str = "primary"
    allowed_tools: frozenset[str] | None = None
    turn_documents: list[str] = field(default_factory=list)
    on_progress: Any = None
    job_match_memo: Any = None
    job_match_block: str | None = None
    pipeline_tokens_in: int = 0
    pipeline_tokens_out: int = 0
    cv_generator_service: Any = None
    cv_generator_memo: dict[str, Any] = field(default_factory=dict)
