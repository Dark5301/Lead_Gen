"""
How big a company LeadGen looks for (LG-017).

The evaluation labels and the scoring share these numbers, so they cannot drift.
"""

from typing import Final, Literal

TARGET_MIN_EMPLOYEES: Final[int] = 20
TARGET_MAX_EMPLOYEES: Final[int] = 250

# More employees than this is too big.
MAX_EMPLOYEES: Final[int] = 500

# This many locations or more is too big.
TOO_BIG_LOCATIONS: Final[int] = 50

type SizeLabel = Literal["too_big", "larger_than_ideal", "in_range", "unknown"]


def is_too_big(employees: int | None, locations: int | None) -> bool:
    """
    Whether a stated size is over the limit.

    A stated headcount decides alone; locations count only without one, so 300
    employees in 60 locations is not too big.
    """
    if employees is not None:
        return employees > MAX_EMPLOYEES
    return locations is not None and locations >= TOO_BIG_LOCATIONS


def size_label(employees: int | None, locations: int | None) -> SizeLabel:
    """What the checked sizes of a v5 lead say. Older leads have no label at all."""
    if is_too_big(employees, locations):
        return "too_big"
    if employees is None:
        return "unknown"
    if employees > TARGET_MAX_EMPLOYEES:
        return "larger_than_ideal"
    return "in_range"


__all__ = [
    "MAX_EMPLOYEES",
    "TARGET_MAX_EMPLOYEES",
    "TARGET_MIN_EMPLOYEES",
    "TOO_BIG_LOCATIONS",
    "SizeLabel",
    "is_too_big",
    "size_label",
]
