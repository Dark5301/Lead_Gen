"""
The shapes of company research (LG-020): what the two agents return, and the record
of one finished research as it is stored.
"""

from typing import Annotated, Final, Literal, Self

from pydantic import Field, StringConstraints, field_validator, model_validator

from leadgen.domain.company_research import (
    CUT_SHORT_REASONS,
    RESEARCH_PIECES,
    DomainResult,
    PieceState,
    ResearchPiece,
    StopReason,
)
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import (
    MAX_QUOTE_CHARS,
    InternalContract,
    LLMContract,
    ModelName,
    NormalizedDomain,
    PromptVersion,
    SourceUrl,
)

MAX_CLAIM_CHARS: Final[int] = 200
MAX_QUERY_CHARS: Final[int] = 200
MAX_PAGE_DATE_CHARS: Final[int] = 40
MAX_DETAIL_CHARS: Final[int] = 150
MAX_OPEN_LINKS: Final[int] = 5
MAX_FACTS_PER_TURN: Final[int] = 12
MAX_NOTES_PER_TURN: Final[int] = 10
MAX_CARD_ENTRIES: Final[int] = 10
MAX_VERDICTS: Final[int] = 200

Detail = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DETAIL_CHARS),
]
Claim = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_CLAIM_CHARS),
]
Quote = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUOTE_CHARS),
]
DocumentIndex = Annotated[int, Field(ge=0, le=999)]
Details = Annotated[list[Detail], Field(max_length=MAX_CARD_ENTRIES)]


# --- What the research agent returns each turn ---------------------------------


class CompanyCard(LLMContract):
    """Who the company is, from its own pages. In memory only: never stored."""

    names: Details = Field(
        default_factory=list, description="Company name first, then other names"
    )
    towns: Details = Field(default_factory=list)
    phones: Details = Field(default_factory=list)
    streets: Details = Field(
        default_factory=list, description="Street and number, without the town"
    )
    line_of_business: Annotated[
        Detail | None,
        Field(description="Copied from the page in a few words, for example bearings"),
    ] = None
    people: Details = Field(
        default_factory=list, description="Names of owners or managers"
    )


class PageNote(LLMContract):
    """The details one outside page shows about the business it is about."""

    document_index: DocumentIndex
    name: Detail | None = None
    town: Detail | None = None
    card_town: Annotated[
        Detail | None,
        Field(
            description="The card's town that this page's town means, as on the card"
        ),
    ] = None
    phone: Detail | None = None
    address: Detail | None = None
    website: Detail | None = None
    people: list[Detail] = Field(max_length=5, default_factory=list)
    line_of_business: Detail | None = None
    business: Literal["same", "different", "unclear"]


class FoundFact(LLMContract):
    piece: ResearchPiece
    claim: Claim
    quote: Annotated[Quote, Field(description="Copied exactly from the document")]
    document_index: DocumentIndex
    page_date: Annotated[
        Annotated[str, StringConstraints(max_length=MAX_PAGE_DATE_CHARS)] | None,
        Field(description="The page's own date, exactly as written there, or null"),
    ] = None
    contradicts: list[Annotated[int, Field(ge=1, le=999)]] = Field(
        max_length=10,
        default_factory=list,
        description="Numbers of accepted facts this one contradicts",
    )


class Move(LLMContract):
    """
    What to do next. One flat shape on purpose: not every provider accepts a tool
    schema that is a choice between several objects.
    """

    kind: Annotated[
        Literal["open", "search", "list_site", "finish"],
        Field(
            description="open needs links; search needs piece, words and depth; "
            "list_site and finish need nothing else"
        ),
    ]
    links: list[Annotated[int, Field(ge=1, le=999)]] = Field(
        max_length=MAX_OPEN_LINKS,
        default_factory=list,
        description="Numbers of listed links to open",
    )
    piece: ResearchPiece | None = None
    # Longer words are refused by the loop, which tells the agent why; the schema
    # only stops an absurd answer.
    words: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=1000),
        ]
        | None
    ) = None
    depth: SearchDepth | None = None

    @model_validator(mode="after")
    def has_what_its_kind_needs(self) -> Self:
        if self.kind == "open" and not self.links:
            raise ValueError("open needs at least one link number")
        if self.kind == "search" and None in (self.piece, self.words, self.depth):
            raise ValueError("search needs piece, words and depth")
        return self


