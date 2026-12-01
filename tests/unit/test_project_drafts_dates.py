"""Date-policy boundary tests only; no eval harness or real model/network."""

from datetime import datetime

import pytest

from app.features.project_drafts.domain import DraftWorkflow
from app.features.project_drafts.schemas import DraftState, FactCandidate


def test_due_date_is_no_longer_blocked_after_owner_chose_vietnam_policy():
    workflow = DraftWorkflow(DraftState.new("draft", "session", "owner"))
    workflow.apply(
        [FactCandidate(field_id="due_date", value="2099-01-01", raw_text="1/1/2099")],
        receipt_id="date-receipt",
        actor_id="owner",
    )
    assert workflow.state.slots["due_date"].status == "SET"
    assert workflow.state.slots["due_date"].value == "2099-01-01"


def policy(instant="2026-11-28T17:30:00+00:00"):
    from app.features.project_drafts.dates import DatePolicy

    return DatePolicy(clock=lambda: datetime.fromisoformat(instant))


def turn(message, facts, state=None, instant="2026-11-28T17:30:00+00:00"):
    from app.features.project_drafts.conversation import plan_turn, render_reply
    from app.features.project_drafts.understanding import Understanding

    after, changes, presentation = plan_turn(
        state or DraftState.new("draft", "session", "owner"),
        message,
        Understanding.model_validate({"facts": facts}),
        "date-receipt",
        False,
        date_policy=policy(instant),
    )
    reply, _ = render_reply(after, changes, presentation, set())
    return after, reply


@pytest.mark.parametrize(
    "quote,want",
    [
        ("hôm nay", "2026-11-29"),
        ("ngày mai", "2026-11-30"),
        ("1/12/2026", "2026-12-01"),
        ("2027-01-01", "2027-01-01"),
    ],
)
def test_due_date_uses_vietnam_day_and_preserves_source(quote, want):
    state, _ = turn(quote, [{"field_id": "due_date", "quote": quote}])
    assert state.slots["due_date"].value == want
    assert state.slots["due_date"].raw_text == quote


@pytest.mark.parametrize(
    "quote,code",
    [
        ("28/11/2026", "DUE_DATE_IN_PAST"),
        ("29/2/2027", "INVALID_DATE"),
        ("01/02/27", "DATE_FORMAT_UNSUPPORTED"),
        ("2027-01-01T09:00+07:00", "DATE_OFFSET_NEEDS_CLARIFICATION"),
        ("khoảng 1/1/2027", "DATE_AMBIGUOUS"),
    ],
)
def test_invalid_ambiguous_offset_dates_keep_raw_and_do_not_set(quote, code):
    state, reply = turn(quote, [{"field_id": "due_date", "quote": quote}])
    assert state.slots["due_date"].status == "UNSET"
    assert state.issues[-1].code == code and state.issues[-1].raw_text == quote
    assert "DATE_POLICY_UNAVAILABLE" not in reply


def test_date_only_range_and_due_relation_preserve_partial_precision():
    quote = "1/1/2027 - 1/3/2027"
    message = "Dự án từ " + quote + ". Bàn giao 5 ngày sau ngày kết thúc dự án."
    state, reply = turn(
        message,
        [
            {"field_id": "start_date", "quote": quote},
            {"field_id": "end_date", "quote": quote},
            {"field_id": "due_date", "quote": "5 ngày sau ngày kết thúc dự án"},
        ],
    )
    assert state.slots["start_date"].status == "UNSET" and state.slots["start_date"].value is None
    assert state.slots["start_date"].pending_date.day == "2027-01-01"
    assert state.slots["end_date"].pending_date.day == "2027-03-01"
    assert state.slots["due_date"].value == "2027-03-06"
    assert state.slots["due_date"].date_relation.anchor_day == "2027-03-01"
    assert "chưa có giờ" in reply and "5 ngày sau" in reply
    updated, reply = turn(
        "2027-03-02T10:00", [{"field_id": "end_date", "quote": "2027-03-02T10:00"}], state
    )
    assert updated.slots["due_date"].value is None
    assert updated.slots["due_date"].pending_date.reason == "DATE_ANCHOR_CHANGED"
    assert "áp dụng lại" in reply


