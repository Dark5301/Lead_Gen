"""
Cut whole pages down to what the model should read (LG-016). Pure: no I/O.

Menus and footers that repeat across a company's pages stay on the first of them
only. A page that is still too long keeps the passages around words that show how
orders, quotes and accounts are handled, and as much of its beginning as still
fits. Every place where something was left out carries a line with GAP_MARKER, so
no quote can join two passages that are not next to each other on the page.

The same input always gives the same output.
"""

import re
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Final

from leadgen.utils.text import GAP_MARKER, normalize_for_quote

# The marker in any spelling that grounding would read as ours.
_OWN_MARKER_RE: Final = re.compile(r"\[\s*(?:…|\.{3,})\s*\]")
# List and heading markers differ between Tavily's markdown and our own text.
_LINE_MARKER_RE: Final = re.compile(r"^(?:(?:[-+•>·]|#{1,6}|\d{1,3}[.)])\s+)+")

# "P.O. Box" is an address, not a purchase order.
_KEYWORD_RE: Final = re.compile(
    r"(?<![^\W_])(?:"
    r"quot(?:e|es|ation|ations)|rfqs?|fax(?:es|ed|ing)?|purchase[\s-]+orders?|"
    r"p\.\s?o\.(?!\s*box)|credit[\s-]+applications?|order[\s-]+desk|"
    r"inside[\s-]+sales|customer[\s-]+service|net[\s-]*30|terms|"
    r"minimum[\s-]+orders?|call[\s-]+for[\s-]+pricing|edi|punch[\s-]?outs?|"
    r"apis?|catalog(?:ue)?s?|line[\s-]+cards?|hiring|order[\s-]+entry"
    r")(?![^\W_])",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _Page:
    """Text without boilerplate, and the offsets where lines were removed."""

    text: str
    gaps: tuple[int, ...] = ()


def strip_gap_markers(text: str) -> str:
    """
    Turn a page's own "[…]" into a plain "…", so that GAP_MARKER only ever means
    a cut of ours. The ellipsis stays: the page itself left something out there.
    """
    while (cleaned := _OWN_MARKER_RE.sub("…", text)) != text:
        text = cleaned
    return text


def _line_key(line: str) -> str:
    """What makes two lines the same; "" for a line without any word."""
    key = _LINE_MARKER_RE.sub("", normalize_for_quote(line))
    return key if any(char.isalnum() for char in key) else ""


def _without_lines(text: str, seen: set[str]) -> _Page:
    """``text`` without the lines whose keys are in ``seen``."""
    kept: list[str] = []
    length = 0
    gaps: list[int] = []
    removing = False
    # Blank lines and rules after a removed line share the fate of what follows.
    wordless: list[str] = []

    def keep(lines: Iterable[str]) -> None:
        nonlocal length
        for line in lines:
            kept.append(line)
            length += len(line)

    for line in text.splitlines(keepends=True):
        key = _line_key(line)
        if not key:
            wordless.append(line)
            continue
        if key in seen:
            if not removing:
                keep(wordless)
                gaps.append(length)
            removing = True
        else:
            keep([*wordless, line])
            removing = False
        wordless.clear()
    if not removing:
        keep(wordless)
    return _Page("".join(kept), tuple(gaps))


def _drop_boilerplate(texts: Sequence[str], first_party: Sequence[bool]) -> list[_Page]:
    """Keep a line shared by the company's own pages on the first of them only."""
    seen: set[str] = set()
    pages: list[_Page] = []
    for text, own in zip(texts, first_party, strict=True):
        if not own:
            pages.append(_Page(text))
            continue
        pages.append(_without_lines(text, seen))
        seen.update(key for line in text.splitlines() if (key := _line_key(line)))
    return pages


def _snap_end(text: str, low: int, end: int, reach: int) -> int:
    """The last line break, else the last space, before ``end``; never below low."""
    if end >= len(text) or text[end].isspace():
        return min(end, len(text))
    line = text.rfind("\n", max(low, end - reach), end)
    if line != -1:
        return line
    for index in range(end - 1, low - 1, -1):
        if text[index].isspace():
            return index
    return end


def _snap_start(text: str, start: int, high: int, reach: int) -> int:
    """The first line start, else the first word start, from ``start`` on."""
    if start <= 0 or text[start - 1].isspace():
        return max(start, 0)
    line = text.find("\n", start, min(high, start + reach))
    if line != -1:
        return line + 1
    for index in range(start, high):
        if text[index].isspace():
            return index + 1
    return start


def _window(text: str, match: re.Match[str], window_chars: int) -> tuple[int, int]:
    centre = (match.start() + match.end()) // 2
    start = min(centre - window_chars // 2, match.start())
    end = max(centre + window_chars // 2, match.end())
    reach = window_chars // 6
    return (
        _snap_start(text, start, match.start(), reach),
        _snap_end(text, match.end(), end, reach),
    )


def _merge(
    text: str, spans: Sequence[tuple[int, int]], new: tuple[int, int]
) -> list[tuple[int, int]]:
    """``spans`` with ``new`` added; spans with only space between them are one."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted([*spans, new]):
        if merged and not text[merged[-1][1] : start].strip():
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _render(page: _Page, spans: Sequence[tuple[int, int]]) -> list[str]:
    """The kept passages in page order, with a marker at every cut."""
    parts: list[str] = []

    def cut() -> None:
        if not parts or parts[-1] != GAP_MARKER:
            parts.append(GAP_MARKER)

    position = 0
    for start, end in spans:
        if page.text[position:start].strip():
            cut()
        edges = [start, *(g for g in page.gaps if start <= g <= end), end]
        for number, (left, right) in enumerate(pairwise(edges)):
            if number:
                cut()
            if passage := page.text[left:right].strip():
                parts.append(passage)
        position = end
    if page.text[position:].strip():
        cut()
    return parts


def _size(parts: Sequence[str]) -> int:
    return len("\n".join(parts))


def _extend_head(
    page: _Page, spans: list[tuple[int, int]], *, reach: int, max_chars: int
) -> list[tuple[int, int]]:
    """``spans`` with the first one grown as far as ``max_chars`` allows."""
    text = page.text

    def grown(end: int) -> list[tuple[int, int]]:
        return _merge(text, spans, (0, end))

    def size(end: int) -> int:
        return _size(_render(page, grown(end)))

    # Close whole gaps first: reaching the next passage also saves a marker.
    while len(spans) > 1 and size(spans[1][0]) <= max_chars:
        spans = grown(spans[1][0])
    low = spans[0][1]
    high = spans[1][0] if len(spans) > 1 else len(text)
    # Up to the next passage, a longer head never makes the result shorter.
    end = low + bisect_right(range(low + 1, high), max_chars, key=size)
    return grown(_snap_end(text, low, end, reach))


def _trim_page(
    page: _Page, *, head_chars: int, window_chars: int, max_chars: int
) -> str:
    text = page.text
    if not text.strip():
        return ""
    if not page.gaps and len(text) <= max_chars:
        return text
    whole = _render(page, [(0, len(text))])
    if _size(whole) <= max_chars:
        return "\n".join(whole)

    reach = window_chars // 6
    spans = [(0, _snap_end(text, 1, head_chars, reach))]
    for match in _KEYWORD_RE.finditer(text):
        start, end = _window(text, match, window_chars)
        if spans[-1][0] <= start and end <= spans[-1][1]:
            continue
        wider = _merge(text, spans, (start, end))
        if _size(_render(page, wider)) > max_chars:
            break
        spans = wider
    spans = _extend_head(page, spans, reach=reach, max_chars=max_chars)
    parts = _render(page, spans)
    # Only a head full of cuts can still be too long.
    while len(parts) > 1 and _size(parts) > max_chars:
        parts = [*parts[: -2 if parts[-1] == GAP_MARKER else -1]]
        if parts and parts[-1] != GAP_MARKER:
            parts.append(GAP_MARKER)
    return "\n".join(parts)


def trim_pages(
    texts: Sequence[str],
    first_party: Sequence[bool],
    *,
    head_chars: int,
    window_chars: int,
    max_chars: int,
) -> list[str]:
    """
    Each page's text as the model should read it, at most ``max_chars`` long
    with the markers; "" for a page with nothing of its own left.

    ``first_party`` says which pages are the company's own; only those are
    compared for repeated lines, and the first of them keeps every line.
    """
    cleaned = [strip_gap_markers(text) for text in texts]
    return [
        _trim_page(
            page,
            head_chars=head_chars,
            window_chars=window_chars,
            max_chars=max_chars,
        )
        for page in _drop_boilerplate(cleaned, first_party)
    ]


__all__ = ["strip_gap_markers", "trim_pages"]
