"""Current-turn view intent and seven optional questions; no semantic verifier."""

from app.features.project_drafts.guidance import OPTIONAL_ORDER


def resolve_view(output, offer):
    action = output.view_action
    enabled = False
    reason = "not_requested"
    deferred = output.view_deferred or action == "defer"
    if not deferred:
        if action == "accept_offer":
            enabled = bool(
                offer.get("acceptance_eligible")
                and output.view_offer_receipt_id == offer.get("receipt_id")
            )
            reason = "bound_offer" if enabled else "offer_not_current_or_delivered"
        elif action == "request_now" or output.mode in {"preview", "rewrite"}:
            enabled, reason = True, "current_request"
    mode = output.mode
    if action == "accept_offer" and not enabled and mode in {"preview", "rewrite"}:
        mode = "clarify"
    decision = {
        "version": 2,
        "interpreted_action": action,
        "legacy_view_requested": output.view_requested,
        "enabled": enabled,
        "deferred": deferred,
        "reason": reason,
        "offer_receipt_id": offer.get("receipt_id"),
        "offer_message_id": offer.get("message_id"),
    }
    return output.model_copy(
        update={"mode": mode, "view_requested": enabled, "view_deferred": deferred}
    ), decision


def plan_optional_walk(state, output, context, changes, presentation, message, model_error=False):
    completed = set(context.get("completed", []))
    deferred = context.get("deferred", False)
    previous = context.get("question")
    eligible_turn = bool(message.strip()) and not model_error
    paused = (
        output.mode not in {"collect", "select", "progress"}
        or presentation.get("batch_id")
        or presentation.get("warning")
        or (
            output.optional_requested
            and any(state.slots[f].status != "SET" for f in output.question_focus)
        )
        or any("issue" in c for c in changes)
    )
    transition = None
    if eligible_turn and context.get("status") != "pending" and not state.missing_required:
        if output.optional_deferred or output.view_requested:
            deferred = True
            transition = "deferred"
        elif previous and not paused:
            slot = state.slots[previous]
            transition = "answered" if slot.status != "UNSET" or slot.pending_date else "moved_past"
            completed.add(previous)
    remaining = [
        field
        for field in OPTIONAL_ORDER
        if field not in completed
        and state.slots[field].status == "UNSET"
        and not state.slots[field].pending_date
    ]
    pending = context.get("status") == "pending"
    done = not state.missing_required and (deferred or not remaining) and not pending
    question = None
    if eligible_turn and not paused and not pending and not deferred and not state.missing_required:
        question = remaining[0] if remaining else None
    # Preserve an unanswered question while answering advice/clarification; no timeout.
    retained = previous if paused or not eligible_turn or pending else None
    return {
        "version": 2,
        "completed": [f for f in OPTIONAL_ORDER if f in completed],
        "question": question,
        "retained_question": retained,
        "deferred": deferred,
        "done": done,
        "pending_delivery": pending,
        "previous_receipt_id": context.get("receipt_id"),
        "previous_field": previous,
        "transition": transition,
    }
