"""
Whether a page really states the company size the model reported (LG-017). Pure.

A size that fails counts as "not stated". It is never a reason to ask the model
again: this runs after the agent has finished.
"""

import re
from typing import Final

from leadgen.utils.text import normalize_for_quote, quote_in_context

# No company has this many employees or locations; it is some other number.
MAX_COUNT: Final[int] = 10_000_000

# A whole number, "1,377" or "1377": not part of a longer number or word, and not a
# price or a percentage.
_WHOLE_NUMBER_RE: Final = re.compile(
    r"(?<![\w$£€])(?<!\d[.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?![\w%])(?![.,]\d)"
)
# A place between two characters of one number: "1|200", "1|,200", "1,|200".
_SPLIT_NUMBER_RE: Final = re.compile(r"(?<=\d)(?=[.,]?\d)|(?<=\d[.,])(?=\d)")


def _states_count(count: int, text: str) -> bool:
    return any(
        number.group(0).replace(",", "").lstrip("0") == str(count)
        for number in _WHOLE_NUMBER_RE.finditer(text)
    )


def _is_whole_somewhere(quote: str, page: str) -> bool:
    """Whether the quote is on the page once without cutting a number in two."""
    start = page.find(quote)
    while start != -1:
        if not any(
            _SPLIT_NUMBER_RE.match(page, edge) for edge in (start, start + len(quote))
        ):
            return True
        start = page.find(quote, start + 1)
    return False


def is_stated(count: int, text: str, normalized_page: str) -> bool:
    """
    Whether ``text`` is on the page and says ``count`` in digits.

    ``normalized_page`` went through ``normalize_for_quote``. "200 employees" is not
    stated by a page whose only such words are "1,200 employees".
    """
    if not 1 <= count <= MAX_COUNT or not quote_in_context(text, normalized_page):
        return False
    quote = normalize_for_quote(text)
    return _states_count(count, quote) and _is_whole_somewhere(quote, normalized_page)


__all__ = ["MAX_COUNT", "is_stated"]
