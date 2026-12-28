"""
What the research agent looks for and which source is trusted (LG-020).

Pure: no I/O, no models of stored data. ``settle_piece`` is the trust table.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Final, Literal, get_args

from leadgen.utils.page_dates import PageDate

type ResearchMode = Literal["pages", "agent"]
type ResearchTrigger = Literal["run", "again"]
type ResearchPiece = Literal[
    "quoting_ordering",
    "online_ordering",
    "software",
    "staff_locations",
    "ownership",
    "hiring",
    "signs_of_change",
]
type PieceState = Literal["found_own_site", "found_outside", "conflicting", "not_found"]
type DomainResult = Literal["useful", "nothing_useful", "wrong_company", "unreadable"]
type StopReason = Literal[
    "settled",
    "finished",
    "no_credits",
    "turn_limit",
    "time",
    "refused_moves",
    "tavily_errors",
    "model_error",
    "interrupted",
]

RESEARCH_PIECES: Final[tuple[ResearchPiece, ...]] = get_args(ResearchPiece.__value__)
STOP_REASONS: Final[tuple[StopReason, ...]] = get_args(StopReason.__value__)
# The research did not end by itself: doing it again may find more.
CUT_SHORT_REASONS: Final[frozenset[StopReason]] = frozenset(
    {"time", "model_error", "tavily_errors", "interrupted"}
)

# The company's own site is the best source for how it sells and how big it is.
_OWN_SITE_PIECES: Final[frozenset[ResearchPiece]] = frozenset(
    {"quoting_ordering", "online_ordering", "staff_locations"}
)
# Older than this, a fact no longer settles its piece.
_SETTLES_FOR_MONTHS: Final[Mapping[ResearchPiece, int]] = MappingProxyType(
    {"hiring": 12, "signs_of_change": 24}
)
# Older than this, a software fact is kept and marked old.
SOFTWARE_OLD_MONTHS: Final[int] = 36

# Trust in one source about one piece, best first.
_FIRST: Final[int] = 2
_SECOND: Final[int] = 1
_LAST: Final[int] = 0


@dataclass(frozen=True, slots=True)
class TrustFact:
    """What the trust table needs to know about one accepted fact."""

    number: int
    own_site: bool
    date: PageDate | None = None
    # The page is on a site that copies company data (utils.source_list).
    weak: bool = False
    # Numbers of accepted facts of the same piece this one contradicts.
    contradicts: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class PieceVerdict:
    # None while the piece is still open.
    state: PieceState | None
    # The facts worth keeping: a fact that lost to a better source is not here.
    kept: tuple[int, ...]


def is_estimate(piece: ResearchPiece, *, own_site: bool) -> bool:
    """A number of people or sites from anywhere else is only an estimate."""
    return piece == "staff_locations" and not own_site


def is_old(piece: ResearchPiece, when: PageDate | None, today: date) -> bool:
    if when is None:
        return False
    months = (
        SOFTWARE_OLD_MONTHS if piece == "software" else _SETTLES_FOR_MONTHS.get(piece)
    )
    return months is not None and when.older_than_months(months, today)


def _tier(piece: ResearchPiece, fact: TrustFact) -> int:
    if piece in _OWN_SITE_PIECES:
        return _FIRST if fact.own_site else _SECOND
    if piece == "software":
        if fact.own_site:
            return _SECOND
        return _FIRST if fact.date is not None and not fact.weak else _LAST
    # The newest dated source, wherever it is.
    return _FIRST if fact.date is not None else _SECOND


def _beats(piece: ResearchPiece, a: TrustFact, b: TrustFact) -> bool:
    """Whether the table settles a contradiction between two facts for ``a``."""
    if a.date is None and b.date is not None:
        # An undated page never beats a dated one, whatever the table says.
        return False
    tier_a, tier_b = _tier(piece, a), _tier(piece, b)
    if tier_a != tier_b:
        return tier_a > tier_b
    if piece in _OWN_SITE_PIECES or a.date is None or b.date is None:
        return False
    return a.date.newer_than(b.date)


def can_settle(piece: ResearchPiece, fact: TrustFact, today: date) -> bool:
    """Whether this fact alone answers its piece."""
    if piece == "ownership" and fact.weak:
        return False
    if piece in _SETTLES_FOR_MONTHS:
        if fact.date is None:
            # Nothing shows that it is recent. A company's own careers page is
            # taken as current; a copy of a job ad or an old headline is not.
            return piece == "hiring" and fact.own_site
        return not is_old(piece, fact.date, today)
    return True


def settle_piece(
    piece: ResearchPiece,
    facts: Sequence[TrustFact],
    *,
    today: date,
    closed: bool,
) -> PieceVerdict:
    """
    The state of one piece. ``closed`` says that nobody will look any further: the
    agent gave up, code closed the piece, or the research has ended.
    """
    by_number = {f.number: f for f in facts}
    pairs = {
        (min(f.number, other), max(f.number, other))
        for f in facts
        for other in f.contradicts
        if other in by_number and other != f.number
    }
    beaten: set[int] = set()
    open_conflict: list[tuple[int, int]] = []
    for low, high in sorted(pairs):
        a, b = by_number[low], by_number[high]
        if _beats(piece, a, b):
            beaten.add(high)
        elif _beats(piece, b, a):
            beaten.add(low)
        else:
            open_conflict.append((low, high))

    kept = [f for f in facts if f.number not in beaten]
    numbers = tuple(f.number for f in kept)
    if any(not beaten & {low, high} for low, high in open_conflict):
        return PieceVerdict("conflicting", numbers)
    settling = [f for f in kept if can_settle(piece, f, today)]
    if settling:
        own = any(f.own_site for f in settling)
        return PieceVerdict("found_own_site" if own else "found_outside", numbers)
    return PieceVerdict("not_found" if closed else None, numbers)


__all__ = [
    "CUT_SHORT_REASONS",
    "RESEARCH_PIECES",
    "SOFTWARE_OLD_MONTHS",
    "STOP_REASONS",
    "DomainResult",
    "PieceState",
    "PieceVerdict",
    "ResearchMode",
    "ResearchPiece",
    "ResearchTrigger",
    "StopReason",
    "TrustFact",
    "can_settle",
    "is_estimate",
    "is_old",
    "settle_piece",
]
