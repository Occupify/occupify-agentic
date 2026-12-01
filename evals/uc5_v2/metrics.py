"""Exact fixture assertions; these checks do not assess a real model's language quality."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

MISSING = object()


def equivalent(expected: Any, actual: Any) -> bool:
    if actual is MISSING:
        return False
    if isinstance(expected, bool):
        return type(actual) is bool and expected == actual
    if isinstance(expected, (int, float, Decimal)):
        if isinstance(actual, bool) or not isinstance(actual, (int, float, Decimal)):
            return False
        return Decimal(str(expected)).is_finite() and Decimal(str(actual)) == Decimal(str(expected))
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and expected.keys() == actual.keys()
            and all(equivalent(v, actual[k]) for k, v in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(equivalent(a, b) for a, b in zip(expected, actual))
        )
    return type(expected) is type(actual) and expected == actual


@dataclass
class CheckResult:
    name: str
    expected: Any
    actual: Any
    passed: bool


@dataclass
class CaseResult:
    id: str
    name: str
    checks: list[CheckResult]
    error: str | None = None

    @property
    def passed(self) -> bool:
        return bool(self.checks) and self.error is None and all(c.passed for c in self.checks)


def grade_case(case: dict, actual: dict, *, error: str | None = None) -> CaseResult:
    expected = case.get("checks")
    if not isinstance(expected, dict) or not expected:
        return CaseResult(
            case.get("id", "invalid"), case.get("name", "Invalid"), [], "EMPTY_CHECKS"
        )
    if not isinstance(actual, dict):
        actual = {}
        error = error or "INVALID_OUTPUT"
    checks = [
        CheckResult(
            key, value, actual.get(key, MISSING), equivalent(value, actual.get(key, MISSING))
        )
        for key, value in expected.items()
    ]
    return CaseResult(case["id"], case["name"], checks, error)


def suite_exit_code(results: list[CaseResult]) -> int:
    return 0 if results and all(r.passed for r in results) else 1
