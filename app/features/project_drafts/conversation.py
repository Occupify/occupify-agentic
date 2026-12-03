"""LLM intent to fixed catalogue operations; backend owns validation/acceptance."""

import uuid

from app.features.project_drafts.dates import DatePolicy
from app.features.project_drafts.domain import DraftWorkflow
from app.features.project_drafts.guidance import (
    FIELD_ICONS,
    OPTIONAL_GROUPS,
    RELATED_QUESTION_GROUPS,
    REQUIRED_QUESTION_ORDER,
    format_field_question,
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
    compose_deliverables,
    typed_value,
)
from app.features.project_drafts.understanding import Understanding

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
    if (
        len({s.choice_batch_id for s in choices}) != 1
        or len({s.field_id for s in choices}) != 1
        or len({s.display_message_id for s in choices}) != 1
        or len({s.label for s in choices}) != len(choices)
        or len({s.suggestion_id for s in choices}) != len(choices)
    ):
        return []
    return sorted(choices, key=lambda s: s.label)


def resolve_selection(state, selection, display_verified):
    if selection is None:
        return [], False, ""
    if selection.action == "clarify":
        return (
            [],
            False,
            "Bạn vui lòng nói rõ phương án muốn chọn; các dữ kiện đã có vẫn giữ nguyên.",
        )
    choices = active_choices(state)
    if (
        not choices
        or not display_verified
        or selection.batch_id != choices[0].choice_batch_id
        or selection.field_id != choices[0].field_id
    ):
        return (
            [],
            False,
            "Không có bộ lựa chọn đang hiển thị còn hiệu lực cho yêu cầu này; vui lòng yêu cầu gợi ý mới.",
        )
    if selection.action == "reject":
        return [], True, ""
    labels = tuple(s.label for s in choices) if selection.all else selection.labels
    selected = [s for s in choices if s.label in labels]
    if len(selected) != len(labels) or (
        selection.expected_count is not None and len(selected) != selection.expected_count
    ):
        return [], False, "Số lượng hoặc nhãn không khớp bộ hiện tại; vui lòng nói rõ lựa chọn."
    if len(selected) > 1 and choices[0].field_id != FieldId.DELIVERABLES:
        return [], False, "Nhóm thông tin này chỉ nhận một lựa chọn; vui lòng chọn một phương án."
    if choices[0].field_id in DATE_FIELDS:
        return (
            [],
            False,
            "Vui lòng nhập ngày/giờ trực tiếp; chưa áp dụng lựa chọn ngày do AI đề xuất.",
        )
    return selected, False, ""


def _is_selection_echo(value, selected: list[Suggestion]) -> bool:
    """True when the model redundantly echoed the chosen option text(s) into facts."""
    if not selected or not isinstance(value, str) or not value.strip():
        return False
    from app.features.project_drafts.understanding import folded

    norm_val = folded(value)
    norm_opts = [folded(str(s.value)) for s in selected if str(s.value).strip()]
    if not norm_opts or not all(opt in norm_val for opt in norm_opts):
        return False
    remainder = norm_val
    for opt in norm_opts:
        remainder = remainder.replace(opt, " ", 1)
    leftover = [tok for tok in remainder.split() if tok not in {"va", "and", "ca", "chon"}]
    return len(leftover) == 0


