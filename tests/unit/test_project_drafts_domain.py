from decimal import Decimal

import pytest
from pydantic import ValidationError


def workflow():
    from app.features.project_drafts.domain import DraftWorkflow
    from app.features.project_drafts.schemas import DraftState

    return DraftWorkflow(DraftState.new("draft", "session", "owner"))


def candidate(field, value=None, status="SET", raw=None):
    from app.features.project_drafts.schemas import FactCandidate

    return FactCandidate(field_id=field, value=value, status=status, raw_text=raw or str(value))


def apply(w, *candidates):
    w.apply(list(candidates), receipt_id="receipt", actor_id="owner")
    return w.state


def test_batch_preserves_previous_facts_and_negative_raw_source():
    w = workflow()
    apply(w, candidate("title", "Salon"), candidate("exclusions", "Không dùng React"))
    result = apply(w, candidate("goal", "Giảm trao đổi thủ công"))
    assert result.slots["title"].value == "Salon"
    assert result.slots["exclusions"].raw_text == "Không dùng React"
    assert result.slots["goal"].provenance == "USER_PROVIDED"
    assert result.slots["goal"].source.actor_id == "owner"
    assert result.stage == "COLLECTING"


def test_required_skip_rejected_optional_unknown_not_promoted():
    w = workflow()
    result = apply(w, candidate("title", status="SKIPPED"), candidate("audience", status="UNKNOWN"))
    assert result.slots["title"].status == "UNSET"
    assert result.issues[-1].code == "REQUIRED_CANNOT_SKIP"
    assert result.slots["audience"].status == "UNKNOWN"
    assert result.slots["audience"].value is None
    result = apply(w, candidate("exclusions", status="SKIPPED"))
    assert result.slots["exclusions"].status == "SKIPPED"
    assert result.stage == "COLLECTING"


@pytest.mark.parametrize(
    "field,bad,code",
    [
        ("title", " ", "INVALID_TEXT"),
        ("title", "😀" * 128, "INVALID_TEXT"),
        ("period", "DAILY", "INVALID_ENUM"),
        ("experience_level", "SENIOR", "INVALID_ENUM"),
        ("start_price", 1.25, "INVALID_PRICE"),
        ("start_price", "0", "INVALID_PRICE"),
        ("start_price", "-1", "INVALID_PRICE"),
        ("start_price", "1.001", "INVALID_PRICE"),
        ("start_price", "10000000000", "INVALID_PRICE"),
        ("start_price", "NaN", "INVALID_PRICE"),
    ],
)
def test_invalid_candidate_keeps_valid_value_and_raw_issue(field, bad, code):
    good = {"title": "A", "period": "FIXED", "experience_level": "ENTRY", "start_price": "100"}[
        field
    ]
    w = workflow()
    apply(w, candidate(field, good))
    previous = w.state.slots[field].model_copy(deep=True)
    result = apply(w, candidate(field, bad))
    assert result.slots[field] == previous
    assert result.issues[-1].code == code
    assert result.issues[-1].raw_text == str(bad)


def test_conflicting_duplicate_candidates_do_not_last_write_win():
    w = workflow()
    apply(w, candidate("title", "Original"))
    result = apply(
        w, candidate("title", "One"), candidate("title", "Two"), candidate("period", "FIXED")
    )
    assert result.slots["title"].value == "Original"
    assert result.slots["period"].value == "FIXED"
    assert result.issues[-1].code == "CONFLICTING_CANDIDATES"
    assert result.issues[-1].candidates == ["One", "Two"]


def test_exact_price_roundtrip_and_utf16_title_boundary():
    w = workflow()
    result = apply(
        w, candidate("start_price", "9999999999.99"), candidate("title", "😀" * 127 + "a")
    )
    assert result.slots["start_price"].value == Decimal("9999999999.99")
    from app.features.project_drafts.schemas import DraftState

    recovered = DraftState.model_validate_json(result.model_dump_json())
    assert recovered.slots["start_price"].value == Decimal("9999999999.99")


@pytest.mark.parametrize("field", ["due_date", "start_date", "end_date"])
def test_date_offset_preserves_raw_without_implicit_conversion(field):
    w = workflow()
    result = apply(w, candidate(field, "ngày mai +07", raw="ngày mai +07"))
    assert result.slots[field].status == "UNSET"
    assert result.issues[-1].code == "DATE_OFFSET_NEEDS_CLARIFICATION"
    assert result.issues[-1].raw_text == "ngày mai +07"
    assert result.stage == "COLLECTING"


def test_fact_input_cannot_grant_ai_acceptance_or_confirmation():
    from app.features.project_drafts.schemas import FactCandidate, Slot, SourceRef

    for extra in ({"stage": "CONFIRMED_DRAFT"}, {"provenance": "AI_SUGGESTED"}, {"accepted": True}):
        with pytest.raises(ValidationError):
            FactCandidate(field_id="title", value="A", raw_text="A", **extra)
    with pytest.raises(ValidationError):
        Slot(
            status="SET",
            value="A",
            raw_text="A",
            provenance="AI_SUGGESTED",
            source=SourceRef(receipt_id="r", actor_id="owner", recorded_revision=1),
        )


