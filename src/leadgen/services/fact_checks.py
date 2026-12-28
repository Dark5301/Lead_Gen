"""
The checks a fact must pass before anything uses it (LG-020, ticket A5).

In this order: the quote stands on the page, no person is named, the page is about
this company. All in code; what is left goes to the fact check agent. A fact that
fails is dropped, and the research agent is told why.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Final

from leadgen.agents.fact_check import CheckItem
from leadgen.clients.tavily import SourceDocument
from leadgen.domain.company_research import ResearchPiece
from leadgen.domain.research_schemas import CompanyCard, FoundFact, PageNote
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.company_match import (
    CompanyMatch,
    match_company,
    on_page,
    words_of,
)
from leadgen.utils.page_dates import PageDate, parse_page_date
from leadgen.utils.passages import find_passage
from leadgen.utils.person_names import KnownNames
from leadgen.utils.text import normalize_for_quote, quote_in_context

# Shown to the fact check on each side of the quote: about 300 characters in all.
CHECK_SIDE_CHARS: Final[int] = 150
MAX_CARD_ENTRIES: Final[int] = 10

NO_PAGE: Final = "there is no document with that index"
NOT_ON_PAGE: Final = "the quote does not stand on the page in one unbroken passage"
NAMES_A_PERSON: Final = "the claim or the quote names a person; choose another sentence"
NO_NOTE: Final = "there is no page note that says which company the page is about"
OTHER_COMPANY: Final = "the page is about another company"
UNPROVEN_COMPANY: Final = "the page does not prove that it is about this company"
NOT_SUPPORTED: Final = "the quote does not fully prove the claim"


@dataclass(slots=True)
class ReadPage:
    """One page the agent has seen."""

    index: int
    # The whole page, for the company check.
    document: SourceDocument = field(repr=False)
    # Exactly what the agent saw; its quotes are checked against this.
    shown: str = field(repr=False)
    own_site: bool
    domain: NormalizedDomain
    weak_source: bool = False
    note: PageNote | None = field(default=None, repr=False)
    # A fact quoting this page was accepted.
    useful: bool = False
    # The normalized form of ``shown``, computed once.
    _normalized: str = field(default="", repr=False)

    def has_quote(self, quote: str) -> bool:
        if not self._normalized:
            self._normalized = normalize_for_quote(self.shown)
        return quote_in_context(quote, self._normalized)

    def add_note(self, note: PageNote) -> None:
        """The latest note counts, but "different" stays: a page cannot talk its
        way back in."""
        if self.note is None or self.note.business != "different":
            self.note = note


@dataclass(frozen=True, slots=True)
class CheckedFact:
    """A fact that passed the checks in code and still needs the fact check."""

    piece: ResearchPiece
    claim: str = field(repr=False)
    quote: str = field(repr=False)
    page: ReadPage = field(repr=False)
    date: PageDate | None
    contradicts: frozenset[int]

    def names_a_person(self, names: KnownNames) -> bool:
        return (
            names.in_text(self.claim)
            or names.in_text(self.quote)
            or names.in_url(str(self.page.document.url))
        )

    def item(self) -> CheckItem | None:
        passage = find_passage(self.page.shown, self.quote, side_chars=CHECK_SIDE_CHARS)
        if passage is None:
            return None
        return CheckItem(
            claim=self.claim,
            before=passage.before,
            quote=passage.quote,
            after=passage.after,
            date=None if self.date is None else self.date.iso(),
        )


def _match(
    page: ReadPage, card: CompanyCard, domain: NormalizedDomain
) -> CompanyMatch | None:
    """None when the agent did not say what the page is about."""
    if page.own_site:
        return "same"
    if page.note is None:
        return None
    return match_company(
        page.note,
        card,
        domain=domain,
        page_text=page.document.text,
        linked_domains=page.document.linked_domains,
    )


def is_other_company(
    page: ReadPage, card: CompanyCard, domain: NormalizedDomain
) -> bool:
    return _match(page, card, domain) == "other"


def _date_on_page(text: str | None, page: ReadPage, today: date) -> PageDate | None:
    """A date counts only when its words are on the page."""
    if text is None or not text.strip() or not page.has_quote(text):
        return None
    return parse_page_date(text, today=today)


def screen_fact(
    fact: FoundFact,
    pages: Mapping[int, ReadPage],
    card: CompanyCard,
    names: KnownNames,
    *,
    domain: NormalizedDomain,
    today: date,
) -> CheckedFact | str:
    """The fact, ready for the fact check, or the reason why it is dropped."""
    page = pages.get(fact.document_index)
    if page is None:
        return NO_PAGE
    if not page.has_quote(fact.quote):
        return NOT_ON_PAGE
    checked = CheckedFact(
        piece=fact.piece,
        claim=fact.claim,
        quote=fact.quote,
        page=page,
        date=_date_on_page(fact.page_date, page, today),
        contradicts=frozenset(fact.contradicts),
    )
    if checked.names_a_person(names):
        return NAMES_A_PERSON
    match _match(page, card, domain):
        case "same":
            return checked
        case "other":
            return OTHER_COMPANY
        case "unproven":
            return UNPROVEN_COMPANY
        case None:
            return NO_NOTE


# --- the company card ---------------------------------------------------------------


def _merged(
    known: Sequence[str], new: Iterable[str], own_words: Sequence[str]
) -> list[str]:
    """``known`` and every new entry that stands on one of the company's own pages."""
    entries = list(known)
    seen = {words_of(entry) for entry in entries}
    for entry in new:
        words = words_of(entry)
        if words in seen or not any(on_page(entry, page) for page in own_words):
            continue
        seen.add(words)
        entries.append(entry)
    return entries[:MAX_CARD_ENTRIES]


def grow_card(
    card: CompanyCard, found: CompanyCard, own_words: Sequence[str]
) -> CompanyCard:
    """
    The card with what one turn found. ``own_words`` are the company's own pages as
    ``words_of`` gives them: an entry that is on none of them is not kept.
    """
    business = card.line_of_business
    if business is None and found.line_of_business is not None:
        business_found = _merged([], [found.line_of_business], own_words)
        business = business_found[0] if business_found else None
    return CompanyCard(
        names=_merged(card.names, found.names, own_words),
        towns=_merged(card.towns, found.towns, own_words),
        phones=_merged(card.phones, found.phones, own_words),
        streets=_merged(card.streets, found.streets, own_words),
        line_of_business=business,
        people=_merged(card.people, found.people, own_words),
    )


__all__ = [
    "NAMES_A_PERSON",
    "NOT_ON_PAGE",
    "NOT_SUPPORTED",
    "NO_NOTE",
    "NO_PAGE",
    "OTHER_COMPANY",
    "UNPROVEN_COMPANY",
    "CheckedFact",
    "ReadPage",
    "grow_card",
    "is_other_company",
    "screen_fact",
]
