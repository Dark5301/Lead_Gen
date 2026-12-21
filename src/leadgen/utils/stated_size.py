"""
The company size a text states in plain numbers (LG-017).

Finds the largest number written next to an employee word or a location word. It
is a check that does not depend on the model: a size it misses counts as "not
stated", so the patterns are strict about what is a count.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

# A whole number, "1,377" or "1377", with an optional plus sign. Not part of a
# price, a phone number, a decimal, a percentage or a longer word.
_NUMBER: Final[str] = (
    r"(?<![\w.,$£€#/-])"
    r"(?P<number>\d{1,3}(?:,\d{3})+|\d{1,6})(?P<plus>\+)?"
    r"(?![\w%]|[.,/:-]\d)"
)
# Up to three words between the number and its noun ("9,000 North American
# employees"), none of which makes the noun someone else's.
_BETWEEN: Final[str] = (
    r"(?:\s+(?!customers?\b|clients?\b|suppliers?\b|vendors?\b|and\b|or\b)"
    r"[a-z][a-z'-]*){0,3}\s+"
)
_EMPLOYEES: Final[str] = (
    r"(?:employees?|associates|team\s?members|teammates|staff|co-?workers)\b"
)
_LOCATIONS: Final[str] = (
    r"(?:locations|branches|stores|service\s+centers|"
    r"distribution\s+(?:centers|centres)|sales\s+offices)\b"
)
_GROUP_OF: Final[str] = (
    r"\b(?:staff|team|workforce)\s+of\s+"
    r"(?:(?:over|more\s+than|about|around|approximately|nearly|some)\s+)?"
)

_EMPLOYEE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(_NUMBER + _BETWEEN + _EMPLOYEES, re.IGNORECASE),
    re.compile(_GROUP_OF + _NUMBER, re.IGNORECASE),
)
_LOCATION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(_NUMBER + _BETWEEN + _LOCATIONS, re.IGNORECASE),
)

_YEARS: Final[range] = range(1900, 2100)
_POSTCODE_DIGITS: Final[int] = 5


@dataclass(frozen=True, slots=True)
class StatedSize:
    employees: int | None
    locations: int | None


def _count(match: re.Match[str]) -> int | None:
    """The number as a count, or None when it reads as a year or a postcode."""
    digits = match["number"]
    value = int(digits.replace(",", ""))
    bare = "," not in digits and match["plus"] is None
    # "since 1980 employees have", "Pleasant Prairie, WI 53158 Locations".
    if bare and (value in _YEARS or len(digits) == _POSTCODE_DIGITS):
        return None
    return value


def _largest(patterns: Iterable[re.Pattern[str]], texts: Iterable[str]) -> int | None:
    counts = (
        _count(match)
        for text in texts
        for pattern in patterns
        for match in pattern.finditer(text)
    )
    return max((c for c in counts if c is not None), default=None)


def stated_size(texts: Iterable[str]) -> StatedSize:
    """The largest employee and location counts written in any of ``texts``."""
    pages = tuple(texts)
    return StatedSize(
        employees=_largest(_EMPLOYEE_PATTERNS, pages),
        locations=_largest(_LOCATION_PATTERNS, pages),
    )


__all__ = ["StatedSize", "stated_size"]
