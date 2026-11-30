from copy import deepcopy

from evals.uc5_v2.metrics import grade_case, suite_exit_code


def test_wrong_price_type_or_state_and_missing_output_fail():
    case = {
        "id": "negative",
        "name": "Known bad actual",
        "checks": {"price": 10000000, "stage": "CONFIRMED_DRAFT"},
    }
    good = {"price": 10000000, "stage": "CONFIRMED_DRAFT"}
    assert grade_case(case, good).passed
    for bad in [
        {"price": "10000000", "stage": "CONFIRMED_DRAFT"},
        {"price": 1000000, "stage": "CONFIRMED_DRAFT"},
        {"price": 10000000, "stage": "COLLECTING"},
        {},
        None,
        [],
    ]:
        result = grade_case(case, bad)
        assert not result.passed and suite_exit_code([result]) == 1
    assert suite_exit_code([grade_case(case, good)]) == 0


def test_exception_cannot_pass_even_when_all_checks_match():
    case = {"id": "exception", "name": "Fails late", "checks": {"ok": True}}
    result = grade_case(case, {"ok": True}, error="RuntimeError")
    assert not result.passed and suite_exit_code([result]) == 1


def test_expected_is_not_mutated_and_boolean_is_not_a_price():
    case = {"id": "strict", "name": "Expected is fixed", "checks": {"body": {"startPrice": 1}}}
    before = deepcopy(case)
    assert not grade_case(case, {"body": {"startPrice": True}}).passed
    assert case == before