def plan_turn(
    state: DraftState,
    message: str,
    output: Understanding,
    receipt_id: str,
    display_verified: bool,
    *,
    date_policy: DatePolicy | None = None,
):
    date_policy = date_policy or DatePolicy()
    candidates, evidence, binding_issues = [], [], []
    mutable = output.mode in {"collect", "select"}
    selection = output.selection if mutable and not output.optional_deferred else None
    selected, rejected, warning = resolve_selection(state, selection, display_verified)
    if output.mode == "select" and selection is None:
        warning = "Bạn vui lòng nói rõ phương án muốn chọn; chưa cập nhật từ câu tham chiếu."
    choices = active_choices(state)
    selection_fields = (
        {selection.field_id} if selection and selection.field_id else {s.field_id for s in choices}
    )
    for fact in output.facts if mutable else []:
        if fact.kind in {"inferred", "suggestion"}:
            continue  # Neither inference nor an unaccepted AI option is an Employer update.
        if fact.kind == "reference":
            if selection is None:
                warning = "Câu tham chiếu cần một bộ lựa chọn còn hiệu lực; chưa dùng làm nội dung dữ kiện."
            continue
        if output.mode == "select" and selection is None:
            continue
        if selection is not None and fact.field_id in selection_fields:
            if selected and _is_selection_echo(fact.value, selected):
                continue  # Ignore redundant model echo of the already-selected stored options.
            # Never turn an unresolved/reference choice into direct field content.
            selected, rejected = [], False
            warning = "Lựa chọn và chỉnh sửa cùng nhóm chưa rõ; vui lòng nói lại nội dung muốn giữ."
            continue
        value = (
            fact.value
            if fact.value is not None
            else fact.normalized_value
            if fact.normalized_value is not None
            else fact.quote
        )
        raw = message  # Server-owned current input; model quote is optional debugging context only.
        if fact.status == "SET" and fact.field_id in DATE_FIELDS:
            try:
                expression = fact.value if fact.value is not None else fact.quote
                if expression is None:
                    raise ValueError("DATE_FORMAT_UNSUPPORTED")
                resolved = date_policy.resolve(fact.field_id, expression, message)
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
            except ValueError as exc:
                binding_issues.append((fact.field_id, str(exc), raw))
            evidence.append(
                {"field_id": fact.field_id, "quote": fact.quote, "interpreted_value": expression}
            )
            continue
        old = state.slots[fact.field_id]
        try:
            canonical = typed_value(fact.field_id, value) if fact.status == "SET" else None
        except ValueError:
            canonical = (
                value  # Domain records the typed validation failure, preserving the old slot.
            )
        same_field = [f for f in output.facts if f.field_id == fact.field_id and f.kind == "update"]
        if (
            len(same_field) == 1
            and old.status == fact.status
            and (fact.status != "SET" or old.value == canonical)
        ):
            continue  # No raw-text/provenance rewrite or revision noise for an identical decision.
        candidates.append(
            FactCandidate(field_id=fact.field_id, status=fact.status, value=value, raw_text=raw)
        )
        evidence.append(
            {"field_id": fact.field_id, "quote": fact.quote, "interpreted_value": value}
        )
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
    if rejected or selected:
        selected_ids = [s.suggestion_id for s in selected]
        for suggestion in data["suggestions"]:
            if suggestion["choice_batch_id"] == choices[0].choice_batch_id:
                suggestion["status"] = (
                    "ACCEPTED" if suggestion["suggestion_id"] in selected_ids else "REJECTED"
                )
        changes.append(
            {
                "operation": "accept_choice" if selected else "reject_choices",
                "batch_id": choices[0].choice_batch_id,
                "selected_suggestion_ids": selected_ids,
            }
        )
        if selected:
            first = selected[0]
            slot = Slot(
                status="SET",
                value=first.value
                if len(selected) == 1
                else compose_deliverables([str(s.value) for s in selected]),
                raw_text=message,
                provenance="AI_SUGGESTED",
                source=SourceRef(
                    receipt_id=receipt_id,
                    actor_id=state.owner_id,
                    recorded_revision=state.revision + 1,
                ),
                acceptance=AcceptanceReceipt(
                    suggestion_id=first.suggestion_id,
                    display_message_id=first.display_message_id,
                    input_receipt_id=receipt_id,
                    owner_id=state.owner_id,
                    session_id=state.session_id,
                    input_revision=state.revision,
                    selected_suggestion_ids=tuple(selected_ids) if len(selected) > 1 else None,
                ),
            )
            data["slots"][first.field_id] = slot.model_dump(mode="json")
            changes.append(
                {
                    "field_id": first.field_id,
                    "before": state.slots[first.field_id].model_dump(mode="json"),
                    "after": slot.model_dump(mode="json"),
                }
            )
    batch_id = None
    if (
        output.proposal
        and mutable
        and not output.optional_deferred
        and selection is None
        and output.mode != "select"
    ):
        proposal = output.proposal
        try:
            if proposal.field_id in DATE_FIELDS:
                raise ValueError("DATE_PROPOSAL_UNSUPPORTED")
            options = [typed_value(proposal.field_id, option.value) for option in proposal.options]
        except ValueError:
            warning = "Các phương án chưa hợp lệ cho nhóm thông tin này; chưa ghi nhận lựa chọn."
        else:
            batch_id = str(uuid.uuid4())
            for suggestion in data["suggestions"]:
                if suggestion["status"] == "PROPOSED":
                    suggestion["status"] = "SUPERSEDED"
            for label, value, option in zip("ABC", options, proposal.options):
                data["suggestions"].append(
                    Suggestion(
                        suggestion_id=str(uuid.uuid4()),
                        field_id=proposal.field_id,
                        value=value,
                        raw_text=option.value,
                        input_revision=state.revision + 1,
                        choice_batch_id=batch_id,
                        label=label,
                        rationale=option.rationale,
                    ).model_dump(mode="json")
                )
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
            "optional_requested": output.optional_requested,
            "optional_deferred": output.optional_deferred,
        },
    )


