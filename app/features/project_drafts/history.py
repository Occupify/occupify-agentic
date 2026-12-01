"""Read-only role-preserving SDK history; display data is never authority."""

import unicodedata
from dataclasses import dataclass

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, UserPromptPart

from app.privacy.gate import clean


@dataclass(frozen=True)
class PreparedHistory:
    messages: list[ModelMessage]
    status: list[dict]


def prepare_history(entries: list[dict], known_email: str) -> PreparedHistory:
    messages, statuses = [], []
    for entry in entries:
        role, status = entry["role"], entry["status"]
        # interrupted is the persisted partial text actually emitted by legacy
        # streaming. Failed/pending/unreleased assistant records aren't utterances;
        # their text may contain technical errors and must not reach the model.
        included = role == "user" or (role == "assistant" and status in {"complete", "interrupted"})
        if not entry["text"].strip():
            included = False
        if status != "complete" or not included:
            statuses.append(
                {"seq": entry["seq"], "role": role, "status": status, "included": included}
            )
        if not included:
            continue
        text, _ = clean(entry["text"], source="project draft history", known_email=known_email)
        text = unicodedata.normalize("NFC", text)
        if role == "user":
            messages.append(
                ModelRequest(parts=[UserPromptPart(text, timestamp=entry["created_at"])])
            )
        else:
            messages.append(ModelResponse(parts=[TextPart(text)], timestamp=entry["created_at"]))
    return PreparedHistory(messages, statuses)
