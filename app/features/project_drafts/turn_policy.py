"""Current-turn view intent and complete all-optional-field walk; no semantic verifier."""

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


def is_optional_resolved(state, field) -> bool:
    slot = state.slots[field]
    return slot.status in {"SET", "SKIPPED", "UNKNOWN"} and not slot.pending_date


def plan_optional_walk(state, output, context, changes, presentation, message, model_error=False):
    previous = context.get("question")
    eligible_turn = bool(message.strip()) and not model_error
    paused = (
        output.mode not in {"collect", "select", "progress"}
        or presentation.get("batch_id")
        or presentation.get("warning")
        or (
            output.optional_requested
            and any(not is_optional_resolved(state, f) for f in output.question_focus)
        )
        or any("issue" in c for c in changes)
    )
    completed = [field for field in OPTIONAL_ORDER if is_optional_resolved(state, field)]
    remaining = [field for field in OPTIONAL_ORDER if not is_optional_resolved(state, field)]

    transition = None
    if eligible_turn and context.get("status") != "pending" and not state.missing_required:
        if previous and previous in completed:
            transition = "skipped" if state.slots[previous].status == "SKIPPED" else "answered"

    pending = context.get("status") == "pending"
    done = not state.missing_required and not remaining and not pending
    question = None
    if (
        eligible_turn
        and not paused
        and not pending
        and not state.missing_required
        and not output.view_requested
        and remaining
    ):
        question = remaining[0]
    # Preserve the unresolved optional question when paused (advice/clarify/proposal/issue/preview).
    retained = (
        previous
        if previous in remaining
        and (paused or not eligible_turn or pending or output.view_requested)
        else None
    )
    return {
        "version": 2,
        "completed": completed,
        "question": question,
        "retained_question": retained,
        "deferred": False,
        "done": done,
        "pending_delivery": pending,
        "previous_receipt_id": context.get("receipt_id"),
        "previous_field": previous,
        "transition": transition,
    }
