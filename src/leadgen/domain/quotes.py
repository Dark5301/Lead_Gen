"""
Display cleaning of source quotes (LG-015 B3).

Pure functions with no leadgen imports, so domain.schemas can apply them when a
stored qualification is read.
"""

import re
from collections.abc import Sequence
from typing import Final

# Used only when a stored quote is shown, never on the grounding path: the
# agent, quote_in_context and decide_outcome see the quotes as stored.

DISPLAY_QUOTE_MIN_WORDS: Final[int] = 6
_HEADING_RE: Final = re.compile(r"^[ \t]*#+[ \t]*", re.MULTILINE)
# "*" and "`" anywhere; "_" only at a word edge, so snake_case survives.
_DISPLAY_MARKUP_RE: Final = re.compile(r"[*`]+|(?<!\w)_+|_+(?!\w)")
_LINE_MARKERS: Final[str] = "*_`"


def clean_quote_text(text: str) -> str:
    """Strip markdown markers and leading "#"s, then collapse whitespace."""
    text = _HEADING_RE.sub("", text)
    text = _DISPLAY_MARKUP_RE.sub("", text)
    return " ".join(text.split())


def _label_line(line: str) -> bool:
    """A heading, or a line that is emphasis from end to end ("**Title**")."""
    line = line.strip()
    if line.startswith("#"):
        return True
    opening = len(line) - len(line.lstrip(_LINE_MARKERS))
    closing = len(line) - len(line.rstrip(_LINE_MARKERS))
    if opening == 0 or opening != closing or 2 * opening >= len(line):
        return False
    marker = line[:opening]
    inner = line[opening:-closing]
    return line[-closing:] == marker[::-1] and marker not in inner


def is_label_only(text: str) -> bool:
    """True when every non-blank line is a heading or entirely emphasised."""
    lines = [line for line in text.splitlines() if line.strip()]
    return bool(lines) and all(_label_line(line) for line in lines)


def select_display_quotes(texts: Sequence[str]) -> list[tuple[int, str]]:
    """
    Choose the quotes worth showing, cleaned, with their original positions.

    A quote is dropped when it was only a heading or bold text, when fewer than
    DISPLAY_QUOTE_MIN_WORDS words remain after cleaning, or when it repeats an
    earlier one. If that drops every quote, the longest cleaned one is kept.
    """
    cleaned = [clean_quote_text(text) for text in texts]
    kept: list[tuple[int, str]] = []
    seen: set[str] = set()
    for index, (raw, text) in enumerate(zip(texts, cleaned, strict=True)):
        key = text.casefold()
        if (
            key in seen
            or is_label_only(raw)
            or len(text.split()) < DISPLAY_QUOTE_MIN_WORDS
        ):
            continue
        seen.add(key)
        kept.append((index, text))
    if kept or not any(cleaned):
        return kept
    longest = max(range(len(cleaned)), key=lambda i: len(cleaned[i]))
    return [(longest, cleaned[longest])]


__all__ = [
    "DISPLAY_QUOTE_MIN_WORDS",
    "clean_quote_text",
    "is_label_only",
    "select_display_quotes",
]