PERIOD_DISPLAY = {
    "FIXED": "Trọn gói",
    "HOURLY": "Theo giờ",
    "DAY": "Theo ngày",
    "WEEKLY": "Theo tuần",
    "MONTHLY": "Theo tháng",
}
EXPERIENCE_DISPLAY = {
    "ENTRY": "Cơ bản",
    "INTERMEDIATE": "Trung cấp",
    "EXPERT": "Chuyên gia",
}


def _display_slot_value(field: str, value) -> str:
    text = str(value)
    if field == "period":
        return PERIOD_DISPLAY.get(text, text)
    if field == "experience_level":
        return EXPERIENCE_DISPLAY.get(text, text)
    if len(text) > 160:
        return text[:157].rstrip() + "..."
    return text


def _reply_blocks(
    notices: list[str], exchange: list[str], progress: list[str], steps: list[str]
) -> str:
    sections: list[str] = []
    if notices:
        sections.append("\n".join(notices))
    if exchange:
        sections.append("\n".join(exchange))
    if progress:
        sections.append(
            "📊 **Thông tin hiện tại:**\n" + "\n".join("• " + line for line in progress)
        )
    if steps:
        sections.append("\n".join(steps))
    return "\n\n".join(sections)


def render_reply(
    state: DraftState, changes: list[dict], presentation: dict, asked: set[str]
) -> tuple[str, list[str]]:
    set_fields = list(
        dict.fromkeys(
            c["field_id"] for c in changes if "after" in c and c["after"]["status"] == "SET"
        )
    )
    skipped_fields = list(
        dict.fromkeys(
            c["field_id"] for c in changes if "after" in c and c["after"]["status"] == "SKIPPED"
        )
    )
    unknown_fields = list(
        dict.fromkeys(
            c["field_id"] for c in changes if "after" in c and c["after"]["status"] == "UNKNOWN"
        )
    )
    notices: list[str] = []
    if set_fields:
        if len(set_fields) == 1:
            f = set_fields[0]
            val = _display_slot_value(f, state.slots[f].value)
            notices.append(f"✅ **Đã ghi nhận:** {LABELS[f]} — {val}")
        else:
            notices.append("✅ **Đã ghi nhận:**")
            for f in set_fields:
                val = _display_slot_value(f, state.slots[f].value)
                notices.append(f"• **{LABELS[f]}:** {val}")
    if skipped_fields:
        notices.append("⏭️ **Đã bỏ qua:** " + ", ".join(LABELS[f] for f in skipped_fields) + ".")
    if unknown_fields:
        notices.append(
            "🤔 **Chưa quyết định:** " + ", ".join(LABELS[f] for f in unknown_fields) + "."
        )

    exchange: list[str] = []
    progress: list[str] = []
    steps: list[str] = []

    if presentation.get("advice"):
        exchange.append(presentation["advice"])
    elif presentation.get("mode") in {"advice", "explain", "clarify"}:
        focus = presentation.get("question_focus") or []
        fallback = (
            question_help(focus[0])
            if focus
            else "Bạn có thể nêu nhóm thông tin muốn tìm hiểu để mình giải thích hoặc gợi ý phương án phù hợp nhé."
        )
        exchange.append(fallback)

    if presentation.get("warning"):
        notices.append("⚠️ " + presentation["warning"])

    for change in changes:
        if "issue" in change:
            reasons = {
                "INVALID_TEXT": "nội dung trống hoặc vượt giới hạn cho phép",
                "INVALID_ENUM": "cần một giá trị thuộc các phương án hợp lệ của nhóm này",
                "INVALID_PRICE": "cần một số giá chính xác, dương và tối đa hai chữ số thập phân",
                "REQUIRED_CANNOT_SKIP": "đây là thông tin bắt buộc, không thể bỏ qua",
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
            field = change["field_id"]
            notices.append(
                f"⚠️ Chưa cập nhật **{LABELS[field]}**: {reason}."
                + (" Giá trị đã có vẫn giữ nguyên." if state.slots[field].status == "SET" else "")
            )

    for field in DATE_FIELDS:
        slot = state.slots[field]
        if slot.pending_date:
            pending = slot.pending_date
            if pending.reason == "DATE_TIME_REQUIRED":
                notices.append(
                    f"📅 Đã giữ phần ngày **{LABELS[field]}** ({pending.day}); chưa có giờ (HH:mm) theo giờ Việt Nam."
                )
            elif pending.reason == "DATE_ANCHOR_REQUIRED":
                notices.append(
                    "⏰ Đã giữ quan hệ hạn bàn giao; còn thiếu ngày kết thúc rõ ràng để tính."
                )
            else:
                notices.append(
                    "⚠️ Ngày kết thúc đã đổi nên hạn bàn giao dẫn xuất cũ không còn hiệu lực; hãy áp dụng lại quan hệ hạn bàn giao nếu vẫn muốn dùng."
                )
        elif slot.status == "SET" and slot.date_relation and field in set_fields:
            notices.append(
                f"⏰ Hạn bàn giao **{slot.value}** được tính từ {slot.date_relation.days_after} ngày sau ngày kết thúc {slot.date_relation.anchor_day}."
            )

    if presentation.get("batch_id"):
        options = [s for s in state.suggestions if s.choice_batch_id == presentation["batch_id"]]
        field = options[0].field_id
        icon = FIELD_ICONS.get(field, "💡")
        exchange.append(f"{icon} **Đề xuất cho {LABELS[field]}** *(chưa chọn)*:")
        exchange.extend(
            f"• **{s.label}.** {s.value}" + (f" — *{s.rationale}*" if s.rationale else "")
            for s in options
        )
        labels = "/".join(s.label for s in options)
        multi_hint = " (có thể chọn nhiều phương án)" if field == FieldId.DELIVERABLES else ""
        steps.append(
            f"👉 Bạn có thể chọn **{labels}**{multi_hint}, chỉnh sửa theo ý mình, hoặc nói **«Không chọn phương án nào»**."
        )

    questions: list[str] = []
    skip_next_question = bool(
        presentation.get("batch_id") or (presentation.get("warning") and active_choices(state))
    )
    if presentation.get("mode") in {"collect", "select", "progress"} and not skip_next_question:
        ordered_missing = [f for f in REQUIRED_QUESTION_ORDER if f in state.missing_required]
        focus = presentation.get("question_focus") or []
        optional_focus = (
            [
                f
                for f in focus
                if f not in REQUIRED and state.slots[f].status in {"UNSET", "UNKNOWN"}
            ]
            if presentation.get("optional_requested") or not state.missing_required
            else []
        )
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
            available = [f for f in ordered_missing if f not in asked][:1]
        if not available and ordered_missing:
            available = ordered_missing[:1]
        questions = available[:1]
        optional_pairs = {frozenset(group) for group in OPTIONAL_GROUPS if len(group) == 2}
        if len(available) > 1 and frozenset(available[:2]) in (
            RELATED_QUESTION_GROUPS | optional_pairs
        ):
            questions.append(available[1])
        for field in questions:
            steps.append(format_field_question(field))

    offered = presentation.get("optional_offer_fields", [])
    if offered and not questions:
        for f in offered:
            slot = state.slots[f]
            if slot.pending_date and slot.pending_date.reason == "DATE_TIME_REQUIRED":
                steps.append(
                    f"📅 Bạn vui lòng bổ sung giờ (**HH:mm**) cho **{LABELS[f].lower()}** (ngày {slot.pending_date.day}), hoặc nhắn **«bỏ qua»** nếu không cần mục này."
                )
            elif slot.pending_date and slot.pending_date.reason == "DATE_ANCHOR_REQUIRED":
                steps.append(
                    "⏰ Bạn có thể bổ sung ngày kết thúc hoặc nhắn **«bỏ qua»** hạn bàn giao."
                )
            else:
                steps.append(format_field_question(f))

    if presentation.get("mode") in {"progress", "preview"}:
        progress.extend(
            f"**{LABELS[f]}:** phần ngày {slot.pending_date.day or 'chưa đủ mốc'}, đang chờ bổ sung giờ"
            if slot.pending_date
            else f"**{LABELS[f]}:** {_display_slot_value(f, slot.value)}"
            if slot.status == "SET"
            else f"**{LABELS[f]}:** "
            + {"UNSET": "Chưa cung cấp", "UNKNOWN": "Chưa quyết định", "SKIPPED": "Đã bỏ qua"}[
                slot.status
            ]
            for f, slot in state.slots.items()
        )
        if presentation.get("core_status_text"):
            progress.append(presentation["core_status_text"])

    rendered = _reply_blocks(notices, exchange, progress, steps)
    if not rendered:
        rendered = (
            presentation.get("core_status_text") or "Các thông tin đã ghi nhận vẫn được giữ nguyên."
        )
    return rendered, questions
