"""Fixed catalogue operations and a small affirmative choice-clause grammar."""

import re
import uuid
from dataclasses import dataclass

from app.features.project_drafts.dates import RANGE, DatePolicy
from app.features.project_drafts.domain import DraftWorkflow
from app.features.project_drafts.guidance import (
    FIELD_GUIDANCE,
    OPTIONAL_GROUPS,
    RELATED_QUESTION_GROUPS,
    question_help,
)
from app.features.project_drafts.schemas import (
    DATE_FIELDS,
    REQUIRED,
    AcceptanceReceipt,
    CandidateIssue,
    DateRelation,
    DraftState,
    FactCandidate,
    FieldId,
    PendingDate,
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
    *,
    date_policy: DatePolicy | None = None,
) -> tuple[DraftState, list[dict], dict]:
    date_policy = date_policy or DatePolicy()
    candidates = []
    evidence = []
    binding_issues = []
    text = message[decision.tail_start :] if decision.kind != "none" else message
    unsafe = message.startswith(('"', "'", "“", "`")) or folded(message).startswith(
        ("neu ", "if ", "gia su ")
    )
    for fact in output.facts:
        quote = fact.quote
        shared_fields = {f.field_id for f in output.facts if f.quote == quote}
        if len(shared_fields) > 1 and not (
            shared_fields <= {FieldId.START_DATE, FieldId.END_DATE} and RANGE.fullmatch(quote)
        ):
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
        elif fact.field_id in DATE_FIELDS:
            try:
                resolved = date_policy.resolve(fact.field_id, quote, text)
                if resolved.relation_days is not None:
                    candidates.append(
                        FactCandidate(
                            field_id=fact.field_id,
                            status="PENDING",
                            raw_text=raw,
                            value=fact.normalized_value,
                            date_relation=DateRelation(days_after=resolved.relation_days),
                        )
                    )
                else:
                    if fact.normalized_value is not None and fact.normalized_value != (
                        resolved.value or resolved.day
                    ):
                        if resolved.day:
                            # A forged complete datetime cannot invent a time,
                            # but the verified literal day remains useful.
                            binding_issues.append(
                                (fact.field_id, "DATE_NORMALIZATION_MISMATCH", raw)
                            )
                        else:
                            raise ValueError("DATE_NORMALIZATION_MISMATCH")
                    candidates.append(
                        FactCandidate(
                            field_id=fact.field_id,
                            status="SET" if resolved.value else "PENDING",
                            value=resolved.value,
                            raw_text=raw,
                            pending_date=PendingDate(day=resolved.day, reason="DATE_TIME_REQUIRED")
                            if resolved.day
                            else None,
                        )
                    )
                evidence.append(
                    {
                        "field_id": fact.field_id,
                        "quote": quote,
                        "start": start + decision.tail_start,
                        "end": start + decision.tail_start + len(quote),
                    }
                )
            except ValueError as exc:
                binding_issues.append((fact.field_id, str(exc), raw))
            continue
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
    if selected and selected.field_id in DATE_FIELDS:
        warning = "Vui lòng nhập ngày/giờ trực tiếp; chưa áp dụng lựa chọn ngày do AI đề xuất."
        selected = None
    if any(field == FieldId.END_DATE for field, _, _ in binding_issues):
        candidates = [
            c.model_copy(update={"pending_date": PendingDate(reason="DATE_ANCHOR_REQUIRED")})
            if c.date_relation
            else c
            for c in candidates
        ]
    workflow = DraftWorkflow(state, date_policy=date_policy)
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
            if proposal.field_id in DATE_FIELDS:
                raise ValueError("DATE_PROPOSAL_UNSUPPORTED")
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


def _reply_blocks(exchange: list[str], progress: list[str], steps: list[str]) -> str:
    blocks = []
    if exchange:
        blocks.append("Trao đổi\n" + "\n".join(exchange))
    if progress:
        blocks.append("Tiến độ bản nháp\n" + "\n".join("• " + line for line in progress))
    if steps:
        blocks.append("Bước tiếp theo\n" + "\n".join(steps))
    return "\n\n────────────────────\n\n".join(blocks)


