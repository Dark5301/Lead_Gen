"""
Did the research agent find what a person knows? (LG-020)

Compares recorded research with a sheet of answers filled in by hand. Pure apart
from reading that sheet: no model, no network, no database.
"""

import re
import tomllib
from collections import Counter
from collections.abc import Collection
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from leadgen.domain.research import RESEARCH_PIECES, PieceState, ResearchPiece
from leadgen.domain.research_schemas import ResearchedPiece
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.eval_agent_snapshot import AgentSnapshot
from leadgen.utils.domains import normalize_domain
from leadgen.utils.text import normalize_for_match

type Match = Literal[
    "matching",
    "not_matching",
    "missed",
    "wrongly_claimed",
    "rightly_not_found",
]

# "not_matching" is no mistake yet: a person has to read what was found.
MATCHES: Final[tuple[Match, ...]] = (
    "matching",
    "not_matching",
    "missed",
    "wrongly_claimed",
    "rightly_not_found",
)
_TO_READ: Final[frozenset[Match]] = frozenset({"not_matching", "wrongly_claimed"})


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


Phrase = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=200)
]


class PieceAnswer(_Model):
    answer: Literal["present", "absent"]
    # Any one of these in the claim or the quote counts as found.
    accepted: list[Phrase] = Field(default_factory=list, max_length=20)
    source: Annotated[str, Field(min_length=5, max_length=500)]
    note: Annotated[str, Field(min_length=5, max_length=500)]

    @model_validator(mode="after")
    def phrases_fit_the_answer(self) -> Self:
        if self.answer == "present" and not self.accepted:
            raise ValueError("present needs at least one accepted phrase")
        if self.answer == "absent" and self.accepted:
            raise ValueError("absent has no accepted phrases")
        return self


class CompanyAnswers(_Model):
    domain: NormalizedDomain
    # A piece that is left out is not compared.
    pieces: Annotated[dict[ResearchPiece, PieceAnswer], Field(min_length=1)]

    @field_validator("domain", mode="before")
    @classmethod
    def normalize(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = normalize_domain(value)
        if normalized is None:
            raise ValueError("domain is not valid")
        return normalized


class AnswerSheet(_Model):
    schema_version: Literal[1]
    companies: list[CompanyAnswers] = Field(
        validation_alias="company", default_factory=list
    )

    @model_validator(mode="after")
    def unique_domains(self) -> Self:
        counts = Counter(c.domain for c in self.companies)
        twice = [domain for domain, count in counts.items() if count > 1]
        if twice:
            raise ValueError("duplicate domain " + ", ".join(twice))
        return self

    def unknown(self, labelled: Collection[NormalizedDomain]) -> list[NormalizedDomain]:
        """The companies that are not in the labels file."""
        return [c.domain for c in self.companies if c.domain not in labelled]


def load_answer_sheet(path: Path) -> AnswerSheet:
    """Parse and validate an answer sheet. Raises ValueError or tomllib errors."""
    with path.open("rb") as handle:
        raw = tomllib.load(handle)
    return AnswerSheet.model_validate(raw)


class FoundClaim(_Model):
    claim: str
    url: str


class PieceComparison(_Model):
    domain: NormalizedDomain
    piece: ResearchPiece
    match: Match
    state: PieceState
    # What was found, where a person has to read it.
    found: tuple[FoundClaim, ...] = ()


class SkippedCompany(_Model):
    domain: NormalizedDomain
    # "not recorded", or why there was no research, such as SiteRefused.
    reason: str


class ResearchComparison(_Model):
    companies: int
    by_piece: dict[ResearchPiece, dict[Match, int]]
    pieces: tuple[PieceComparison, ...]
    skipped: tuple[SkippedCompany, ...]


def _says(text: str, phrase: str) -> bool:
    """Whether ``text`` holds ``phrase`` as whole words: "P21" is not in "XP210"."""
    wanted = re.escape(normalize_for_match(phrase))
    return re.search(rf"(?<!\w){wanted}(?!\w)", normalize_for_match(text)) is not None


def _match(answer: PieceAnswer, found: ResearchedPiece) -> Match:
    if found.state == "not_found":
        return "missed" if answer.answer == "present" else "rightly_not_found"
    if answer.answer == "absent":
        return "wrongly_claimed"
    texts = [text for fact in found.facts for text in (fact.claim, fact.quote)]
    if any(_says(text, phrase) for text in texts for phrase in answer.accepted):
        return "matching"
    return "not_matching"


def compare_research(sheet: AnswerSheet, snapshot: AgentSnapshot) -> ResearchComparison:
    recorded = {c.domain: c for c in snapshot.companies}
    pieces: list[PieceComparison] = []
    skipped: list[SkippedCompany] = []
    for answers in sheet.companies:
        company = recorded.get(answers.domain)
        if company is None or company.record is None:
            reason = "not recorded"
            if company is not None:
                ended = company.failure or company.error
                reason = "no research" if ended is None else ended.error_type
            skipped.append(SkippedCompany(domain=answers.domain, reason=reason))
            continue
        for piece in RESEARCH_PIECES:
            answer = answers.pieces.get(piece)
            if answer is None:
                continue
            found = company.record.pieces[piece]
            match = _match(answer, found)
            pieces.append(
                PieceComparison(
                    domain=answers.domain,
                    piece=piece,
                    match=match,
                    state=found.state,
                    found=tuple(
                        FoundClaim(claim=fact.claim, url=str(fact.url))
                        for fact in found.facts
                        if match in _TO_READ
                    ),
                )
            )
    counts = Counter((p.piece, p.match) for p in pieces)
    return ResearchComparison(
        companies=len(sheet.companies) - len(skipped),
        by_piece={
            piece: {match: counts[piece, match] for match in MATCHES}
            for piece in RESEARCH_PIECES
        },
        pieces=tuple(pieces),
        skipped=tuple(skipped),
    )


__all__ = [
    "MATCHES",
    "AnswerSheet",
    "CompanyAnswers",
    "FoundClaim",
    "Match",
    "PieceAnswer",
    "PieceComparison",
    "ResearchComparison",
    "SkippedCompany",
    "compare_research",
    "load_answer_sheet",
]
