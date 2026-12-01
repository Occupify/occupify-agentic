"""Bounded UC5 date grammar and the Owner-approved Vietnamese business clock.

No model values, environment timezone, Core deployment assumptions or date export.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Ho_Chi_Minh")
DAY = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})"
TIME = r"\d{2}:\d{2}(?::\d{2})?"
STAMP = rf"{DAY}(?:(?:T|\s+(?:lúc\s+)?){TIME})?"
RANGE = re.compile(rf"(?:từ\s+)?(?P<start>{STAMP})\s*(?:[-–]|đến)\s*(?P<end>{STAMP})", re.I)
OFFSET = re.compile(
    r"(?:\+\d{2}(?::?\d{2})?\b|(?<!\d)-\d{2}(?::?\d{2})?\b|(?<=\d{2}:\d{2})-\d{2}(?::?\d{2})?\b|\dZ\b|\b(?:Z|UTC|GMT)\b)",
    re.I,
)


def canonical_date(field: str, value: str) -> str:
    """Persistence shape only; clock-based checks happen on mutations, not reads."""
    if not isinstance(value, str):
        raise ValueError("INVALID_DATE")
    if OFFSET.search(value):
        raise ValueError("DATE_OFFSET_NEEDS_CLARIFICATION")
    try:
        if field == "due_date":
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError("INVALID_DATE")
            return date.fromisoformat(value).isoformat()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", value):
            raise ValueError("DATE_TIME_REQUIRED")
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is not None:
            raise ValueError("DATE_OFFSET_NEEDS_CLARIFICATION")
        return parsed.isoformat(timespec="seconds")
    except ValueError as exc:
        if str(exc).startswith("DATE_"):
            raise
        raise ValueError("INVALID_DATE") from None


@dataclass(frozen=True)
class DateResolution:
    value: str | None = None
    day: str | None = None
    relation_days: int | None = None


class DatePolicy:
    def __init__(self, clock: Callable[[], datetime] | None = None):
        self.clock = clock or (lambda: datetime.now(UTC))

    def today(self) -> date:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("DATE_CLOCK_REQUIRES_AWARE_INSTANT")
        return now.astimezone(ZONE).date()

    def validate(self, field: str, value: str) -> str:
        value = canonical_date(field, value)
        if field == "due_date" and date.fromisoformat(value) < self.today():
            raise ValueError("DUE_DATE_IN_PAST")
        return value

    def resolve(self, field: str, quote: str, context: str = "") -> DateResolution:
        if OFFSET.search(quote) or OFFSET.search(context):
            raise ValueError("DATE_OFFSET_NEEDS_CLARIFICATION")
        if re.search(r"\b(?:khoảng|tầm|có thể|không|nếu|hoặc)\b", quote, re.I) or re.search(
            r"\b(?:nếu|hoặc)\b", context, re.I
        ):
            raise ValueError("DATE_AMBIGUOUS")
        text = quote.strip()
        relation = re.fullmatch(
            r"(\d{1,4})\s+ngày\s+sau\s+(?:ngày\s+)?(?:kết thúc(?:\s+dự án)?|end(?: date)?)",
            text,
            re.I,
        )
        if relation:
            if field != "due_date" or int(relation[1]) > 3650:
                raise ValueError("DATE_RELATION_UNSUPPORTED")
            return DateResolution(relation_days=int(relation[1]))
        span = RANGE.fullmatch(text)
        if span:
            if field not in {"start_date", "end_date"}:
                raise ValueError("DATE_AMBIGUOUS")
            text = span["start" if field == "start_date" else "end"]
        token = re.fullmatch(
            rf"(?:ngày\s+)?(?P<day>{DAY}|hôm nay|ngày mai)(?:(?:T|\s+(?:lúc\s+)?)(?P<time>{TIME}))?",
            text,
            re.I,
        )
        if not token:
            raise ValueError("DATE_FORMAT_UNSUPPORTED")
        day_text, time_text = token["day"].lower(), token["time"]
        try:
            if day_text in {"hôm nay", "ngày mai"}:
                day = self.today() + timedelta(days=day_text == "ngày mai")
            elif "/" in day_text:
                d, m, y = map(int, day_text.split("/"))
                day = date(y, m, d)
            else:
                day = date.fromisoformat(day_text)
            if field == "due_date":
                if time_text:
                    raise ValueError("DUE_DATE_TIME_UNSUPPORTED")
                return DateResolution(value=self.validate(field, day.isoformat()))
            if not time_text:
                return DateResolution(day=day.isoformat())
            local = datetime.fromisoformat(day.isoformat() + "T" + time_text)
            return DateResolution(value=self.validate(field, local.isoformat(timespec="seconds")))
        except ValueError as exc:
            if str(exc).startswith(("DATE_", "DUE_")):
                raise
            raise ValueError("INVALID_DATE") from None

    def due_after_end(self, anchor_day: str, days: int) -> str:
        try:
            value = (date.fromisoformat(anchor_day) + timedelta(days=days)).isoformat()
        except (ValueError, OverflowError):
            raise ValueError("INVALID_DATE_RELATION") from None
        return self.validate("due_date", value)
