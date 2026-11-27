"""Small understanding contract. No action language or model-owned decisions."""

import re
import unicodedata
from typing import Literal

from pydantic import Field, field_validator

from app.features.project_drafts.schemas import Contract, FieldId


def folded(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower().replace("đ", "d"))
    return " ".join(
        re.sub(r"[^a-z0-9]+", " ", "".join(c for c in text if not unicodedata.combining(c))).split()
    )


def advisory_text(text: str) -> str:
    # Bounded reserved status vocabulary, not a semantic verifier. Novel false
    # prose remains a manual/audit risk; original attempts stay in synthetic evidence.
    normal = folded(text)
    if re.search(
        r"\b(?:saved|confirmed|approved|published)\b|\b(?:da|vua) (?:duoc )?(?:luu|ghi nhan|xac nhan|phe duyet|tao|dang)\b|\b(?:created|published) (?:project|job)\b",
        normal,
    ):
        raise ValueError("Advice/options cannot assert persisted or authorized system outcomes")
    return text


class ExtractedFact(Contract):
    field_id: FieldId
    quote: str = Field(min_length=1, max_length=5000)
    status: Literal["SET", "UNKNOWN"] = "SET"
    normalized_value: str | None = None


class Option(Contract):
    value: str = Field(min_length=1, max_length=2000)
    rationale: str = Field(default="", max_length=500)

    _advice = field_validator("value", "rationale")(advisory_text)


class Proposal(Contract):
    field_id: FieldId
    options: list[Option] = Field(min_length=1, max_length=3)


class Understanding(Contract):
    mode: Literal["collect", "advice", "explain", "progress", "preview"] = "collect"
    facts: list[ExtractedFact] = Field(default_factory=list, max_length=12)
    proposal: Proposal | None = None
    advice: str = Field(default="", max_length=2000)
    question_focus: list[FieldId] = Field(default_factory=list, max_length=2)

    _advice = field_validator("advice")(advisory_text)