def render_reply(
    state: DraftState, changes: list[dict], presentation: dict, asked: set[str]
) -> tuple[str, list[str]]:
    changed = list(
        dict.fromkeys(
            c["field_id"]
            for c in changes
            if "after" in c and not (c["field_id"] in DATE_FIELDS and c["after"]["status"] != "SET")
        )
    )
    date_changes = [c for c in changes if "after" in c and c["field_id"] in DATE_FIELDS]
    lines = [
        "Đã ghi nhận trong bản nháp Agent: " + ", ".join(LABELS[f] for f in changed) + "."
        if changed
        else "Đã cập nhật trạng thái thông tin ngày trong bản nháp; chi tiết bên dưới."
        if date_changes
        else "Các dữ kiện đã có được giữ nguyên trong lượt này."
    ]
    exchange, steps = [], []
    if presentation.get("advice"):
        exchange += ["Tư vấn tham khảo:", presentation["advice"]]
    elif presentation.get("mode") in {"advice", "explain"}:
        focus = presentation.get("question_focus") or []
        fallback = (
            question_help(focus[0])
            if focus
            else "Bạn có thể nêu nhóm thông tin muốn tìm hiểu để mình giải thích hoặc đưa ví dụ phù hợp."
        )
        exchange.append(fallback)
    if presentation.get("warning"):
        lines.append(presentation["warning"])
    for change in changes:
        if "issue" in change:
            reasons = {
                "INVALID_PRICE": "cần một số giá chính xác, dương và tối đa hai chữ số thập phân",
                "REQUIRED_CANNOT_SKIP": "đây là thông tin bắt buộc, bạn có thể bổ sung sau",
                "DATE_POLICY_UNAVAILABLE": "chính sách ngày đang chờ được chốt",
                "CONFLICTING_CANDIDATES": "có các giá trị khác nhau trong cùng lượt",
                "INVALID_DATE": "ngày hoặc giờ không tồn tại; dùng dd/mm/yyyy hoặc ISO và giờ HH:mm nếu có",
                "DATE_FORMAT_UNSUPPORTED": "dùng dd/mm/yyyy hoặc yyyy-mm-dd; ngày giờ dùng thêm HH:mm",
                "DATE_OFFSET_NEEDS_CLARIFICATION": "có offset/múi giờ; hãy xác nhận ngày giờ địa phương Việt Nam, hệ thống chưa chuyển đổi",
                "DATE_AMBIGUOUS": "ngày còn ước lượng, có điều kiện hoặc nhiều cách hiểu; vui lòng nói rõ",
                "DUE_DATE_IN_PAST": "hạn bàn giao phải từ hôm nay theo giờ Việt Nam trở đi",
                "END_BEFORE_START": "ngày giờ kết thúc phải bằng hoặc sau bắt đầu; dữ liệu trước được giữ nguyên",
                "DATE_NORMALIZATION_MISMATCH": "ngày model diễn giải không khớp nguồn; vui lòng gửi lại ngày rõ ràng",
                "DATE_RELATION_UNSUPPORTED": "chỉ hỗ trợ hạn bàn giao N ngày sau ngày kết thúc, với N từ 0 đến 3650",
                "DUE_DATE_TIME_UNSUPPORTED": "hạn bàn giao dùng ngày, vui lòng làm rõ phần giờ đã nhập",
                "INVALID_DATE_RELATION": "quan hệ vượt miền ngày hợp lệ; vui lòng cung cấp khoảng ngày nhỏ hơn hoặc ngày trực tiếp",
            }
            reason = reasons.get(
                change["issue"]["code"], "nguồn hoặc giá trị chưa đủ rõ, vui lòng nói lại cụ thể"
            )
            lines.append(f"Chưa ghi nhận {LABELS[change['field_id']]}: {reason}.")
    for change in date_changes:
        status = change["after"]["status"]
        if status == "SKIPPED":
            lines.append(
                f"Đã bỏ qua {LABELS[change['field_id']]} theo yêu cầu; có thể bổ sung sau."
            )
        elif status == "UNKNOWN":
            lines.append(
                f"Đã ghi nhận {LABELS[change['field_id']]} chưa quyết định; chưa chốt ngày."
            )
    for field in DATE_FIELDS:
        slot = state.slots[field]
        if slot.pending_date:
            pending = slot.pending_date
            if pending.reason == "DATE_TIME_REQUIRED":
                lines.append(
                    f"Đã giữ phần ngày {LABELS[field]}: {pending.day}; chưa có giờ, chưa ghi thành ngày giờ đầy đủ."
                )
                hint = "Nếu muốn dùng các mốc ngày đang chờ, có thể gửi lại ngày cùng giờ Việt Nam; đây là thông tin tùy chọn."
                if hint not in steps:
                    steps.append(hint)
            elif pending.reason == "DATE_ANCHOR_REQUIRED":
                lines.append(
                    "Đã giữ quan hệ hạn bàn giao; còn thiếu ngày kết thúc rõ ràng để tính."
                )
                steps.append("Bạn có thể bổ sung ngày kết thúc hoặc bỏ qua mốc tùy chọn này.")
            else:
                lines.append(
                    "Ngày kết thúc đã đổi; hạn bàn giao dẫn xuất cũ không còn được dùng. Đã giữ quan hệ gốc."
                )
                steps.append(
                    "Hãy áp dụng lại quan hệ hạn bàn giao nếu vẫn muốn dùng mốc tùy chọn này."
                )
        elif slot.status == "SET" and slot.date_relation:
            lines.append(
                f"Hạn bàn giao {slot.value} được tính từ quan hệ {slot.date_relation.days_after} ngày sau ngày kết thúc {slot.date_relation.anchor_day}; không phải ngày do model tự chốt."
            )
    if presentation.get("batch_id"):
        options = [s for s in state.suggestions if s.choice_batch_id == presentation["batch_id"]]
        exchange.append(question_help(options[0].field_id))
        exchange.append(f"Đề xuất cho {LABELS[options[0].field_id]} (chưa chọn):")
        exchange.extend(
            f"{s.label}. {s.value}" + (f" — {s.rationale}" if s.rationale else "") for s in options
        )
        labels = "/".join(s.label for s in options)
        steps.append(
            f"Bạn có thể chọn {labels}, gửi nội dung chỉnh sửa, hoặc nói Không chọn phương án nào."
        )
    lines.append(
        "Còn thiếu: " + ", ".join(LABELS[f] for f in state.missing_required) + "."
        if state.missing_required
        else "Đã có các nhóm thông tin bắt buộc."
    )
    questions = []
    if presentation.get("mode") == "collect" and not presentation.get("batch_id"):
        focus = presentation.get("question_focus") or []
        optional_focus = [
            f for f in focus if f not in REQUIRED and state.slots[f].status in {"UNSET", "UNKNOWN"}
        ]
        available = [
            f
            for f in dict.fromkeys(focus)
            if (
                f in state.missing_required
                or (f in optional_focus and state.slots[f].status in {"UNSET", "UNKNOWN"})
            )
            and f not in asked
        ]
        if not available and not optional_focus:
            available = [f for f in state.missing_required if f not in asked][:1]
        questions = available[:1]
        optional_pairs = {frozenset(group) for group in OPTIONAL_GROUPS if len(group) == 2}
        if len(available) > 1 and frozenset(available[:2]) in (
            RELATED_QUESTION_GROUPS | optional_pairs
        ):
            questions.append(available[1])
        for field in questions:
            exchange.append(question_help(field))
            steps.append(
                f"Bạn muốn {LABELS[field].lower()} cụ thể như thế nào? Có thể tự viết hoặc nhờ gợi ý."
                + (" Không bắt buộc; có thể bổ sung sau." if field not in REQUIRED else "")
            )
    offered = presentation.get("optional_offer_fields", [])
    if offered:
        steps.extend(FIELD_GUIDANCE[f].explanation for f in offered)
        steps.append(
            "Nếu muốn, bạn có thể bổ sung "
            + ", ".join(LABELS[f].lower() for f in offered)
            + ". Đây là thông tin không bắt buộc; có thể bỏ qua hoặc bổ sung sau."
        )
    if presentation.get("mode") == "preview":
        lines.append("Chưa có bản mô tả tổng hợp để xem trước hoặc xác nhận.")
    if presentation.get("mode") in {"progress", "preview"}:
        lines.extend(
            f"{LABELS[f]}: phần ngày {slot.pending_date.day or 'chưa đủ anchor'}, đang chờ làm rõ"
            if slot.pending_date
            else f"{LABELS[f]}: «{slot.value}»"
            if slot.status == "SET"
            else f"{LABELS[f]}: "
            + {"UNSET": "Chưa cung cấp", "UNKNOWN": "Chưa quyết định", "SKIPPED": "Đã bỏ qua"}[
                slot.status
            ]
            for f, slot in state.slots.items()
            if not slot.pending_date and not slot.date_relation
        )
    lines.append("Chưa xác nhận bản nháp; chưa tạo Project/Job trên Core.")
    return _reply_blocks(exchange, lines, steps), questions
