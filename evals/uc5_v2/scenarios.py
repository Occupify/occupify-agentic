"""Eight explicit scenarios, no generic action interpreter and no production method mocks."""

import hashlib
import json
import uuid
from datetime import UTC, datetime

from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

REQUIRED = ("title", "period", "overview", "goal", "deliverables")
OPTIONAL = (
    "start_price",
    "experience_level",
    "start_date",
    "end_date",
    "due_date",
    "audience",
    "exclusions",
)


class Scenario:
    def __init__(self, db, runtime, config):
        from app.core.security import CurrentUser
        from app.features.project_drafts.dates import DatePolicy
        from app.features.project_drafts.service import ProjectDraftService

        self.db, self.runtime, self.f = db, runtime, config["fixtures"]
        self.owner = CurrentUser(
            user_id=config["owner_uuid"], role="USER", email="mock@example.invalid"
        )
        self.policy = DatePolicy(clock=lambda: datetime(2026, 11, 28, tzinfo=UTC))
        self.service = ProjectDraftService(db, self.owner, date_policy=self.policy)
        self.sid = str(uuid.uuid4())
        self.understanding_calls = self.composition_calls = 0
        self.first_publish_index = len(runtime.transport.events)
        self.turns = 0
        self.description = self.f["description"]

    @property
    def publish_calls(self):
        return len(self.runtime.transport.events) - self.first_publish_index

    async def start(self):
        from app.db.models import ChatSession

        self.db.add(
            ChatSession(id=self.sid, user_id=self.owner.user_id, title="UC5 MOCK", uc5_generation=2)
        )
        await self.db.commit()
        await self.service.bootstrap(self.sid, client_message_id=None, input_digest="a" * 64)

    async def state(self):
        return await self.service.get_state(self.sid)

    async def latest(self):
        from app.db.models import ProjectDraftTurnReceipt

        state = await self.state()
        rows = (
            await self.db.scalars(
                select(ProjectDraftTurnReceipt)
                .where(ProjectDraftTurnReceipt.draft_id == state.draft_id)
                .order_by(ProjectDraftTurnReceipt.created_at.desc())
            )
        ).all()
        return next(r for r in rows if r.outcome_metadata.get("run_id"))

    async def send(self, text, output=None, *, key=None, user=None):
        async def understand(messages, info):
            self.understanding_calls += 1
            payload = json.loads(
                next(
                    p.content
                    for m in reversed(messages)
                    for p in m.parts
                    if isinstance(p, UserPromptPart)
                )
            )
            value = output(payload) if callable(output) else (output or {})
            return ModelResponse(parts=[TextPart(json.dumps(value, ensure_ascii=False))])

        async def compose(messages, info):
            self.composition_calls += 1
            return ModelResponse(parts=[TextPart(self.description)])

        self.turns += 1
        with (
            self.runtime.agent.override(model=FunctionModel(understand)),
            self.runtime.description_agent.override(model=FunctionModel(compose)),
        ):
            return await self.runtime.orchestrator(
                self.db, user or self.owner, self.sid, date_policy=self.policy
            ).handle(
                text,
                client_message_id=key or f"turn-{self.turns}",
                input_digest=hashlib.sha256(text.encode()).hexdigest(),
            )

    async def collect(self, *, price=False):
        values = {k: self.f[k] for k in REQUIRED}
        if price:
            values["start_price"] = self.f["price"]
        return await self.send("; ".join(f"{k}: {v}" for k, v in values.items()), facts(values))

    async def preview(self, *, price=False):
        await self.collect(price=price)
        return await self.send("Cho tôi xem bản tổng hợp", {"view_action": "request_now"})

    async def confirm(self):
        state = await self.state()
        return await self.send("XÁC NHẬN BẢN NHÁP " + state.active_preview.confirmation_code)

    async def actions(self, message_id):
        from app.features.project_drafts.actions import actions_for_messages

        return (await actions_for_messages(self.db, self.owner, self.sid, [message_id])).get(
            message_id, []
        )


def facts(values):
    return {"facts": [{"field_id": k, "value": str(v)} for k, v in values.items()]}


