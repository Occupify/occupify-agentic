"""Read-only turn invariants and evidence-based presentation; no prose classifier."""

import json
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from app.features.project_requirements.domain import UC5Workflow, content_hash
from app.features.project_requirements.presentation import Advisory, render_advisory
from app.features.project_requirements.schemas import (
    UC5ChangeRead,
    UC5SessionRead,
    UC5Stage,
    UC5State,
    UC5VersionRead,
)


@dataclass
class MutationEvidence:
    revision: int
    state: UC5State
    changes: list[dict[str, Any]]


@dataclass
class TurnClaims:
    completed: bool
    saved_revisions: list[int] = field(default_factory=list)
    show_specification: bool = False
    approved: bool = False
    published: bool = False


class InvariantFailure(BaseModel):
    code: str
    evidence: dict[str, int | bool]


class TurnVerdict(BaseModel):
    passed: bool
    failures: list[InvariantFailure]
    evidence: dict[str, int | bool]


def _state_data(state: UC5State) -> dict[str, Any]:
    return state.model_dump(mode="json", exclude={"updated_at"})


def verify_turn(
    *,
    before: UC5SessionRead,
    after: UC5SessionRead,
    snapshot: UC5VersionRead | None,
    history: list[UC5ChangeRead],
    mutations: list[MutationEvidence],
    acknowledged: list[int],
    output_completed: bool,
    claims: TurnClaims,
    recovery_valid: bool = True,
    stale: bool = False,
    tool_state_consistent: bool = True,
    advisory: Advisory | None = None,
) -> TurnVerdict:
    """Compare domain-produced expectations with fresh owner-bound persisted reads.

    Tool acknowledgments and model prose never establish persistence. No writes,
    repair, retry or transaction management occur here.
    """
    failures: list[InvariantFailure] = []

    def fail(code: str, **evidence: int | bool) -> None:
        failures.append(InvariantFailure(code=code, evidence=evidence))

    if not output_completed or not claims.completed:
        fail("OUTPUT_INCOMPLETE", output_completed=output_completed)
    if stale:
        fail("STALE_TURN", revision=after.revision)
    if not tool_state_consistent:
        fail("TOOL_STATE_MISMATCH", acknowledged=len(acknowledged))
    revisions = [mutation.revision for mutation in mutations]
    if acknowledged != revisions or claims.saved_revisions != revisions:
        fail(
            "MUTATION_UNVERIFIED", acknowledged=len(acknowledged), domain_operations=len(revisions)
        )
    if revisions != list(range(before.revision + 1, before.revision + 1 + len(revisions))):
        fail("REVISION_SEQUENCE", mutations=len(revisions))
    new_history = [
        change for change in history if before.revision < change.revision <= after.revision
    ]
    for mutation in mutations:
        persisted = [
            {
                key: getattr(change, key)
                for key in ("operation", "field_id", "actor_type", "old_value", "new_value")
            }
            for change in new_history
            if change.revision == mutation.revision
        ]

        # Repository ordering within one revision is not an operation-order contract.
        def canonical(change: dict[str, Any]) -> str:
            return json.dumps(change, sort_keys=True, ensure_ascii=False)

        if sorted(persisted, key=canonical) != sorted(mutation.changes, key=canonical):
            fail("MUTATION_HISTORY_MISMATCH", revision=mutation.revision)
    expected = mutations[-1].state if mutations else before.state
    if after.revision != (revisions[-1] if revisions else before.revision) or _state_data(
        after.state
    ) != _state_data(expected):
        fail(
            "PERSISTED_STATE_MISMATCH",
            revision_before=before.revision,
            revision_after=after.revision,
        )
    reference = after.state.current_specification
    if not recovery_valid:
        fail("SNAPSHOT_RECOVERY_INVALID", revision=after.revision)
    if claims.show_specification and snapshot is None:
        fail("SPECIFICATION_MISSING", revision=after.revision)
    if reference is not None or snapshot is not None:
        try:
            if (
                not reference
                or not snapshot
                or reference.version != snapshot.version
                or reference.content_hash != snapshot.content_hash
                or content_hash(snapshot.specification) != reference.content_hash
            ):
                raise ValueError("Snapshot reference mismatch")
            # Reuse all existing #68/#69 specification validation without saving.
            collecting = after.state.model_copy(
                deep=True,
                update={
                    "stage": UC5Stage.COLLECTING,
                    "current_specification": None,
                    "approved_by": None,
                    "approved_at": None,
                },
            )
            UC5Workflow(collecting).prepare_review(snapshot.specification, snapshot.version)
        except (ValueError, TypeError, AttributeError):
            fail("SPECIFICATION_INVALID", revision=after.revision)
    if claims.approved and not (
        after.state.stage == UC5Stage.APPROVED
        and after.state.approved_by == after.state.user_id
        and after.state.approved_at is not None
        and snapshot is not None
    ):
        fail("APPROVAL_UNSUPPORTED", revision=after.revision)
    if claims.published:
        fail("PUBLISH_UNSUPPORTED", publishing_available=False)
    if advisory:
        for field_id in advisory.proposal_fields:
            fact = after.state.requirements.get(field_id)
            if not fact or fact.status != "PROPOSED" or fact.provenance != "AI_SUGGESTED":
                fail("ADVISORY_PROPOSAL_UNAVAILABLE", revision=after.revision)
    return TurnVerdict(
        passed=not failures,
        failures=failures,
        evidence={
            "revision_before": before.revision,
            "revision_after": after.revision,
            "domain_operations": len(mutations),
            "persisted_changes": len(new_history),
            "output_completed": output_completed,
            "snapshot_present": snapshot is not None,
        },
    )


