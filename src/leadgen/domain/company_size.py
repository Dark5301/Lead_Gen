"""
How big a company LeadGen looks for (LG-017).

The evaluation labels and the scoring share these numbers, so they cannot drift.
"""

from typing import Final

TARGET_MIN_EMPLOYEES: Final[int] = 20
TARGET_MAX_EMPLOYEES: Final[int] = 250

# More employees than this is too big.
MAX_EMPLOYEES: Final[int] = 500

# This many locations or more is too big.
TOO_BIG_LOCATIONS: Final[int] = 50

__all__ = [
    "MAX_EMPLOYEES",
    "TARGET_MAX_EMPLOYEES",
    "TARGET_MIN_EMPLOYEES",
    "TOO_BIG_LOCATIONS",
]