def test_local_datetime_order_and_due_after_end_are_independent():
    state, _ = turn(
        "1/1/2027 09:30; 1/3/2027 lúc 17:00; 6/3/2027",
        [
            {"field_id": "start_date", "quote": "1/1/2027 09:30"},
            {"field_id": "end_date", "quote": "1/3/2027 lúc 17:00"},
            {"field_id": "due_date", "quote": "6/3/2027"},
        ],
    )
    assert state.slots["start_date"].value == "2027-01-01T09:30:00"
    assert state.slots["end_date"].value == "2027-03-01T17:00:00"
    assert state.slots["due_date"].value == "2027-03-06"
    bad, _ = turn(
        "2026-12-31T09:00", [{"field_id": "end_date", "quote": "2026-12-31T09:00"}], state
    )
    assert bad.slots["end_date"] == state.slots["end_date"]
    assert bad.issues[-1].code == "END_BEFORE_START"
    past, _ = turn("1/1/2020 09:00", [{"field_id": "start_date", "quote": "1/1/2020 09:00"}])
    assert past.slots["start_date"].status == "SET"


def test_forged_model_date_and_hidden_offset_cannot_authorize_dates():
    state, _ = turn(
        "1/1/2027",
        [{"field_id": "due_date", "quote": "1/1/2027", "normalized_value": "2028-01-01"}],
    )
    assert state.slots["due_date"].status == "UNSET"
    assert state.issues[-1].code == "DATE_NORMALIZATION_MISMATCH"
    state, _ = turn("1/1/2027 09:00+07:00", [{"field_id": "start_date", "quote": "1/1/2027 09:00"}])
    assert state.slots["start_date"].status == "UNSET"
    assert state.issues[-1].code == "DATE_OFFSET_NEEDS_CLARIFICATION"


def test_missing_anchor_is_pending_and_dates_remain_optional():
    state, reply = turn(
        "5 ngày sau ngày kết thúc", [{"field_id": "due_date", "quote": "5 ngày sau ngày kết thúc"}]
    )
    assert state.slots["due_date"].status == "UNSET"
    assert state.slots["due_date"].pending_date.reason == "DATE_ANCHOR_REQUIRED"
    assert "ngày kết thúc" in reply
    untouched, _ = turn("Xin tư vấn", [])
    assert all(
        untouched.slots[f].pending_date is None for f in ("start_date", "end_date", "due_date")
    )


def test_reading_persisted_past_due_does_not_invalidate_old_session():
    state, _ = turn("29/11/2026", [{"field_id": "due_date", "quote": "29/11/2026"}])
    recovered = DraftState.model_validate_json(state.model_dump_json())
    assert recovered.slots["due_date"].value == "2026-11-29"


def test_clock_boundary_is_vietnam_midnight_not_utc_midnight():
    before, _ = turn(
        "28/11/2026",
        [{"field_id": "due_date", "quote": "28/11/2026"}],
        instant="2026-11-28T16:59:59+00:00",
    )
    after, _ = turn(
        "28/11/2026",
        [{"field_id": "due_date", "quote": "28/11/2026"}],
        instant="2026-11-28T17:00:00+00:00",
    )
    assert before.slots["due_date"].status == "SET"
    assert after.slots["due_date"].status == "UNSET" and after.issues[-1].code == "DUE_DATE_IN_PAST"


def test_failed_due_candidate_cannot_leave_stale_relation_after_end_changes():
    initial, _ = turn(
        "1/3/2027; 5 ngày sau ngày kết thúc",
        [
            {"field_id": "end_date", "quote": "1/3/2027"},
            {"field_id": "due_date", "quote": "5 ngày sau ngày kết thúc"},
        ],
    )
    updated, reply = turn(
        "2/3/2027; 1/1/2020",
        [
            {"field_id": "end_date", "quote": "2/3/2027"},
            {"field_id": "due_date", "quote": "1/1/2020"},
        ],
        initial,
    )
    assert updated.slots["end_date"].pending_date.day == "2027-03-02"
    assert updated.slots["due_date"].status == "UNSET"
    assert updated.slots["due_date"].pending_date.reason == "DATE_ANCHOR_CHANGED"
    assert "áp dụng lại" in reply


