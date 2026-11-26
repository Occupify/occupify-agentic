"""Bounded advisory data, separate from server-owned execution/status claims."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.features.project_requirements.schemas import normalize_field_id

# Finite reserved fragments in this identifier grammar, not a language classifier.
# Matching after separator removal also reserves compounds and punctuated spellings.
RESERVED_LABEL_FRAGMENTS = frozenset(
    {
        "save",
        "saving",
        "persist",
        "review",
        "approv",
        "publish",
        "confirm",
        "accept",
        "creat",
        "complet",
        "success",
        "done",
        "submit",
    }
)
_LABEL_SEPARATORS = str.maketrans("", "", ".+#/_-")

# These are presentation templates, not a prose/intent classifier. Arbitrary
# success assertions cannot enter the consideration channel.
Consideration = Literal[
    "quick_setup",
    "broad_ecosystem",
    "more_configuration",
    "lower_initial_cost",
    "higher_maintenance",
    "narrower_scope",
    "scale_later",
    "needs_validation",
    "team_familiarity",
    "compare_requirements",
]
CONSIDERATIONS: dict[str, str] = {
    "quick_setup": "thiết lập nhanh hơn / quicker setup",
    "broad_ecosystem": "hệ sinh thái rộng / broad ecosystem",
    "more_configuration": "cần cấu hình nhiều hơn / more configuration",
    "lower_initial_cost": "chi phí ban đầu thấp hơn / lower initial cost",
    "higher_maintenance": "cần bảo trì nhiều hơn / higher maintenance",
    "narrower_scope": "phạm vi nhỏ hơn / narrower scope",
    "scale_later": "mở rộng sau / scale later",
    "needs_validation": "cần kiểm chứng thêm / needs validation",
    "team_familiarity": "cân nhắc kinh nghiệm của nhóm / consider team familiarity",
    "compare_requirements": "đối chiếu nhu cầu dự án / compare project requirements",
}


class AdvisoryOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(
        max_length=32,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9.+#/_-]{0,31}$",
        description="Short option identifier such as Vue or React; not a sentence or status assertion.",
    )
    considerations: list[Consideration] = Field(min_length=1, max_length=4)

    @field_validator("label")
    @classmethod
    def reject_reserved_label(cls, label: str) -> str:
        identifier = label.casefold().translate(_LABEL_SEPARATORS)
        if any(fragment in identifier for fragment in RESERVED_LABEL_FRAGMENTS):
            raise ValueError("Advisory label contains a reserved status/action identifier")
        return label


class Advisory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    topic: Literal["tech_stack", "platform", "hosting", "scope", "budget", "timeline"]
    options: list[AdvisoryOption] = Field(default_factory=list, max_length=3)
    recommended_option: int | None = Field(default=None, ge=0, le=2)
    proposal_fields: list[str] = Field(default_factory=list, max_length=3)

    @field_validator("proposal_fields")
    @classmethod
    def canonical_fields(cls, fields: list[str]) -> list[str]:
        return [normalize_field_id(value) for value in fields]

    @model_validator(mode="after")
    def bounded_references(self):
        if not self.options and not self.proposal_fields:
            raise ValueError("Advisory requires options or persisted proposal references")
        if self.recommended_option is not None and self.recommended_option >= len(self.options):
            raise ValueError("Recommendation must reference an advisory option")
        return self


def render_advisory(advisory: Advisory) -> str:
    # Pydantic instances are mutable and model_construct bypasses validation.
    # Validate a dict, not the instance, before any label reaches display text.
    advisory = Advisory.model_validate(advisory.model_dump(mode="json"))
    lines = ["Tư vấn chưa xác nhận / Unconfirmed advice (" + advisory.topic + "):"]
    for index, option in enumerate(advisory.options):
        recommendation = (
            " — phương án gợi ý / suggested option" if advisory.recommended_option == index else ""
        )
        lines.append(
            f"- `{option.label}`{recommendation}: "
            + "; ".join(CONSIDERATIONS[code] for code in option.considerations)
        )
    lines.append(
        "Đây là phương án để cân nhắc, chưa phải quyết định đã xác nhận. / These options are not confirmed requirements."
    )
    return "\n".join(lines)
