"""Server-only request identity; no content/model inference and no raw input stored."""

import hashlib
import json
from collections.abc import Sequence
from typing import Literal

from fastapi import UploadFile
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.core.errors import FileInvalidError
from app.features.chat.intent_router import ChatIntent


class CacheIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    intent: ChatIntent
    model: str = Field(min_length=1)


async def canonical_request_digest(
    message: str,
    context: str | None,
    files: Sequence[UploadFile] | None,
    role: str,
    settings: Settings,
) -> str:
    """Bind actual payload and role, before replay/cleaning/model/extraction.

    Stream is transport only; retries may switch transport. Session/owner/client
    identity is bound by the owned lookup. File order/name/MIME/bytes are inputs;
    preserve cursors so preparation sees exactly the same bytes. None/empty context
    and files are equivalent; otherwise do not normalize or strip user content.
    """
    if len(files or []) > settings.CHAT_MAX_FILES:
        raise FileInvalidError("files", "too many attachments")
    attachments = []
    for index, file in enumerate(files or [], 1):
        position = file.file.tell()
        try:
            content = await file.read(settings.PDF_MAX_BYTES + 1)
        finally:
            await file.seek(position)
        filename = file.filename or f"attachment_{index}.pdf"
        if len(content) > settings.PDF_MAX_BYTES:
            raise FileInvalidError(filename, "attachment exceeds the size limit")
        attachments.append(
            {
                "name": filename,
                "mime": file.content_type,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    canonical = {
        "version": 1,
        "message": message,
        "context": context or "",
        "files": attachments,
        "role": "USER" if role in {"USER", "ROLE_USER"} else role,
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
    ).hexdigest()


def cache_metadata(digest: str | None, intent: ChatIntent, model: str) -> dict | None:
    return (
        CacheIdentity(version=1, digest=digest, intent=intent, model=model).model_dump(mode="json")
        if digest
        else None
    )
