"""What company research can look for and what it costs (LG-016). Pure: no I/O."""

import math
from typing import Final, Literal

type SearchDepth = Literal["basic", "advanced"]
type ExtractDepth = Literal["basic", "advanced"]

# Tavily credits. Map and Extract are billed in blocks, so a started block counts
# as a full one: the daily meter never under-counts.
_SEARCH_CREDITS: Final[dict[SearchDepth, int]] = {"basic": 1, "advanced": 2}
MAP_RESULTS_PER_CREDIT: Final[int] = 10
EXTRACTS_PER_CREDIT: Final[int] = 5


def search_credits(depth: SearchDepth) -> int:
    return _SEARCH_CREDITS[depth]


def map_credits(results: int) -> int:
    """Credits of a successful Map call that returned ``results`` URLs."""
    return math.ceil(results / MAP_RESULTS_PER_CREDIT)


def extract_credits(succeeded: int) -> int:
    """Credits of a basic Extract call with ``succeeded`` successful pages."""
    return math.ceil(succeeded / EXTRACTS_PER_CREDIT)


__all__ = [
    "EXTRACTS_PER_CREDIT",
    "MAP_RESULTS_PER_CREDIT",
    "ExtractDepth",
    "SearchDepth",
    "extract_credits",
    "map_credits",
    "search_credits",
]
