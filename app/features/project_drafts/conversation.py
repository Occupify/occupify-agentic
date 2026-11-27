"""Fixed catalogue operations and a small affirmative choice-clause grammar."""

import re
import uuid
from dataclasses import dataclass

from app.features.project_drafts.domain import DraftWorkflow
from app.features.project_drafts.schemas import (
    AcceptanceReceipt,
    CandidateIssue,
    DraftState,
    FactCandidate,
    FieldId,
    Slot,
    SourceRef,
    Suggestion,
    typed_value,
)
from app.features.project_drafts.understanding import Understanding, folded

LABELS = {
    "title": "Tên dự án",
    "period": "Cách tính giá",
    "start_price": "Giá khởi điểm",
    "experience_level": "Mức kinh nghiệm",
    "due_date": "Hạn dự kiến",
    "start_date": "Ngày bắt đầu",
    "end_date": "Ngày kết thúc",
    "overview": "Tổng quan",
    "goal": "Mục tiêu",
    "deliverables": "Sản phẩm bàn giao",
    "audience": "Đối tượng",
    "exclusions": "Loại trừ",
}
ENUM_ALIASES = {
    "tron goi": "FIXED",
    "fixed": "FIXED",
    "theo gio": "HOURLY",
    "hourly": "HOURLY",
    "theo ngay": "DAY",
    "day": "DAY",
    "theo tuan": "WEEKLY",
    "weekly": "WEEKLY",
    "theo thang": "MONTHLY",
    "monthly": "MONTHLY",
    "entry": "ENTRY",
    "intermediate": "INTERMEDIATE",
    "expert": "EXPERT",
}


@dataclass(frozen=True)
class Decision:
    kind: str = "none"
    label: str | None = None
    field: FieldId | None = None
    tail_start: int = 0
    warning: str = ""


def employer_decision(message: str) -> Decision:
    # Explicit first clause, anchored; quotes/conditionals never authorize by substring.
    match = re.match(r"(?i)^(?:(?:tôi chọn|chọn|i choose)\s+)?([ABC])(?=$|[,;.])[,;.]?\s*", message)
    if match:
        if re.match(r"(?i)^(nếu|if|giả sử)\b", message[match.end() :]):
            return Decision(warning="Lựa chọn có điều kiện; vui lòng nói rõ phương án muốn chọn.")
        return Decision("accept", match[1].upper(), tail_start=match.end())
    match = re.match(
        r"(?i)^(?:không chọn phương án nào|không chọn cái nào|none of these)(?=$|[,;.])[,;.]?\s*",
        message,
    )
    if match:
        return Decision("reject", tail_start=match.end())
    # Optional explicit skip is backend grammar, never a model status/boolean.
    parts = re.split(r"[,;]", message, maxsplit=1)
    head = folded(parts[0])
    if head.startswith("bo qua ") or head.startswith("skip "):
        target = head.removeprefix("bo qua ").removeprefix("skip ")
        aliases = {folded(name): FieldId(key) for key, name in LABELS.items()}
        aliases.update({key: FieldId(key) for key in LABELS})
        aliases.update(
            {
                "doi tuong": FieldId.AUDIENCE,
                "ngan sach": FieldId.START_PRICE,
                "muc tieu": FieldId.GOAL,
            }
        )
        if target in aliases:
            return Decision(
                "skip",
                field=aliases[target],
                tail_start=len(parts[0]) + 1 if len(parts) > 1 else len(message),
            )
    return Decision()


def active_choices(state: DraftState) -> list[Suggestion]:
    choices = [
        s
        for s in state.suggestions
        if s.status == "PROPOSED"
        and s.choice_batch_id
        and s.input_revision == state.revision
        and s.display_message_id
        and s.label
    ]
    batches = {s.choice_batch_id for s in choices}
    return choices if len(batches) == 1 else []


