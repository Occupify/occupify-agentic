"""Small understanding contract. No action language or model-owned decisions."""

import re
import unicodedata
from typing import Literal

from pydantic import Field, field_validator, model_validator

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
        raise ValueError(
            "Set advice='' when returning facts; advice/options cannot assert persisted or authorized outcomes like 'Đã ghi nhận' or 'Đã lưu'"
        )
    return text


class ExtractedFact(Contract):
    field_id: FieldId
    value: str | None = Field(default=None, max_length=5000)
    quote: str | None = Field(default=None, max_length=5000)
    status: Literal["SET", "UNKNOWN", "SKIPPED"] = "SET"
    normalized_value: str | None = None
    kind: Literal["update", "reference", "inferred", "suggestion"] = "update"


class Selection(Contract):
    action: Literal["choose", "reject", "clarify"]
    field_id: FieldId | None = None
    batch_id: str | None = None
    labels: tuple[Literal["A", "B", "C"], ...] = Field(default=(), max_length=3)
    all: bool = False
    expected_count: int | None = Field(default=None, ge=1, le=3)

    @model_validator(mode="before")
    @classmethod
    def normalize_choose_all_with_labels(cls, data):
        if isinstance(data, dict) and data.get("action") == "choose":
            labels = data.get("labels") or ()
            if labels and data.get("all"):
                data = {**data, "all": False, "expected_count": None}
        return data

    @model_validator(mode="after")
    def coherent(self):
        if len(set(self.labels)) != len(self.labels):
            raise ValueError("Selection labels must be unique")
        if self.action == "choose":
            if not self.field_id or not self.batch_id or (not self.labels and not self.all):
                raise ValueError("Choose requires one current target and labels or all")
        elif self.labels or self.all or self.expected_count is not None:
            raise ValueError("Only choose carries selected members")
        return self


class Option(Contract):
    value: str = Field(min_length=1, max_length=2000)
    rationale: str = Field(default="", max_length=500)

    _advice = field_validator("value", "rationale")(advisory_text)


class Proposal(Contract):
    field_id: FieldId
    options: list[Option] = Field(min_length=1, max_length=3)


class Understanding(Contract):
    mode: Literal[
        "collect",
        "select",
        "clarify",
        "advice",
        "explain",
        "progress",
        "preview",
        "rewrite",
        "reject_preview",
        "export",
        "create_project",
    ] = "collect"
    facts: list[ExtractedFact] = Field(default_factory=list, max_length=12)
    proposal: Proposal | None = None
    advice: str = Field(default="", max_length=2000)
    question_focus: list[FieldId] = Field(default_factory=list, max_length=2)
    selection: Selection | None = None
    optional_requested: bool = False
    optional_deferred: bool = False
    view_action: Literal["none", "request_now", "accept_offer", "defer"] = "none"
    view_offer_receipt_id: str | None = Field(default=None, max_length=100)
    view_requested: bool = False
    view_deferred: bool = False

    _advice = field_validator("advice")(advisory_text)

    @model_validator(mode="after")
    def view_intent(self):
        if self.view_deferred and (self.view_requested or self.mode in {"preview", "rewrite"}):
            raise ValueError("View request and deferral are mutually exclusive")
        return self
