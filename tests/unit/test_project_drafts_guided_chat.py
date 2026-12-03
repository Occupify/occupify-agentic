"""LLM intent/typed updates to real owned persistence; no provider/eval harness."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from app.db.models import ChatSession, ProjectDraftChange, ProjectDraftTurnReceipt
from app.features.project_drafts.agent import draft_agent
from app.features.project_drafts.orchestrator import ProjectDraftOrchestrator
from app.features.project_drafts.schemas import FactCandidate
from app.features.project_drafts.service import ProjectDraftService

OPTIONS = ["Trang chủ và trang sản phẩm", "Trang giới thiệu và liên hệ", "Blog thời trang thể thao"]


async def seed(db, user, monkeypatch, facts=None):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "UC5_V2_ENROLLMENT_ENABLED", True)
    db.add(ChatSession(id="intent-chat", user_id=user.user_id, title="Synthetic", uc5_generation=2))
    await db.commit()
    svc = ProjectDraftService(db, user)
    await svc.bootstrap("intent-chat", client_message_id=None, input_digest="a" * 64)
    if facts:
        await svc.apply(
            "intent-chat",
            1,
            [FactCandidate(field_id=k, value=v, raw_text=v) for k, v in facts.items()],
            client_message_id="seed",
            input_digest="f" * 64,
        )
    return svc


def payload(messages):
    return json.loads(
        next(
            p.content for m in reversed(messages) for p in m.parts if isinstance(p, UserPromptPart)
        )
    )


def model(outputs, calls):
    async def respond(messages, info):
        calls.append((messages, info))
        out = outputs[min(len(calls) - 1, len(outputs) - 1)]
        if callable(out):
            out = out(payload(messages))
        return ModelResponse(parts=[TextPart(json.dumps(out, ensure_ascii=False))])

    return FunctionModel(respond)


def selected(p, labels=("A",), all=False):
    choices = p["state"]["choices"]
    return {
        "mode": "select",
        "selection": {
            "action": "choose",
            "field_id": choices[0]["field"],
            "batch_id": choices[0].get("batch_id", "missing-at-base"),
            "labels": list(labels) if not all else [],
            "all": all,
            "expected_count": 3 if all else None,
        },
    }


async def send(db, user, text, key):
    import hashlib

    return await ProjectDraftOrchestrator(db, user, "intent-chat").handle(
        text, client_message_id=key, input_digest=hashlib.sha256(text.encode()).hexdigest()
    )


@pytest.mark.parametrize(
    "text",
    [
        "trọn gói đi nhé",
        "Tôi muốn tính giá dự án trọn gọi nhé tức là trả một lượng tiền cho dự án luôn.",
    ],
)
async def test_normalized_period_does_not_need_quote_or_alias_match(
    test_db, mock_user, monkeypatch, text
):
    svc = await seed(test_db, mock_user, monkeypatch)
    calls = []
    with draft_agent.override(
        model=model([{"facts": [{"field_id": "period", "value": "FIXED"}]}], calls)
    ):
        result = await send(test_db, mock_user, text, "period")
    state = await svc.get_state("intent-chat")
    assert state.slots["period"].value == "FIXED" and state.slots["period"].raw_text == text
    assert state.slots["period"].provenance == "USER_PROVIDED" and len(calls) == 1
    assert "Đã ghi nhận" in result.reply


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("all", [False, True])
async def test_natural_choice_resolves_stored_values_and_audience_in_one_revision(
    client, test_db, mock_user, monkeypatch, stream, all
):
    svc = await seed(test_db, mock_user, monkeypatch)
    calls = []

    def choose(p):
        out = selected(p, all=all)
        # A model reference literal must not override stored selection values.
        out["facts"] = [
            {"field_id": "deliverables", "value": "Tôi muốn có cả 3 nhé", "kind": "reference"},
            {"field_id": "audience", "value": "chủ yếu dành cho học sinh"},
        ]
        return out

    with draft_agent.override(
        model=model(
            [
                {
                    "proposal": {
                        "field_id": "deliverables",
                        "options": [{"value": v} for v in OPTIONS],
                    }
                },
                choose,
            ],
            calls,
        )
    ):
        first = await send(test_db, mock_user, "Gợi ý bàn giao", "proposal")
        before = await svc.get_state("intent-chat")
        text = (
            "Tôi muốn có cả 3 nhé" if all else "Tôi chọn phương án A nhé"
        ) + ", chủ yếu dành cho học sinh."
        response = await client.post(
            f"/ai/chat/messages?stream={str(stream).lower()}",
            data={"sessionId": "intent-chat", "message": text, "clientMessageId": "choose"},
        )
        assert response.status_code == 200
        if stream:
            events = [
                (b.splitlines()[0][7:], json.loads(b.split("data: ", 1)[1]))
                for b in response.text.split("\n\n")
                if b.startswith("event: ")
            ]
            assert [n for n, _ in events] == ["meta", "delta", "done"]
            reply = events[1][1]["text"]
        else:
            reply = response.json()["data"]["reply"]
        replay = await client.post(
            "/ai/chat/messages",
            data={"sessionId": "intent-chat", "message": text, "clientMessageId": "choose"},
        )
        assert replay.status_code == 200 and replay.json()["data"]["reply"] == reply
    after = await svc.get_state("intent-chat")
    slot = after.slots["deliverables"]
    assert slot.value == ("\n".join("• " + v for v in OPTIONS) if all else OPTIONS[0])
    assert (
        slot.provenance == "AI_SUGGESTED" and slot.acceptance.display_message_id == first.message_id
    )
    assert (
        after.revision == before.revision + 1
        and after.slots["audience"].value == "chủ yếu dành cho học sinh"
    )
    assert slot.source.receipt_id == after.slots["audience"].source.receipt_id
    accepted = [s.suggestion_id for s in after.suggestions if s.status == "ACCEPTED"]
    assert len(accepted) == (3 if all else 1)
    if all:
        assert list(slot.acceptance.selected_suggestion_ids) == accepted
    assert len(calls) == 2
    receipt = await test_db.get(ProjectDraftTurnReceipt, slot.source.receipt_id)
    assert receipt.execution_status == "DELIVERED"
    assert (
        len(
            (
                await test_db.scalars(
                    select(ProjectDraftChange).where(ProjectDraftChange.receipt_id == receipt.id)
                )
            ).all()
        )
        == 1
    )


async def test_view_ignores_reextraction_and_duplicate_updates_are_noop(
    test_db, mock_user, monkeypatch
):
    svc = await seed(
        test_db, mock_user, monkeypatch, {"title": "BuyMyShoePlease", "overview": "Chỉ quảng bá"}
    )
    before = await svc.get_state("intent-chat")
    calls = []
    with draft_agent.override(
        model=model(
            [
                {"mode": "preview", "facts": [{"field_id": "title", "value": "Forged overwrite"}]},
                {
                    "facts": [
                        {
                            "field_id": "title",
                            "value": "BuyMyShoePlease",
                            "quote": "không nguyên văn",
                        }
                    ]
                },
            ],
            calls,
        )
    ):
        preview = await send(test_db, mock_user, "Cho tôi xem bản preview đi", "view")
        repeat = await send(test_db, mock_user, "Giữ tên dự án như cũ nhé", "repeat")
    after = await svc.get_state("intent-chat")
    assert after == before and "Chưa ghi nhận Tên dự án" not in preview.reply
    assert "BuyMyShoePlease" in preview.reply and "còn thiếu các trường bắt buộc" in preview.reply
    assert "Chưa ghi nhận Tên dự án" not in repeat.reply and len(calls) == 2


async def test_rejected_update_preserves_existing_value_and_required_question_priority(
    test_db, mock_user, monkeypatch
):
    svc = await seed(test_db, mock_user, monkeypatch, {"title": "Tên cũ"})
    calls = []
    with draft_agent.override(
        model=model(
            [
                {
                    "facts": [{"field_id": "title", "value": "X" * 256}],
                    "question_focus": ["start_date", "end_date"],
                }
            ],
            calls,
        )
    ):
        result = await send(test_db, mock_user, "Sửa tên thành tên dài", "bad")
    after = await svc.get_state("intent-chat")
    assert after.slots["title"].value == "Tên cũ"
    assert "Chưa cập nhật **Tên dự án**" in result.reply and "vẫn giữ" in result.reply
    assert "ngày bắt đầu" not in result.reply.lower() and "tổng quan" in result.reply.lower()


@pytest.mark.parametrize(
    "failure",
    [
        "stale",
        "no_display",
        "not_delivered",
        "wrong_batch",
        "wrong_count",
        "scalar_multi",
        "missing_label",
    ],
)
async def test_invalid_choice_context_never_falls_back_to_literal_fact(
    test_db, mock_user, monkeypatch, failure
):
    from app.db.models import ProjectDraft

    svc = await seed(test_db, mock_user, monkeypatch)
    field = "period" if failure == "scalar_multi" else "deliverables"
    values = ["FIXED", "HOURLY"] if field == "period" else OPTIONS
    if failure == "missing_label":
        values = OPTIONS[:2]
    calls = []
    with draft_agent.override(
        model=model(
            [{"proposal": {"field_id": field, "options": [{"value": v} for v in values]}}], calls
        )
    ):
        await send(test_db, mock_user, "Xin gợi ý", "proposal")
    before = await svc.get_state("intent-chat")
    batch = before.suggestions[0].choice_batch_id
    if failure == "stale":
        await svc.apply(
            "intent-chat",
            before.revision,
            [FactCandidate(field_id="title", value="Concurrent", raw_text="Concurrent")],
            client_message_id="edit",
            input_digest="e" * 64,
        )
    if failure == "no_display":
        row = await test_db.scalar(select(ProjectDraft))
        data = row.state
        for option in data["suggestions"]:
            option["display_message_id"] = None
        row.state = dict(data)
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(row, "state")
        await test_db.commit()
    if failure == "not_delivered":
        receipt = await test_db.scalar(
            select(ProjectDraftTurnReceipt).where(
                ProjectDraftTurnReceipt.message_id == before.suggestions[0].display_message_id
            )
        )
        receipt.execution_status = "COMMITTED"
        await test_db.commit()
    current = await svc.get_state("intent-chat")
    selection = {
        "action": "choose",
        "field_id": field,
        "batch_id": "foreign-batch" if failure == "wrong_batch" else batch,
        "labels": ["A", "B"]
        if failure == "scalar_multi"
        else ["C"]
        if failure == "missing_label"
        else ["A"],
    }
    if failure == "wrong_count":
        selection |= {"labels": [], "all": True, "expected_count": 2}
    with draft_agent.override(
        model=model(
            [
                {
                    "mode": "select",
                    "selection": selection,
                    "facts": [
                        {
                            "field_id": field,
                            "value": "Tôi chọn phương án A nhé",
                            "kind": "reference",
                        }
                    ],
                }
            ],
            [],
        )
    ):
        result = await send(test_db, mock_user, "Tôi chọn phương án A nhé", "invalid")
    after = await svc.get_state("intent-chat")
    assert after == current and after.slots[field].status == "UNSET"
    assert "Đã ghi nhận" not in result.reply


@pytest.mark.parametrize(
    "text", ['"Tôi chọn A"', "Nếu chọn A thì sao?", "Được đồng ý", "Tôi muốn có cả3"]
)
async def test_ambiguous_or_unbound_model_intent_is_read_only(
    test_db, mock_user, monkeypatch, text
):
    svc = await seed(test_db, mock_user, monkeypatch)
    before = await svc.get_state("intent-chat")
    with draft_agent.override(
        model=model(
            [
                {
                    "mode": "clarify",
                    "advice": "Bạn muốn chọn phương án nào?",
                    "facts": [{"field_id": "deliverables", "value": text, "kind": "reference"}],
                }
            ],
            [],
        )
    ):
        await send(test_db, mock_user, text, "unclear")
    assert await svc.get_state("intent-chat") == before


@pytest.mark.parametrize("mode,kind", [("collect", "reference"), ("select", "update")])
async def test_missing_structured_choice_cannot_become_literal_deliverables(
    test_db, mock_user, monkeypatch, mode, kind
):
    svc = await seed(test_db, mock_user, monkeypatch)
    with draft_agent.override(
        model=model(
            [
                {
                    "mode": mode,
                    "facts": [
                        {"field_id": "deliverables", "value": "Tôi muốn có cả3", "kind": kind}
                    ],
                }
            ],
            [],
        )
    ):
        result = await send(test_db, mock_user, "Tôi muốn có cả3", "ref")
    assert (await svc.get_state("intent-chat")).slots["deliverables"].status == "UNSET"
    assert "Đã ghi nhận" not in result.reply


async def test_multiselect_member_invariant_and_old_single_reader(test_db, mock_user, monkeypatch):
    import copy

    from pydantic import ValidationError

    from app.features.project_drafts.schemas import DraftState

    svc = await seed(test_db, mock_user, monkeypatch)
    with draft_agent.override(
        model=model(
            [
                {
                    "proposal": {
                        "field_id": "deliverables",
                        "options": [{"value": v} for v in OPTIONS],
                    }
                },
                lambda p: selected(p, labels=("B", "A")),
            ],
            [],
        )
    ):
        await send(test_db, mock_user, "Gợi ý", "p")
        await send(test_db, mock_user, "Chọn A và B nhé", "ab")
    state = await svc.get_state("intent-chat")
    slot = state.slots["deliverables"]
    assert slot.value == "• Trang chủ và trang sản phẩm\n• Trang giới thiệu và liên hệ"
    assert [s.status for s in state.suggestions] == ["ACCEPTED", "ACCEPTED", "REJECTED"]
    raw = state.model_dump(mode="json")
    for corrupt in (
        "duplicate",
        "missing",
        "reversed",
        "pointer",
        "batch",
        "display",
        "revision",
        "owner",
        "value",
        "extra_accepted",
        "duplicate_row",
    ):
        data = copy.deepcopy(raw)
        a = data["slots"]["deliverables"]["acceptance"]
        if corrupt == "duplicate":
            a["selected_suggestion_ids"] = [a["suggestion_id"]] * 2
        elif corrupt == "missing":
            a["selected_suggestion_ids"][1] = "not-a-member"
        elif corrupt == "reversed":
            a["selected_suggestion_ids"].reverse()
            a["suggestion_id"] = a["selected_suggestion_ids"][0]
        elif corrupt == "pointer":
            a["suggestion_id"] = "other"
        elif corrupt == "batch":
            data["suggestions"][1]["choice_batch_id"] = "other"
        elif corrupt == "display":
            data["suggestions"][1]["display_message_id"] = "other"
        elif corrupt == "revision":
            data["suggestions"][1]["input_revision"] += 1
        elif corrupt == "owner":
            a["owner_id"] = "foreign"
        elif corrupt == "value":
            data["slots"]["deliverables"]["value"] = "Invented scope"
        elif corrupt == "extra_accepted":
            data["suggestions"][2]["status"] = "ACCEPTED"
        else:
            data["suggestions"].append(copy.deepcopy(data["suggestions"][0]))
        with pytest.raises(ValidationError):
            DraftState.model_validate(data)
    # Existing single receipt JSON carries no new key, and remains valid/readable.
    data = copy.deepcopy(raw)
    a = data["slots"]["deliverables"]["acceptance"]
    a.pop("selected_suggestion_ids")
    data["slots"]["deliverables"]["value"] = OPTIONS[0]
    data["suggestions"][1]["status"] = "REJECTED"
    old = DraftState.model_validate(data)
    assert old.slots["deliverables"].acceptance.selected_suggestion_ids is None
    assert (
        "selected_suggestion_ids"
        not in old.model_dump(mode="json")["slots"]["deliverables"]["acceptance"]
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("boundary", ["save", "link"])
async def test_multi_commit_survives_delivery_failure_and_same_id_retry(
    client, test_db, mock_user, monkeypatch, stream, boundary
):
    from app.db.models import ChatMessage
    from app.db.repositories.chat import ChatRepository
    from app.db.repositories.project_drafts import ProjectDraftRepository

    svc = await seed(test_db, mock_user, monkeypatch)
    calls = []
    with draft_agent.override(
        model=model(
            [
                {
                    "proposal": {
                        "field_id": "deliverables",
                        "options": [{"value": v} for v in OPTIONS],
                    }
                },
                lambda p: selected(p, all=True),
            ],
            calls,
        )
    ):
        await send(test_db, mock_user, "Xin gợi ý", "p")

        async def fail(*args, **kwargs):
            raise RuntimeError("synthetic delivery failure")

        with monkeypatch.context() as patch:
            patch.setattr(
                ChatRepository if boundary == "save" else ProjectDraftRepository,
                "save_turn" if boundary == "save" else "deliver_conversation",
                fail,
            )
            failed = await client.post(
                f"/ai/chat/messages?stream={str(stream).lower()}",
                data={
                    "sessionId": "intent-chat",
                    "message": "Chọn cả3",
                    "clientMessageId": "multi",
                },
            )
        assert failed.status_code == (200 if stream else 500)
        assert "UC5_V2_DELIVERY_FAILED" in failed.text and "event: delta" not in failed.text
        committed = await svc.get_state("intent-chat")
        assert len(committed.slots["deliverables"].acceptance.selected_suggestion_ids) == 3
        retried = await client.post(
            "/ai/chat/messages",
            data={"sessionId": "intent-chat", "message": "Chọn cả3", "clientMessageId": "multi"},
        )
        assert retried.status_code == 200 and len(calls) == 2
    assert (await svc.get_state("intent-chat")) == committed
    assert len((await test_db.scalars(select(ChatMessage))).all()) == 4


async def test_choice_cas_race_preserves_concurrent_state_without_accepting(
    test_db, mock_user, monkeypatch
):
    from app.core.errors import AppError
    from app.db.repositories.project_drafts import ProjectDraftRepository

    svc = await seed(test_db, mock_user, monkeypatch)
    original = ProjectDraftRepository.commit_conversation

    async def race(self, before, state, changes, *args, **kwargs):
        await svc.apply(
            "intent-chat",
            before.revision,
            [FactCandidate(field_id="title", value="Concurrent", raw_text="Concurrent")],
            client_message_id="race",
            input_digest="c" * 64,
        )
        return await original(self, before, state, changes, *args, **kwargs)

    with draft_agent.override(
        model=model(
            [
                {
                    "proposal": {
                        "field_id": "deliverables",
                        "options": [{"value": v} for v in OPTIONS],
                    }
                },
                lambda p: selected(p, all=True),
            ],
            [],
        )
    ):
        await send(test_db, mock_user, "Gợi ý", "p")
        monkeypatch.setattr(ProjectDraftRepository, "commit_conversation", race)
        with pytest.raises(AppError) as exc:
            await send(test_db, mock_user, "Chọn cả3", "race-select")
    assert exc.value.status_code == 409
    after = await svc.get_state("intent-chat")
    assert (
        after.slots["title"].value == "Concurrent" and after.slots["deliverables"].status == "UNSET"
    )


async def test_optional_explicit_request_and_business_invalid_values_keep_authority(
    test_db, mock_user, monkeypatch
):
    svc = await seed(test_db, mock_user, monkeypatch)
    with draft_agent.override(
        model=model(
            [
                {
                    "optional_requested": True,
                    "question_focus": ["start_date", "end_date"],
                    "facts": [
                        {"field_id": "period", "value": "APPROVED"},
                        {"field_id": "start_price", "value": "10 triệu khoảng"},
                        {"field_id": "goal", "status": "SKIPPED"},
                    ],
                }
            ],
            [],
        )
    ):
        result = await send(
            test_db, mock_user, "Giải thích giúp ngày bắt đầu và ngày kết thúc", "dates"
        )
    state = await svc.get_state("intent-chat")
    assert {i.code for i in state.issues} == {
        "INVALID_ENUM",
        "INVALID_PRICE",
        "REQUIRED_CANNOT_SKIP",
    }
    assert "ngày bắt đầu" in result.reply.lower() and "tùy chọn" in result.reply.lower()
    assert state.stage == "COLLECTING" and all(s.status == "UNSET" for s in state.slots.values())


async def test_identical_noop_does_not_hide_conflicting_update_same_field(
    test_db, mock_user, monkeypatch
):
    svc = await seed(test_db, mock_user, monkeypatch, {"title": "Old"})
    with draft_agent.override(
        model=model(
            [
                {
                    "facts": [
                        {"field_id": "title", "value": "Old"},
                        {"field_id": "title", "value": "New"},
                    ]
                }
            ],
            [],
        )
    ):
        await send(test_db, mock_user, "Tên Old hay New?", "conflict")
    after = await svc.get_state("intent-chat")
    assert after.slots["title"].value == "Old" and after.issues[-1].code == "CONFLICTING_CANDIDATES"


async def test_synthetic_trace_links_understanding_validation_and_committed_state(
    test_db, mock_user, monkeypatch
):
    from app.features.project_drafts.diagnostics import synthetic_evidence

    await seed(test_db, mock_user, monkeypatch)
    evidence = []
    with synthetic_evidence(
        case_id="intent-unit",
        case_run_id="intent-unit-once",
        sink=evidence.append,
        synthetic_data=True,
    ):
        with draft_agent.override(
            model=model([{"facts": [{"field_id": "period", "value": "FIXED"}]}], [])
        ):
            result = await send(test_db, mock_user, "trọn gọi nhé", "trace")
    events = {e["event"]: e for e in evidence}
    assert {"uc5_v2.understanding", "uc5_v2.validation", "uc5_v2.committed"} <= events.keys()
    assert len({e["run_id"] for e in evidence}) == 1
    assert all(
        e["run_id"] == e["correlation_id"] and e["case_id"] == "intent-unit" for e in evidence
    )
    assert events["uc5_v2.committed"]["payload"]["state"]["slots"]["period"]["value"] == "FIXED"
    receipt = await test_db.scalar(
        select(ProjectDraftTurnReceipt).where(
            ProjectDraftTurnReceipt.message_id == result.message_id
        )
    )
    assert receipt.outcome_metadata["understanding_contract_version"] == 3


@pytest.mark.parametrize(
    "evidence", [None, "trọn gói do model sửa lỗi gõ, không có trong câu hiện tại"]
)
async def test_legacy_normalized_value_is_not_authorized_by_quote_equality(
    test_db, mock_user, monkeypatch, evidence
):
    svc = await seed(test_db, mock_user, monkeypatch)
    fact = {"field_id": "period", "normalized_value": "FIXED", "quote": evidence}
    with draft_agent.override(model=model([{"facts": [fact]}], [])):
        await send(test_db, mock_user, "trọn gọi dự án nhé", "normalized")
    assert (await svc.get_state("intent-chat")).slots["period"].value == "FIXED"
