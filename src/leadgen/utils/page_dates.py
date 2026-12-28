"""Dates as web pages write them (LG-020). Pure."""

import calendar
import re
from dataclasses import dataclass
from datetime import date
from typing import Final

_MONTHS: Final[dict[str, int]] = {
    name.lower(): number
    for names in (calendar.month_name, calendar.month_abbr)
    for number, name in enumerate(names)
    if name
} | {"sept": 9}
_MONTH: Final = (
    "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
)
_YEAR: Final = r"(?P<year>(?:19|20)\d{2})"
_DAY: Final = r"(?P<day>\d{1,2})(?:st|nd|rd|th)?"

_ISO_RE: Final = re.compile(
    rf"\b{_YEAR}-(?P<month>\d{{2}})(?:-(?P<day>\d{{2}}))?(?!\d)"
)
_MONTH_FIRST_RE: Final = re.compile(
    rf"\b{_MONTH}\s+{_DAY},?\s+{_YEAR}\b", re.IGNORECASE
)
_DAY_FIRST_RE: Final = re.compile(
    rf"\b{_DAY}\s+(?:of\s+)?{_MONTH},?\s+{_YEAR}\b", re.IGNORECASE
)
_MONTH_YEAR_RE: Final = re.compile(rf"\b{_MONTH},?\s+{_YEAR}\b", re.IGNORECASE)
_SLASHED_RE: Final = re.compile(rf"\b(?P<a>\d{{1,2}})[/.](?P<b>\d{{1,2}})[/.]{_YEAR}\b")
_YEAR_RE: Final = re.compile(rf"(?<!\d){_YEAR}(?!\d)")


@dataclass(frozen=True, slots=True)
class PageDate:
    """
    A date that may be only a month or a year: every day it could mean lies
    between ``first`` and ``last``.
    """

    first: date
    last: date

    def newer_than(self, other: PageDate) -> bool:
        """True only when no reading of the two dates could say otherwise."""
        return self.first > other.last

    def older_than_months(self, months: int, today: date) -> bool:
        """
        True when the date may be more than ``months`` months ago. A bare year is
        read as its first day: a fact that could be too old counts as too old.
        """
        total = today.year * 12 + today.month - 1 - months
        year, month = divmod(total, 12)
        last_day = calendar.monthrange(year, month + 1)[1]
        return self.first < date(year, month + 1, min(today.day, last_day))

    def iso(self) -> str:
        """``2024-03-05``, ``2024-03`` or ``2024``: only what is known."""
        if self.first == self.last:
            return self.first.isoformat()
        if (self.first.year, self.first.month) == (self.last.year, self.last.month):
            return f"{self.first:%Y-%m}"
        return f"{self.first:%Y}"


def _day(year: int, month: int, day: int) -> PageDate | None:
    try:
        exact = date(year, month, day)
    except ValueError:
        return None
    return PageDate(exact, exact)


def _month(year: int, month: int) -> PageDate | None:
    if not 1 <= month <= 12:
        return None
    return PageDate(
        date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    )


def _read(text: str) -> PageDate | None:
    if (m := _ISO_RE.search(text)) is not None:
        year, month = int(m["year"]), int(m["month"])
        return _day(year, month, int(m["day"])) if m["day"] else _month(year, month)
    for pattern in (_MONTH_FIRST_RE, _DAY_FIRST_RE):
        if (m := pattern.search(text)) is not None:
            return _day(int(m["year"]), _MONTHS[m["month"].lower()], int(m["day"]))
    if (m := _SLASHED_RE.search(text)) is not None:
        # 03/04/2026 is March or April, depending on the country.
        year, a, b = int(m["year"]), int(m["a"]), int(m["b"])
        readings = [d for d in (_day(year, a, b), _day(year, b, a)) if d is not None]
        if not readings:
            return None
        if len({d.first for d in readings}) == 1:
            return readings[0]
        return PageDate(date(year, 1, 1), date(year, 12, 31))
    if (m := _MONTH_YEAR_RE.search(text)) is not None:
        return _month(int(m["year"]), _MONTHS[m["month"].lower()])
    if (m := _YEAR_RE.search(text)) is not None:
        year = int(m["year"])
        return PageDate(date(year, 1, 1), date(year, 12, 31))
    return None


def parse_page_date(text: str, *, today: date) -> PageDate | None:
    """
    The date a page's own words name, or None. Words such as "3 days ago" name no
    date, and one that lies in the future is a mistake.
    """
    found = _read(text)
    return None if found is None or found.first > today else found


__all__ = ["PageDate", "parse_page_date"]