async def blocked(action, db):
    from app.core.errors import AppError

    try:
        await action()
    except AppError as exc:
        await db.rollback()
        return exc.status_code in {403, 404, 409}
    return False


async def start(s):
    await s.send(
        "Tên và tổng quan: " + s.f["title"] + ". " + s.f["overview"],
        facts({k: s.f[k] for k in ["title", "overview"]}),
    )
    state = await s.state()
    return {
        "supplied_slots": {k: v.value for k, v in state.slots.items() if v.status == "SET"},
        "missing_required": sorted(str(k) for k in state.missing_required),
        "period_status": state.slots["period"].status,
        "stage": state.stage,
        "no_preview": state.active_preview is None,
        "no_confirmation": state.active_confirmation is None,
        "composition_calls": s.composition_calls,
        "publish_calls": s.publish_calls,
    }


async def choices(s):
    values = {k: s.f[k] for k in ["title", "period", "overview", "goal"]}
    output = facts(values) | {
        "proposal": {
            "field_id": "deliverables",
            "options": [{"value": v, "rationale": "Phương án giả lập"} for v in s.f["options"]],
        }
    }
    proposed = await s.send("; ".join(values.values()) + ". Gợi ý phần bàn giao.", output)
    before = await s.state()
    pending = before.slots["deliverables"].status

    def select_b(payload):
        batch = payload["state"]["choices"][0]["batch_id"]
        return {
            "mode": "select",
            "selection": {
                "action": "choose",
                "field_id": "deliverables",
                "batch_id": batch,
                "labels": ["B"],
            },
            "facts": [{"field_id": "audience", "value": s.f["audience"]}],
        }

    await s.send("Chọn B, dành cho " + s.f["audience"], select_b)
    state = await s.state()
    slot = state.slots["deliverables"]
    a = slot.acceptance
    receipt = await s.latest()
    return {
        "suggestion_unaccepted_status": pending,
        "saved_fields": {k: state.slots[k].value for k in values},
        "deliverables": slot.value,
        "provenance": slot.provenance,
        "audience": state.slots["audience"].value,
        "acceptance_receipt_valid": bool(
            a
            and a.owner_id == s.owner.user_id
            and a.session_id == s.sid
            and a.display_message_id == proposed.message_id
            and a.input_receipt_id == receipt.id
            and a.input_revision == before.revision
            and receipt.revision_after == state.revision
            and a.suggestion_id
            == next(v.suggestion_id for v in state.suggestions if v.label == "B")
            and receipt.execution_status == "DELIVERED"
        ),
        "batch_statuses": [v.status for v in sorted(state.suggestions, key=lambda v: v.label)],
        "one_revision_for_selection_and_tail": state.revision == before.revision + 1,
        "publish_calls": s.publish_calls,
    }


async def optional(s):
    replies = [await s.collect()]
    asked = [(await s.latest()).outcome_metadata["optional_walk"]["question"]]
    replies.append(
        await s.send("Giá khởi điểm chính xác 10000000 VND", facts({"start_price": s.f["price"]}))
    )
    asked.append((await s.latest()).outcome_metadata["optional_walk"]["question"])
    replies.append(
        await s.send(
            "Bỏ qua mức kinh nghiệm",
            {"facts": [{"field_id": "experience_level", "status": "SKIPPED"}]},
        )
    )
    asked.append((await s.latest()).outcome_metadata["optional_walk"]["question"])
    await s.send("Các thông tin bổ sung còn lại để sau", {"optional_deferred": True})
    state = await s.state()
    r = await s.latest()
    return {
        "asked_fields": asked,
        "optional_not_required": all("không bắt buộc" in x.reply.lower() for x in replies),
        "price": str(state.slots["start_price"].value),
        "experience_status": state.slots["experience_level"].status,
        "other_optional_statuses": {k: state.slots[k].status for k in OPTIONAL[2:]},
        "required_all_set": all(state.slots[k].status == "SET" for k in REQUIRED),
        "delivered_view_offer": r.execution_status == "DELIVERED"
        and r.outcome_metadata.get("view_offer_version") == 1,
        "stage": state.stage,
        "no_preview": state.active_preview is None,
        "composition_calls": s.composition_calls,
    }