def render_turn(
    verdict: TurnVerdict,
    after: UC5SessionRead,
    snapshot: UC5VersionRead | None,
    claims: TurnClaims,
    questions: list[str],
    advisory: Advisory | None = None,
    proposal_fields: list[str] | None = None,
    *,
    budget_limited: bool = False,
) -> str:
    """Only server-owned claims are rendered. Free model prose is never forwarded."""
    parts: list[str] = []
    if not verdict.passed:
        parts.append(
            "Chưa xác minh được kết quả lượt này. / This turn could not finish; could not verify its outcome."
        )
        if verdict.evidence["persisted_changes"]:
            parts.append(
                "Có thay đổi đã lưu. / Saved changes remain. Reload and review saved changes before continuing."
            )
        else:
            parts.append(
                "Hãy tải lại và kiểm tra trạng thái hiện tại. / Reload and review current state before continuing."
            )
        if budget_limited:
            parts.append("Đã đạt giới hạn xử lý. / Turn limit reached.")
        parts.append(f"Revision hiện tại / Current persisted revision: {after.revision}.")
        return "\n\n".join(parts)
    if claims.saved_revisions:
        parts.append(
            f"Đã lưu thay đổi yêu cầu ở revision {after.revision}. / Requirement changes saved at revision {after.revision}."
        )
    else:
        parts.append(
            "Không có thay đổi yêu cầu mới được lưu. / No new requirement changes were saved this turn."
        )
    if after.state.stage == UC5Stage.COLLECTING:
        parts.append(
            "Đang làm rõ yêu cầu; chưa hoàn tất workflow. / Requirements are still being collected."
        )
        missing_essentials = [
            key
            for key in ("title", "description")
            if key not in after.state.requirements
            or after.state.requirements[key].status == "SKIPPED"
        ]
        if missing_essentials:
            parts.append(
                "Cần bổ sung để tạo review / Required for review: "
                + ", ".join(missing_essentials)
                + "."
            )
    if advisory:
        parts.append(render_advisory(advisory))
    fields = list(
        dict.fromkeys([*(proposal_fields or []), *(advisory.proposal_fields if advisory else [])])
    )[:3]
    proposals = [
        after.state.requirements[field_id]
        for field_id in fields
        if field_id in after.state.requirements
        and after.state.requirements[field_id].status == "PROPOSED"
        and after.state.requirements[field_id].provenance == "AI_SUGGESTED"
    ]
    if proposals:
        parts.append(
            "Đề xuất AI chưa xác nhận / Unconfirmed AI suggestions (data):\n"
            + json.dumps(
                [
                    {
                        "field_id": fact.field_id,
                        "value": fact.value,
                        "status": fact.status.value,
                        "provenance": fact.provenance.value,
                    }
                    for fact in proposals
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
    if questions:
        parts.append(
            "\n".join(f"{number}. {question}" for number, question in enumerate(questions[:3], 1))
        )
    if claims.show_specification and snapshot:
        parts.append(
            f"Specification v{snapshot.version} · revision {after.revision}\nContent hash: {snapshot.content_hash}\n"
            + snapshot.specification.model_dump_json(indent=2)
        )
    if after.state.stage == UC5Stage.REVIEW:
        parts.append(
            "Approval requires the authenticated POST /ai/chat/specifications/approve action for the exact revision, version and hash."
        )
    elif claims.approved:
        parts.append("Specification approved. No Core Project/Job has been created or published.")
    return "\n\n".join(parts)
