"""What company research can look for and what it costs (LG-016). Pure: no I/O."""

import math
from typing import Final, Literal, get_args

type SearchDepth = Literal["basic", "advanced"]
type ExtractDepth = Literal["basic", "advanced"]
type PageType = Literal[
    "quote", "ordering", "credit", "careers", "contact", "about", "integration"
]

# In order of priority: the pages most likely to show manual work come first.
PAGE_TYPES: Final[tuple[PageType, ...]] = get_args(PageType.__value__)
# The types whose pages show how orders, quotes and accounts are handled.
FRICTION_PAGE_TYPES: Final[tuple[PageType, ...]] = PAGE_TYPES[:4]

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
    "FRICTION_PAGE_TYPES",
    "MAP_RESULTS_PER_CREDIT",
    "PAGE_TYPES",
    "ExtractDepth",
    "PageType",
    "SearchDepth",
    "extract_credits",
    "map_credits",
    "search_credits",
]
