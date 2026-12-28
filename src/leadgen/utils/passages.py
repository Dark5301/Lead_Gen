"""Find a checked quote in its page again, with the text around it (LG-020). Pure."""

from dataclasses import dataclass, field

from leadgen.utils.text import normalize_for_quote, quote_in_context


@dataclass(frozen=True, slots=True)
class Passage:
    before: str = field(repr=False)
    quote: str = field(repr=False)
    after: str = field(repr=False)

    def text(self) -> str:
        return f"{self.before}{self.quote}{self.after}".strip()


def _span(text: str, quote: str) -> tuple[int, int] | None:
    """
    Where the first copy of ``quote`` stands in ``text``.

    The comparison ignores case, spacing and emphasis, so a position in the compared
    text says nothing about the page. Halving finds the shortest beginning of the
    page that holds the quote, and then the shortest end of that.
    """
    if not quote_in_context(quote, normalize_for_quote(text)):
        return None
    low, high = 0, len(text)
    while low < high:
        middle = (low + high) // 2
        if quote_in_context(quote, normalize_for_quote(text[:middle])):
            high = middle
        else:
            low = middle + 1
    end = low
    low, high = 0, end
    while low < high:
        middle = (low + high + 1) // 2
        if quote_in_context(quote, normalize_for_quote(text[middle:end])):
            low = middle
        else:
            high = middle - 1
    return low, end


def find_passage(text: str, quote: str, *, side_chars: int) -> Passage | None:
    """The quote as the page writes it and up to ``side_chars`` on each side of it."""
    span = _span(text, quote)
    if span is None:
        return None
    start, end = span
    left = max(0, start - side_chars)
    # Whole words only: half a word could change what the passage says.
    while 0 < left < start and not text[left - 1].isspace():
        left += 1
    right = min(len(text), end + side_chars)
    while end < right < len(text) and not text[right].isspace():
        right -= 1
    return Passage(text[left:start], text[start:end], text[end:right])


__all__ = ["Passage", "find_passage"]