async def current_view(s):
    await s.send(
        "Cho xem dự án " + s.f["title"],
        facts({"title": s.f["title"]}) | {"view_action": "request_now"},
    )
    await s.send(
        "Bổ sung thông tin chính",
        facts({k: s.f[k] for k in REQUIRED[1:]}) | {"view_requested": True},
    )
    old = s.composition_calls == 0 and (await s.state()).active_preview is None
    await s.send("Giá là 10000000", facts({"start_price": s.f["price"]}) | {"view_requested": True})
    price = s.composition_calls == 0 and (await s.state()).active_preview is None
    await s.send("Hoãn các optional còn lại", {"optional_deferred": True})
    receipt = await s.latest()
    offer_id, offer_message_id = receipt.id, receipt.message_id
    offer_delivered = receipt.execution_status == "DELIVERED"

    def accept(payload):
        return {
            "view_action": "accept_offer",
            "view_offer_receipt_id": payload["current_view_offer"]["receipt_id"],
        }

    reply = await s.send("Ừ gửi tôi xem nhé", accept)
    state = await s.state()
    from app.db.repositories.project_draft_review import ProjectDraftReviewRepository

    row = await ProjectDraftReviewRepository(s.db, s.owner, date_policy=s.policy).preview(
        state, display=True
    )
    decision = (await s.latest()).outcome_metadata.get("view_decision", {})
    return {
        "old_view_did_not_compose": old,
        "price_only_did_not_compose": price,
        "accepted_delivered_offer": offer_delivered
        and decision.get("enabled") is True
        and decision.get("reason") == "bound_offer"
        and decision.get("offer_receipt_id") == offer_id
        and decision.get("offer_message_id") == offer_message_id,
        "stage": state.stage,
        "preview_body": json.loads(row.snapshot["content"]["body_json"]),
        "display_link_verified": state.active_preview.display_message_id == reply.message_id,
        "composition_calls": s.composition_calls,
        "publish_calls": s.publish_calls,
    }


async def edit_preview(s):
    await s.preview()
    before = await s.state()
    code = before.active_preview.confirmation_code
    old_hash = before.active_preview.content_hash
    await s.confirm()
    confirmed = await s.state()
    await s.send("Đổi mục tiêu: " + s.f["edited_goal"], facts({"goal": s.f["edited_goal"]}))
    changed = await s.state()
    preview_gone = changed.active_preview is None
    confirmation_gone = changed.active_confirmation is None
    bad = await blocked(lambda: s.send("XÁC NHẬN BẢN NHÁP " + code), s.db)
    s.description = s.f["edited_description"]
    await s.send("Cho xem bản mới", {"view_action": "request_now"})
    state = await s.state()
    return {
        "changed_slot_fields": sorted(
            str(k)
            for k in state.slots
            if state.slots[k].model_dump(mode="json") != before.slots[k].model_dump(mode="json")
        ),
        "goal": state.slots["goal"].value,
        "old_preview_invalidated": preview_gone,
        "old_confirmation_invalidated": confirmation_gone
        and confirmed.active_confirmation is not None,
        "old_code_blocked": bad,
        "new_preview_version": state.active_preview.version,
        "new_preview_hash_differs": state.active_preview.content_hash != old_hash,
        "description_keeps_negation": "Không bán hàng online." in state.description_candidate.text,
        "description_uses_edited_goal": "sinh viên" in state.description_candidate.text,
        "stage": state.stage,
        "publish_calls": s.publish_calls,
    }