class ResearchTurn(LLMContract):
    card: CompanyCard
    page_notes: list[PageNote] = Field(
        max_length=MAX_NOTES_PER_TURN, default_factory=list
    )
    facts: list[FoundFact] = Field(max_length=MAX_FACTS_PER_TURN, default_factory=list)
    not_found: list[ResearchPiece] = Field(
        max_length=len(RESEARCH_PIECES), default_factory=list
    )
    move: Move


# --- What the fact check agent returns -----------------------------------------


class FactVerdict(LLMContract):
    item: Annotated[int, Field(ge=1, le=999)]
    verdict: Literal["supported", "partly", "not_supported"]


class FactChecks(LLMContract):
    # No max_length: Gemini refuses maxItems 200 ("too many states for serving").
    verdicts: list[FactVerdict]

    @field_validator("verdicts")
    @classmethod
    def not_too_many(cls, value: list[FactVerdict]) -> list[FactVerdict]:
        if len(value) > MAX_VERDICTS:
            raise ValueError(f"at most {MAX_VERDICTS} verdicts")
        return value


# --- The record of one finished research ---------------------------------------


class ResearchFact(InternalContract):
    """A fact that passed every check. Never names a person."""

    claim: Claim
    quote: Quote
    url: SourceUrl
    own_site: bool
    # What the page says: 2024-03-05, 2024-03 or 2024.
    date: Annotated[str, Field(pattern=r"^\d{4}(-\d{2}){0,2}$")] | None
    estimate: bool
    old: bool


class ResearchedPiece(InternalContract):
    state: PieceState
    facts: Annotated[tuple[ResearchFact, ...], Field(strict=False)] = ()

    @model_validator(mode="after")
    def a_state_needs_its_facts(self) -> Self:
        least = {"not_found": 0, "conflicting": 2}.get(self.state, 1)
        if len(self.facts) < least:
            raise ValueError(f"{self.state} needs at least {least} facts")
        return self


class ResearchSearch(InternalContract):
    piece: ResearchPiece
    # Names of people are replaced by "[name]" before this is built.
    words: Annotated[str, StringConstraints(min_length=1, max_length=MAX_QUERY_CHARS)]
    depth: SearchDepth
    new_pages: Annotated[int, Field(ge=0)]


class OpenedDomain(InternalContract):
    domain: NormalizedDomain
    result: DomainResult


class TokenCount(InternalContract):
    """What one agent used in one research, on one model. Thinking is output."""

    model: ModelName
    input: Annotated[int, Field(ge=0)]
    output: Annotated[int, Field(ge=0)]


class ResearchTokens(InternalContract):
    research: TokenCount
    checks: TokenCount


class ResearchRecord(InternalContract):
    pieces: dict[ResearchPiece, ResearchedPiece]
    searches: Annotated[tuple[ResearchSearch, ...], Field(strict=False)] = ()
    domains: Annotated[tuple[OpenedDomain, ...], Field(strict=False)] = ()
    credits_used: Annotated[int, Field(ge=0)]
    credits_at_last_fact: Annotated[int, Field(ge=0)] | None
    stop_reason: StopReason
    model: ModelName
    prompt_version: PromptVersion
    tokens: ResearchTokens

    @field_validator("pieces")
    @classmethod
    def every_piece_has_a_state(
        cls, value: dict[ResearchPiece, ResearchedPiece]
    ) -> dict[ResearchPiece, ResearchedPiece]:
        if set(value) != set(RESEARCH_PIECES):
            raise ValueError("every research piece needs exactly one state")
        return value

    @property
    def cut_short(self) -> bool:
        return self.stop_reason in CUT_SHORT_REASONS


__all__ = [
    "MAX_CLAIM_CHARS",
    "MAX_FACTS_PER_TURN",
    "MAX_OPEN_LINKS",
    "MAX_QUERY_CHARS",
    "CompanyCard",
    "FactChecks",
    "FactVerdict",
    "FoundFact",
    "Move",
    "OpenedDomain",
    "PageNote",
    "ResearchFact",
    "ResearchRecord",
    "ResearchSearch",
    "ResearchTokens",
    "ResearchTurn",
    "ResearchedPiece",
    "TokenCount",
]
