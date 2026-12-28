"""
Keep people's names out of stored research (LG-020). Pure.

Names belong in the contacts tables only, which are purged. Code can catch only the
names it was told about: those the research agent noted.
"""

import re
import unicodedata
from collections.abc import Iterable
from typing import Final
from urllib.parse import unquote

from leadgen.utils.text import strip_legal_suffix

NAME_MASK: Final = "[name]"

_WORD_RE: Final = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
_GAP: Final = r"[\W_]+"
# Between two words of a name there may be one initial: "John A. Smith".
_NAME_GAP: Final = rf"{_GAP}(?:[^\W\d_]{_GAP})?"


def _flat(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace("\u2019", "'")


def _words(text: str) -> list[str]:
    return [word.casefold() for word in _WORD_RE.findall(_flat(text))]


def name_words(name: str) -> tuple[str, ...]:
    """A full name without its initials; empty when fewer than two words are left."""
    words = tuple(word for word in _words(name) if len(word) > 1)
    return words if len(words) >= 2 else ()


def _pattern(names: Iterable[tuple[str, ...]], gap: str) -> str:
    longest_first = sorted(names, key=lambda words: (-len(words), words))
    return "|".join(gap.join(map(re.escape, words)) for words in longest_first)


class KnownNames:
    """
    The people seen so far. A name inside the company's own name, such as "John
    Dunlap Supply", is the company and not a person.
    """

    def __init__(self) -> None:
        self._people: set[tuple[str, ...]] = set()
        self._companies: set[tuple[str, ...]] = set()
        self._regex: re.Pattern[str] | None = None

    def add_people(self, names: Iterable[str]) -> None:
        self._people |= {words for name in names if (words := name_words(name))}
        self._regex = None

    def add_companies(self, names: Iterable[str]) -> None:
        self._companies |= {
            words
            for name in names
            if len(words := tuple(_words(strip_legal_suffix(name)))) >= 2
        }
        self._regex = None

    def _compiled(self) -> re.Pattern[str] | None:
        if not self._people:
            return None
        if self._regex is None:
            company = _pattern(self._companies, _GAP) or r"(?!)"
            person = _pattern(self._people, _NAME_GAP)
            self._regex = re.compile(
                rf"(?<![^\W_])(?:(?P<company>{company})|(?P<person>{person}))(?![^\W_])",
                re.IGNORECASE,
            )
        return self._regex

    def in_text(self, text: str) -> bool:
        regex = self._compiled()
        return regex is not None and any(
            match["person"] is not None for match in regex.finditer(_flat(text))
        )

    def in_url(self, url: str) -> bool:
        return self.in_text(unquote(url))

    def mask(self, text: str) -> str:
        """``text`` with every known name replaced. Unchanged when there is none."""
        regex = self._compiled()
        if regex is None or not self.in_text(text):
            return text
        return regex.sub(
            lambda m: NAME_MASK if m["person"] is not None else m.group(0), _flat(text)
        )


__all__ = ["NAME_MASK", "KnownNames", "name_words"]
