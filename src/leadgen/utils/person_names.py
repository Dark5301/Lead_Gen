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

_BRACKETED: Final = re.compile(r"\([^)]*\)?|\[[^\]]*\]?")
# What follows is a role: "John Smith - Owner", "John Smith | Owner".
_ROLE: Final = re.compile(r"\s[-\u2013\u2014]\s|\|")
_TITLES: Final = re.compile(
    r"^(?:(?:mrs|mr|ms|miss|dr|prof|sir|rev)(?:[.\s]+|$))+", re.IGNORECASE
)
_SUFFIXES: Final = re.compile(
    r"(?:(?:^|[.\s]+)(?:j\.?r|s\.?r|i{2,3}|iv|esq|ph\.?\s?d|m\.?\s?d|p\.?\s?e"
    r"|c\.?\s?p\.?\s?a)\.?)+$",
    re.IGNORECASE,
)


def _flat(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace("\u2019", "'")


def _words(text: str) -> list[str]:
    return [word.casefold() for word in _WORD_RE.findall(_flat(text))]


def _full_name(name: str) -> tuple[str, ...]:
    words = tuple(word for word in _words(name) if len(word) > 1)
    return words if len(words) >= 2 else ()


def _bare(part: str) -> str:
    """Without the titles before a name and the suffixes after it."""
    return _SUFFIXES.sub("", _TITLES.sub("", part.strip()))


def name_words(name: str) -> tuple[str, ...]:
    """
    A full name without titles, suffixes, role and initials; empty when fewer than two
    words are left. "Dr. John A. Smith Jr., PE" and "Smith, John" are John Smith.
    """
    text = _ROLE.split(_BRACKETED.sub(" ", _flat(name)))[0]
    before, _, after = text.partition(",")
    name = _bare(before)
    if len(name.split()) == 1:
        # "Last, First", and perhaps a role after that.
        name = f"{_bare(after.partition(',')[0])} {name}"
    return _full_name(name)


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
        # Also as it was noted: a page may repeat it as "Smith, John".
        self._people |= {
            words
            for name in names
            for words in (name_words(name), _full_name(name))
            if words
        }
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