async def confirm(s):
    await s.preview()
    before = await s.state()
    code = before.active_preview.confirmation_code
    await s.send("Đồng ý", {"mode": "progress"})
    generic = (await s.state()).stage != "CONFIRMED_DRAFT"
    await s.send('"XÁC NHẬN BẢN NHÁP ' + code + '"', {"mode": "progress"})
    quoted = (await s.state()).stage != "CONFIRMED_DRAFT"
    wrong = ("A" if code[0] != "A" else "B") + code[1:]
    wrong_blocked = await blocked(lambda: s.send("XÁC NHẬN BẢN NHÁP " + wrong), s.db)
    from app.core.security import CurrentUser

    foreign = CurrentUser(user_id="14db5669-0fc0-4c19-acdd-4132a84c44b9", role="USER")
    foreign_blocked = await blocked(lambda: s.send("XÁC NHẬN BẢN NHÁP " + code, user=foreign), s.db)
    count = s.understanding_calls + s.composition_calls
    await s.confirm()
    state = await s.state()
    r = await s.latest()
    return {
        "generic_not_confirmation": generic,
        "quoted_not_confirmation": quoted,
        "wrong_code_blocked": wrong_blocked,
        "foreign_blocked": foreign_blocked,
        "stage": state.stage,
        "confirmation_receipt_delivered": r.execution_status == "DELIVERED"
        and state.active_confirmation.receipt_id == r.id,
        "confirmation_revision_bound": state.active_confirmation.confirmed_at_revision
        == state.revision,
        "deterministic_model_calls": s.understanding_calls + s.composition_calls - count,
        "publish_calls": s.publish_calls,
    }


async def payload(s):
    await s.preview(price=True)
    unconfirmed = await blocked(lambda: s.service.export_confirmed_payload(s.sid), s.db)
    await s.confirm()
    out = await s.service.export_confirmed_payload(s.sid)
    again = await s.service.export_confirmed_payload(s.sid)
    body = json.loads(out.request_body_json)
    from app.db.models import ProjectDraftPreview

    row = await s.db.scalar(
        select(ProjectDraftPreview).where(
            ProjectDraftPreview.draft_id == out.draft_id,
            ProjectDraftPreview.version == out.preview_version,
        )
    )
    return {
        "unconfirmed_export_blocked": unconfirmed,
        "body": body,
        "price_is_json_number": type(body.get("startPrice")) in {int, float},
        "optional_omitted": not any(
            k in body for k in ["dueDate", "experienceLevel", "startDate", "endDate"]
        ),
        "internal_fields_absent": set(body) == {"title", "description", "period", "startPrice"},
        "exact_immutable_body": out.request_body_json == row.snapshot["content"]["body_json"],
        "export_replay_same": again.request_body_json == out.request_body_json
        and again.content_hash == out.content_hash,
        "publish_calls": s.publish_calls,
    }


async def creation(s):
    preview = await s.preview(price=True)
    (action,) = await s.actions(preview.message_id)
    calls = s.understanding_calls + s.composition_calls
    confirmation = await s.send(action.command)
    first = s.publish_calls
    (offer_action,) = await s.actions(confirmation.message_id)
    offered = await s.send(offer_action.command)
    offer_calls = s.publish_calls
    (create_action,) = await s.actions(offered.message_id)
    sent = await s.send(create_action.command, key="create-once")
    after_send = s.publish_calls
    await s.send(create_action.command, key="create-once")
    replay = s.publish_calls
    await s.send(create_action.command, key="different-client-id")
    new = s.publish_calls
    state = await s.state()
    from app.features.project_drafts.creation import CreationRepository

    receipt = await CreationRepository(s.db, s.owner, date_policy=s.policy).record(state)
    event, options = s.runtime.transport.events[s.first_publish_index]
    return {
        "draft_confirmation_publish_calls": first,
        "offer_publish_calls": offer_calls,
        "publish_calls": after_send,
        "body": event["project"],
        "event_owner": event["userId"],
        "jobs": event["jobs"],
        "stable_event_id": event["eventId"] == receipt.id == options["message_id"],
        "receipt_status": receipt.outcome_metadata["core_status"],
        "replay_publish_calls": replay,
        "new_request_publish_calls": new,
        "no_fresh_actions_after_send": not await s.actions(offered.message_id)
        and not await s.actions(sent.message_id),
        "deterministic_model_calls": s.understanding_calls + s.composition_calls - calls,
        "no_core_created_result": receipt.outcome_metadata.get("core_result") is None,
    }


SCENARIOS = {
    "start": start,
    "choices": choices,
    "optional": optional,
    "current_view": current_view,
    "edit_preview": edit_preview,
    "confirm": confirm,
    "payload": payload,
    "creation": creation,
}