def plan_turn(
    state: DraftState,
    message: str,
    output: Understanding,
    decision: Decision,
    receipt_id: str,
    display_verified: bool,
) -> tuple[DraftState, list[dict], dict]:
    candidates = []
    evidence = []
    binding_issues = []
    text = message[decision.tail_start :] if decision.kind != "none" else message
    unsafe = message.startswith(('"', "'", "“", "`")) or folded(message).startswith(
        ("neu ", "if ", "gia su ")
    )
    for fact in output.facts:
        quote = fact.quote
        if len({f.field_id for f in output.facts if f.quote == quote}) > 1:
            binding_issues.append((fact.field_id, "SOURCE_REUSED_ACROSS_FIELDS", quote))
            continue
        if active_choices(state) and quote.upper() in {"A", "B", "C"}:
            binding_issues.append((fact.field_id, "CHOICE_NEEDS_EXPLICIT_SELECTION", quote))
            continue
        if unsafe or text.count(quote) != 1:
            binding_issues.append((fact.field_id, "SOURCE_NOT_UNAMBIGUOUS", quote))
            continue
        start = text.index(quote)
        # Keep source context, including qualifiers outside a model-selected span.
        left = max(text.rfind(s, 0, start) for s in (";", ",", "\n")) + 1
        ends = [text.find(s, start + len(quote)) for s in (";", ",", "\n")]
        right = min((e for e in ends if e >= 0), default=len(text))
        raw = text[left:right].strip()
        normal, literal = folded(raw), folded(quote)
        if any(
            cue in normal and cue not in literal
            for cue in ("khong", "not ", "khoang", "chu yeu", "about")
        ):
            binding_issues.append((fact.field_id, "SOURCE_QUALIFIER_MISSING", raw))
            continue
        value = quote
        if fact.status == "UNKNOWN":
            if not any(
                cue in folded(quote)
                for cue in ("chua biet", "chua quyet dinh", "unknown", "not decided")
            ):
                binding_issues.append((fact.field_id, "UNKNOWN_NEEDS_USER_EVIDENCE", raw))
                continue
            if state.slots[fact.field_id].status == "UNKNOWN":
                continue
            value = None
        elif fact.field_id in {FieldId.PERIOD, FieldId.EXPERIENCE}:
            mapped = ENUM_ALIASES.get(folded(quote), quote)
            if fact.normalized_value is not None and mapped != fact.normalized_value:
                binding_issues.append((fact.field_id, "ENUM_SOURCE_MISMATCH", raw))
                continue
            value = mapped
        elif fact.normalized_value is not None and fact.normalized_value != quote:
            binding_issues.append((fact.field_id, "NORMALIZATION_NOT_AUTHORIZED", raw))
            continue
        candidates.append(
            FactCandidate(field_id=fact.field_id, status=fact.status, value=value, raw_text=raw)
        )
        evidence.append(
            {
                "field_id": fact.field_id,
                "quote": quote,
                "start": start + decision.tail_start,
                "end": start + decision.tail_start + len(quote),
            }
        )
    if decision.kind == "skip":
        candidates.append(
            FactCandidate(
                field_id=decision.field, status="SKIPPED", raw_text=message[: decision.tail_start]
            )
        )
    choices = active_choices(state)
    selected = next((s for s in choices if s.label == decision.label), None)
    warning = decision.warning
    if decision.kind in {"accept", "reject"} and (not choices or not display_verified):
        warning = "Không có bộ lựa chọn đang hiển thị còn hiệu lực; vui lòng yêu cầu gợi ý mới."
    elif decision.kind == "accept" and selected is None:
        warning = "Nhãn lựa chọn không có trong bộ hiện tại; vui lòng chọn nhãn đang hiển thị."
    if selected and any(c.field_id == selected.field_id for c in candidates):
        warning = "Lựa chọn và dữ kiện cùng field chưa rõ; vui lòng nói lại giá trị muốn giữ."
        selected = None
    workflow = DraftWorkflow(state)
    workflow.apply(candidates, receipt_id=receipt_id, actor_id=state.owner_id)
    data = workflow.state.model_dump(mode="json")
    changes = list(workflow.changes)
    for field, code, raw in binding_issues:
        issue = CandidateIssue(field_id=field, code=code, raw_text=raw, receipt_id=receipt_id)
        data["issues"].append(issue.model_dump(mode="json"))
        changes.append({"field_id": field, "issue": issue.model_dump(mode="json")})
    if display_verified and choices and (decision.kind == "reject" or selected is not None):
        for i, suggestion in enumerate(data["suggestions"]):
            if suggestion["choice_batch_id"] == choices[0].choice_batch_id:
                suggestion["status"] = (
                    "ACCEPTED"
                    if selected and suggestion["suggestion_id"] == selected.suggestion_id
                    else "REJECTED"
                )
        changes.append(
            {
                "operation": "accept_choice" if selected else "reject_choices",
                "batch_id": choices[0].choice_batch_id,
            }
        )
        if selected:
            slot = Slot(
                status="SET",
                value=selected.value,
                raw_text=message,
                provenance="AI_SUGGESTED",
                source=SourceRef(
                    receipt_id=receipt_id,
                    actor_id=state.owner_id,
                    recorded_revision=state.revision + 1,
                ),
                acceptance=AcceptanceReceipt(
                    suggestion_id=selected.suggestion_id,
                    display_message_id=selected.display_message_id,
                    input_receipt_id=receipt_id,
                    owner_id=state.owner_id,
                    session_id=state.session_id,
                    input_revision=state.revision,
                ),
            )
            data["slots"][selected.field_id] = slot.model_dump(mode="json")
            changes.append(
                {
                    "field_id": selected.field_id,
                    "before": state.slots[selected.field_id].model_dump(mode="json"),
                    "after": slot.model_dump(mode="json"),
                }
            )
    batch_id = None
    if output.proposal:
        proposal = output.proposal
        try:
            options = [typed_value(proposal.field_id, option.value) for option in proposal.options]
        except ValueError:
            warning = "Các phương án chưa hợp lệ cho field này; chưa ghi nhận lựa chọn."
        else:
            batch_id = str(uuid.uuid4())
            for suggestion in data["suggestions"]:
                if suggestion["status"] == "PROPOSED":
                    suggestion["status"] = "SUPERSEDED"
            for label, value, option in zip("ABC", options, proposal.options):
                suggestion = Suggestion(
                    suggestion_id=str(uuid.uuid4()),
                    field_id=proposal.field_id,
                    value=value,
                    raw_text=option.value,
                    input_revision=state.revision + 1,
                    choice_batch_id=batch_id,
                    label=label,
                    rationale=option.rationale,
                )
                data["suggestions"].append(suggestion.model_dump(mode="json"))
            changes.append({"operation": "propose_choices", "batch_id": batch_id})
    if changes:
        data.update(
            revision=state.revision + 1,
            stage="COLLECTING",
            description_candidate=None,
            active_preview=None,
            active_confirmation=None,
        )
    return (
        DraftState.model_validate(data),
        changes,
        {
            "source_evidence": evidence,
            "batch_id": batch_id,
            "warning": warning,
            "mode": output.mode,
            "advice": output.advice,
            "question_focus": output.question_focus,
        },
    )


