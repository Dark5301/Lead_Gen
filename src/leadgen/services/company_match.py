"""
Is this outside page about the company we research? (LG-020) Pure: no I/O.

Many companies share a name, so a name alone proves nothing. The agent says what the
page shows; code checks that every detail stands on the page, compares it with the
company's own pages and decides.
"""

import re
from collections.abc import Collection, Iterable
from typing import Final, Literal

from leadgen.domain.research_schemas import CompanyCard, PageNote
from leadgen.domain.schemas import NormalizedDomain
from leadgen.utils.domains import domains_in_text
from leadgen.utils.person_names import name_words
from leadgen.utils.text import normalize_for_compliance, strip_legal_suffix

# "other": the page is about another company. "unproven": it may be this one.
type CompanyMatch = Literal["same", "other", "unproven"]

# With the name, this many of town, person and line of business are needed.
MIN_WEAK_MATCHES: Final[int] = 2

_NUMBER_RE: Final = re.compile(r"\+?\(?\d(?:[\s().\-/]{0,3}\d){7,14}(?!\d)")
_PHONE_DIGITS: Final[int] = 10

_STREET_WORDS: Final[dict[str, str]] = {
    "street": "st",
    "road": "rd",
    "avenue": "ave",
    "av": "ave",
    "drive": "dr",
    "boulevard": "blvd",
    "lane": "ln",
    "highway": "hwy",
    "parkway": "pkwy",
    "place": "pl",
    "court": "ct",
    "square": "sq",
    "terrace": "ter",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
}
# Say nothing about what a company deals in.
_COMMON_WORDS: Final[frozenset[str]] = frozenset(
    {
        "and",
        "for",
        "the",
        "with",
        "business",
        "company",
        "companies",
        "distribution",
        "distributor",
        "distributors",
        "equipment",
        "industrial",
        "industry",
        "manufacturer",
        "manufacturing",
        "part",
        "product",
        "products",
        "sales",
        "service",
        "services",
        "solution",
        "solutions",
        "store",
        "supplier",
        "suppliers",
        "supplies",
        "supply",
        "wholesale",
        "wholesaler",
    }
)
_LEADING_WORDS: Final[frozenset[str]] = frozenset({"the"})
_TRAILING_WORDS: Final[frozenset[str]] = frozenset({"co", "company", "inc", "llc"})


def words_of(text: str) -> str:
    """``text`` as lowercase words between single spaces, with one on each side."""
    return f" {normalize_for_compliance(text.replace('&', ' and '))} "


def on_page(detail: str, page_words: str) -> bool:
    words = words_of(detail)
    return bool(words.strip()) and words in page_words


# --- phones -----------------------------------------------------------------------


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _same_number(a: str, b: str) -> bool:
    """Digits only. "+61 2 9999 9999" and "(02) 9999 9999" are one number."""
    if min(len(a), len(b)) < _PHONE_DIGITS:
        return False
    if a[-_PHONE_DIGITS:] == b[-_PHONE_DIGITS:]:
        return True
    short, long = sorted((a, b), key=len)
    return (
        len(short) == _PHONE_DIGITS
        and short.startswith("0")
        and len(long) > len(short)
        and long.endswith(short[1:])
    )


def shows_phone(phones: Iterable[str], text: str) -> bool:
    """Whether one of ``phones`` is written in ``text``, in any layout."""
    wanted = [_digits(phone) for phone in phones]
    found = [_digits(match.group(0)) for match in _NUMBER_RE.finditer(text)]
    return any(_same_number(a, b) for a in wanted for b in found)


# --- streets, towns, names, lines of business ---------------------------------------


def _street_words(text: str) -> str:
    return " ".join(_STREET_WORDS.get(word, word) for word in words_of(text).split())


def shows_street(streets: Iterable[str], text: str) -> bool:
    page = f" {_street_words(text)} "
    for street in streets:
        words = _street_words(street)
        # Without a number it is a street, not an address.
        if len(words.split()) >= 2 and re.search(r"\d", words) and f" {words} " in page:
            return True
    return False


def _same_place(a: str, b: str) -> bool:
    """ "Toledo" is "Toledo, OH"; "Columbus, GA" is not "Columbus, OH"."""
    left, right = words_of(a), words_of(b)
    if not left.strip() or not right.strip():
        return False
    return left.startswith(right) or right.startswith(left)


def _is_card_town(note: PageNote, card: CompanyCard) -> bool:
    if note.town is None:
        return False
    if any(_same_place(note.town, town) for town in card.towns):
        return True
    # "Philly": the agent names the entry it means, and that entry must exist.
    return note.card_town is not None and any(
        words_of(note.card_town) == words_of(town) for town in card.towns
    )


def _name_words(name: str) -> tuple[str, ...]:
    words = words_of(strip_legal_suffix(name)).split()
    while words and words[0] in _LEADING_WORDS:
        words.pop(0)
    while words and words[-1] in _TRAILING_WORDS:
        words.pop()
    return tuple(words)


def same_company_name(a: str, b: str) -> bool:
    """
    The same name, or one that begins with all of the other ("Bartlett Bearing" and
    "Bartlett Bearing Philadelphia"). One word is too little to begin with.
    """
    short, long = sorted((_name_words(a), _name_words(b)), key=len)
    if not short:
        return False
    return short == long or (len(short) >= 2 and long[: len(short)] == short)


def _trade_words(text: str) -> set[str]:
    return {
        word.removesuffix("s")
        for word in words_of(text).split()
        if len(word) > 2 and word not in _COMMON_WORDS
    }


def same_business(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and bool(_trade_words(a) & _trade_words(b))


# --- the decision -----------------------------------------------------------------


def match_company(
    note: PageNote,
    card: CompanyCard,
    *,
    domain: NormalizedDomain,
    page_text: str,
    linked_domains: Collection[NormalizedDomain],
) -> CompanyMatch:
    """
    ``page_text`` is the whole page and ``linked_domains`` every site it links to.
    A detail in ``note`` that is not on the page counts as not noted.
    """
    page = words_of(page_text)
    town = note.town is not None and on_page(note.town, page)
    in_card_town = town and _is_card_town(note, card)

    if note.business == "different":
        return "other"
    if town and card.towns and not in_card_town:
        return "other"

    if domain in linked_domains or domain in domains_in_text(page_text):
        return "same"
    if shows_phone(card.phones, page_text):
        return "same"
    # Many towns have a Main Street, so one of the company's towns must be there too.
    if shows_street(card.streets, page_text) and (
        in_card_town or any(on_page(entry, page) for entry in card.towns)
    ):
        return "same"

    named = (
        note.name is not None
        and on_page(note.name, page)
        and any(same_company_name(note.name, name) for name in card.names)
    )
    if not named:
        return "unproven"
    people = {name_words(name) for name in card.people} - {()}
    weak = (
        in_card_town,
        any(on_page(p, page) and name_words(p) in people for p in note.people),
        note.business == "same"
        and note.line_of_business is not None
        and on_page(note.line_of_business, page)
        and same_business(note.line_of_business, card.line_of_business),
    )
    return "same" if sum(weak) >= MIN_WEAK_MATCHES else "unproven"


__all__ = [
    "CompanyMatch",
    "match_company",
    "on_page",
    "same_business",
    "same_company_name",
    "shows_phone",
    "shows_street",
    "words_of",
]