def test_ready_requires_current_description_but_optional_unknown_is_allowed():
    from app.features.project_drafts.domain import DraftWorkflow
    from app.features.project_drafts.schemas import DescriptionCandidate, DraftState

    w = workflow()
    apply(
        w,
        *(
            candidate(f, v)
            for f, v in {
                "title": "Salon",
                "period": "FIXED",
                "overview": "Booking",
                "goal": "Save time",
                "deliverables": "Website",
            }.items()
        ),
        candidate("audience", status="UNKNOWN"),
    )
    data = w.state.model_dump(mode="json")
    description = DescriptionCandidate(
        version=1,
        text="Booking website to save time.",
        input_revision=w.state.revision,
        input_hash=w.state.input_hash(),
        run_id="synthetic",
    )
    data.update(description_candidate=description.model_dump(mode="json"), stage="READY_FOR_REVIEW")
    ready = DraftState.model_validate(data)
    assert ready.ready and ready.slots["audience"].status == "UNKNOWN"
    edited = DraftWorkflow(ready)
    assert apply(edited, candidate("title", "Changed")).stage == "COLLECTING"
    assert edited.state.description_candidate is None
    assert ready.description_candidate == description
    data["description_candidate"]["input_hash"] = "0" * 64
    with pytest.raises(ValidationError):
        DraftState.model_validate(data)


@pytest.mark.parametrize("bad", [" ", "😀" * 2501])
def test_description_utf16_guard_is_a_data_contract_only(bad):
    from app.features.project_drafts.schemas import DescriptionCandidate

    with pytest.raises(ValidationError):
        DescriptionCandidate(version=1, text=bad, input_revision=1, input_hash="a" * 64, run_id="r")


def test_ai_suggestion_never_promotes_without_bound_acceptance():
    from app.features.project_drafts.schemas import DraftState

    data = workflow().state.model_dump(mode="json")
    data["suggestions"] = [
        {
            "suggestion_id": "s",
            "field_id": "title",
            "value": "Proposed",
            "raw_text": "Proposed",
            "input_revision": 1,
        }
    ]
    assert DraftState.model_validate(data).slots["title"].status == "UNSET"
    data["slots"]["title"] = {
        "status": "SET",
        "raw_text": "Proposed",
        "value": "Proposed",
        "provenance": "AI_SUGGESTED",
        "source": {"receipt_id": "accept", "actor_id": "owner", "recorded_revision": 1},
        "acceptance": {
            "suggestion_id": "s",
            "display_message_id": "display",
            "input_receipt_id": "accept",
            "owner_id": "owner",
            "session_id": "session",
            "input_revision": 1,
        },
    }
    with pytest.raises(ValidationError):
        DraftState.model_validate(data)


def test_persisted_slot_cannot_coerce_float_into_an_exact_price():
    from app.features.project_drafts.schemas import DraftState

    data = workflow().state.model_dump(mode="json")
    data["slots"]["start_price"] = {
        "status": "SET",
        "raw_text": "1.25",
        "value": 1.25,
        "provenance": "USER_PROVIDED",
        "source": {"receipt_id": "r", "actor_id": "owner", "recorded_revision": 1},
    }
    with pytest.raises(ValidationError):
        DraftState.model_validate(data)


def test_acceptance_contract_binds_source_receipt_and_displayed_suggestion():
    from app.features.project_drafts.schemas import DraftState

    data = workflow().state.model_dump(mode="json")
    data["revision"] = 2
    data["suggestions"] = [
        {
            "suggestion_id": "s",
            "field_id": "title",
            "value": "Salon",
            "raw_text": "Salon",
            "status": "ACCEPTED",
            "input_revision": 1,
            "display_message_id": "display",
        }
    ]
    data["slots"]["title"] = {
        "status": "SET",
        "raw_text": "A",
        "value": "Salon",
        "provenance": "AI_SUGGESTED",
        "source": {"receipt_id": "accept", "actor_id": "owner", "recorded_revision": 2},
        "acceptance": {
            "suggestion_id": "s",
            "display_message_id": "display",
            "input_receipt_id": "accept",
            "owner_id": "owner",
            "session_id": "session",
            "input_revision": 1,
        },
    }
    assert DraftState.model_validate(data).slots["title"].provenance == "AI_SUGGESTED"
    for field, bad in [
        ("input_receipt_id", "other"),
        ("owner_id", "foreign"),
        ("display_message_id", "other"),
        ("input_revision", 2),
    ]:
        altered = dict(data)
        altered["slots"] = dict(data["slots"])
        altered["slots"]["title"] = dict(data["slots"]["title"])
        altered["slots"]["title"]["acceptance"] = data["slots"]["title"]["acceptance"] | {
            field: bad
        }
        with pytest.raises(ValidationError):
            DraftState.model_validate(altered)


def test_required_facts_alone_cannot_mark_ready_or_confirmed():
    w = workflow()
    result = apply(
        w,
        *(
            candidate(field, value)
            for field, value in {
                "title": "Salon",
                "period": "FIXED",
                "overview": "Booking",
                "goal": "Save time",
                "deliverables": "Website",
            }.items()
        ),
    )
    assert result.missing_required == []
    assert not result.ready
    assert result.stage == "COLLECTING"
    from app.features.project_drafts.schemas import DraftState

    for stage in ("READY_FOR_REVIEW", "CONFIRMED_DRAFT"):
        data = result.model_dump(mode="json") | {"stage": stage}
        with pytest.raises(ValidationError):
            DraftState.model_validate(data)