def test_relation_waits_for_clarification_when_end_normalization_is_rejected():
    initial, _ = turn("1/3/2027", [{"field_id": "end_date", "quote": "1/3/2027"}])
    state, _ = turn(
        "2/3/2027; 5 ngày sau ngày kết thúc",
        [
            {"field_id": "end_date", "quote": "2/3/2027", "normalized_value": "2028-01-01"},
            {"field_id": "due_date", "quote": "5 ngày sau ngày kết thúc"},
        ],
        initial,
    )
    assert state.slots["end_date"].pending_date.day == "2027-03-02"
    assert state.slots["due_date"].status == "UNSET"
    assert state.slots["due_date"].pending_date.reason == "DATE_ANCHOR_REQUIRED"


@pytest.mark.parametrize("zone", ["UTC+07:00", "Z", "-05:00", "GMT", "-07"])
def test_offset_elsewhere_in_current_input_cannot_be_stripped_by_extraction(zone):
    state, _ = turn(
        "1/1/2027 09:00; giờ " + zone, [{"field_id": "start_date", "quote": "1/1/2027 09:00"}]
    )
    assert state.slots["start_date"].status == "UNSET"
    assert state.issues[-1].code == "DATE_OFFSET_NEEDS_CLARIFICATION"


def test_valid_leap_datetime_and_optional_unknown_skip_keep_their_meanings():
    state, _ = turn("29/2/2028 08:00", [{"field_id": "start_date", "quote": "29/2/2028 08:00"}])
    assert state.slots["start_date"].value == "2028-02-29T08:00:00"
    unknown, _ = turn(
        "Ngày bắt đầu chưa quyết định",
        [{"field_id": "start_date", "quote": "chưa quyết định", "status": "UNKNOWN"}],
        state,
    )
    assert (
        unknown.slots["start_date"].status == "UNKNOWN"
        and unknown.slots["start_date"].pending_date is None
    )
    skipped, _ = turn(
        "Bỏ qua ngày bắt đầu", [{"field_id": "start_date", "status": "SKIPPED"}], unknown
    )
    assert skipped.slots["start_date"].status == "SKIPPED"


def test_canonical_datetime_pair_updates_atomically_and_equal_is_allowed():
    state, _ = turn(
        "1/1/2027 08:00; 2/1/2027 09:00",
        [
            {"field_id": "start_date", "quote": "1/1/2027 08:00"},
            {"field_id": "end_date", "quote": "2/1/2027 09:00"},
        ],
    )
    updated, _ = turn(
        "1/2/2027 09:00; 2/2/2027 09:00",
        [
            {"field_id": "start_date", "quote": "1/2/2027 09:00"},
            {"field_id": "end_date", "quote": "2/2/2027 09:00"},
        ],
        state,
    )
    assert updated.slots["start_date"].value == "2027-02-01T09:00:00"
    assert updated.slots["end_date"].value == "2027-02-02T09:00:00"
    equal, _ = turn(
        "1/2/2027 09:00", [{"field_id": "end_date", "quote": "1/2/2027 09:00"}], updated
    )
    assert equal.slots["end_date"].value == equal.slots["start_date"].value


def test_model_invented_midnight_cannot_erase_verified_date_only_intent():
    state, reply = turn(
        "1/1/2027",
        [
            {
                "field_id": "start_date",
                "quote": "1/1/2027",
                "normalized_value": "2027-01-01T00:00:00",
            }
        ],
    )
    assert state.slots["start_date"].status == "UNSET" and state.slots["start_date"].value is None
    assert state.slots["start_date"].pending_date.day == "2027-01-01"
    assert state.issues[-1].code == "DATE_NORMALIZATION_MISMATCH"
    assert "chưa có giờ" in reply


def test_pending_and_skipped_dates_do_not_claim_the_turn_was_unchanged():
    state, reply = turn("1/1/2027", [{"field_id": "start_date", "quote": "1/1/2027"}])
    assert "được giữ nguyên trong lượt này" not in reply
    _, reply = turn("Bỏ qua ngày bắt đầu", [{"field_id": "start_date", "status": "SKIPPED"}], state)
    assert "bỏ qua" in reply.lower() and "Ngày bắt đầu" in reply