def render_reply(
    state: DraftState, changes: list[dict], presentation: dict, asked: set[str]
) -> tuple[str, list[str]]:
    changed = list(dict.fromkeys(c["field_id"] for c in changes if "after" in c))
    lines = [
        "Đã ghi nhận trong bản nháp Agent: " + ", ".join(LABELS[f] for f in changed) + "."
        if changed
        else "Các dữ kiện đã có được giữ nguyên trong lượt này."
    ]
    if presentation.get("advice"):
        lines += ["Tư vấn tham khảo:", presentation["advice"]]
    if presentation.get("warning"):
        lines.append(presentation["warning"])
    for change in changes:
        if "issue" in change:
            reasons = {
                "INVALID_PRICE": "cần một số giá chính xác, dương và tối đa hai chữ số thập phân",
                "REQUIRED_CANNOT_SKIP": "đây là thông tin bắt buộc, bạn có thể bổ sung sau",
                "DATE_POLICY_UNAVAILABLE": "chính sách ngày đang chờ được chốt",
                "CONFLICTING_CANDIDATES": "có các giá trị khác nhau trong cùng lượt",
            }
            reason = reasons.get(
                change["issue"]["code"], "nguồn hoặc giá trị chưa đủ rõ, vui lòng nói lại cụ thể"
            )
            lines.append(f"Chưa ghi nhận {LABELS[change['field_id']]}: {reason}.")
    if any(c.get("issue", {}).get("code") == "DATE_POLICY_UNAVAILABLE" for c in changes):
        lines.append(
            "Chính sách ngày chưa được chốt; yêu cầu ngày gốc được giữ trong issue, chưa diễn giải hay xuất ngày."
        )
    if presentation.get("batch_id"):
        options = [s for s in state.suggestions if s.choice_batch_id == presentation["batch_id"]]
        lines.append(f"Đề xuất cho {LABELS[options[0].field_id]} (chưa chọn):")
        lines.extend(
            f"{s.label}. {s.value}" + (f" — {s.rationale}" if s.rationale else "") for s in options
        )
        lines.append("Bạn có thể chọn A/B/C, hoặc nói Không chọn phương án nào.")
    lines.append(
        "Còn thiếu: " + ", ".join(LABELS[f] for f in state.missing_required) + "."
        if state.missing_required
        else "Đã có các nhóm bắt buộc; phần mô tả/xem trước chưa được triển khai ở mốc này."
    )
    questions = []
    if presentation.get("mode") == "collect" and not presentation.get("batch_id"):
        focus = presentation.get("question_focus") or state.missing_required
        questions = [
            f for f in dict.fromkeys(focus) if f in state.missing_required and f not in asked
        ][:2]
        lines.extend(f"Bạn muốn {LABELS[f].lower()} cụ thể như thế nào?" for f in questions)
    if presentation.get("mode") == "preview":
        lines.append(
            "Chưa có description/Preview hợp lệ để hiển thị hoặc xác nhận; chức năng này thuộc M4."
        )
    if presentation.get("mode") in {"progress", "preview"}:
        lines.extend(
            f"{LABELS[f]}: «{slot.value}»"
            if slot.status == "SET"
            else f"{LABELS[f]}: {slot.status}"
            for f, slot in state.slots.items()
        )
    lines.append("Chưa xác nhận bản nháp; chưa tạo Project/Job trên Core.")
    return "\n".join(lines), questions
