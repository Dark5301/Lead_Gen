"""
Is this the same company as an older lead? (LG-017)

Two of three signals mark a lead: the same phone, the same name, or a link from
its own pages to the other lead's domain. A marked lead keeps its verdict; only its
paid contact search is not requested. Everything here is best effort: a failure is
logged by error type only and the lead goes on as a normal one.
"""

import logging
import re
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.clients.tavily import SourceDocument
from leadgen.db.repositories.duplicates import (
    PHONE_DIGITS,
    DuplicateCandidate,
    DuplicateRepository,
)
from leadgen.db.repositories.site_contacts import SiteContactRepository
from leadgen.domain.schemas import NormalizedDomain
from leadgen.domain.site_contacts import SiteContactItem
from leadgen.services.site_contacts import own_phones
from leadgen.utils.domains import domains_in_text, normalize_domain
from leadgen.utils.text import strip_legal_suffix

MIN_SIGNALS: Final[int] = 2
MIN_NAME_KEY_CHARS: Final[int] = 3

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, repr=False)
class DuplicateSignals:
    """What one lead can be recognized by. ``repr`` is off: phones are personal."""

    name: str | None
    numbers: frozenset[str]
    linked: frozenset[NormalizedDomain]
    # The rows other leads are compared with later.
    phones: tuple[SiteContactItem, ...]

    def __repr__(self) -> str:
        return "DuplicateSignals()"


def name_key(company_name: str) -> str | None:
    """The name without legal form, case and punctuation; None when too short."""
    name = strip_legal_suffix(company_name).casefold()
    key = "".join(c for c in name if c.isalnum())
    return key if len(key) >= MIN_NAME_KEY_CHARS else None


def _number(phone: str) -> str | None:
    digits = re.sub(r"\D", "", phone)
    return digits[-PHONE_DIGITS:] if len(digits) >= PHONE_DIGITS else None


def _signals(
    domain: NormalizedDomain,
    company_name: str,
    documents: Sequence[SourceDocument],
    linked: Collection[NormalizedDomain],
) -> DuplicateSignals:
    own = [d for d in documents if normalize_domain(str(d.url)) == domain]
    phones = tuple(own_phones(own, domain))
    found = frozenset(linked).union(*(domains_in_text(d.text) for d in own))
    numbers = (_number(item.value or "") for item in phones)
    return DuplicateSignals(
        name=name_key(company_name),
        numbers=frozenset(n for n in numbers if n is not None),
        linked=found - {domain},
        phones=phones,
    )


def find_signals(
    domain: NormalizedDomain,
    company_name: str,
    documents: Sequence[SourceDocument],
    linked: Collection[NormalizedDomain],
) -> DuplicateSignals | None:
    """
    The signals of a lead, before any transaction is open; None when that failed.

    ``linked`` are the domains its homepage links to.
    """
    try:
        return _signals(domain, company_name, documents, linked)
    except Exception as exc:
        _logger.warning("duplicate signals failed error_type=%s", type(exc).__name__)
        return None


def _shared(signals: DuplicateSignals, other: DuplicateCandidate) -> int:
    """How many of the three signals the two leads share."""
    same_name = signals.name is not None and signals.name == name_key(
        other.company_name
    )
    return other.same_phone + same_name + (other.domain in signals.linked)


def choose_original(
    signals: DuplicateSignals, candidates: Sequence[DuplicateCandidate]
) -> uuid.UUID | None:
    """
    The lead to point to: most signals, then the oldest, then its own original.

    A name alone is never enough, so every possible match shares a phone or is
    linked to; that is all ``candidates`` has to hold.
    """
    matches = [c for c in candidates if _shared(signals, c) >= MIN_SIGNALS]
    if not matches:
        return None
    best = min(matches, key=lambda c: (-_shared(signals, c), c.created_at, c.id))
    return best.duplicate_of or best.id


async def lock_duplicates(session: AsyncSession, lead_id: uuid.UUID) -> bool:
    """Take the lock of the duplicate check; False when that failed."""
    try:
        async with session.begin_nested():
            await DuplicateRepository(session).lock()
    except Exception as exc:
        _logger.warning(
            "duplicate check skipped lead_id=%s error_type=%s",
            lead_id,
            type(exc).__name__,
        )
        return False
    return True


async def mark_if_duplicate(
    session: AsyncSession, lead_id: uuid.UUID, signals: DuplicateSignals
) -> bool:
    """
    Mark the lead when it looks like an older one; the caller holds the lock.

    Runs in a savepoint: a failure undoes only this check, never the verdict that
    was saved before it.
    """
    if not signals.numbers and not signals.linked:
        return False
    try:
        async with session.begin_nested():
            repository = DuplicateRepository(session)
            original = choose_original(
                signals,
                await repository.candidates(
                    lead_id, numbers=signals.numbers, domains=signals.linked
                ),
            )
            if original is None:
                return False
            await repository.mark(lead_id, original)
    except Exception as exc:
        _logger.warning(
            "duplicate check skipped lead_id=%s error_type=%s",
            lead_id,
            type(exc).__name__,
        )
        return False
    _logger.info("possible duplicate lead_id=%s original=%s", lead_id, original)
    return True


async def save_phones(
    session: AsyncSession, lead_id: uuid.UUID, signals: DuplicateSignals
) -> None:
    """
    Save the lead's phones now, so the next lead to take the lock can see them.

    ``capture_site_contacts`` replaces them with the full list right after.
    """
    if not signals.phones:
        return
    try:
        async with session.begin_nested():
            await SiteContactRepository(session).replace(lead_id, signals.phones)
    except Exception as exc:
        _logger.warning(
            "site phones not saved lead_id=%s error_type=%s",
            lead_id,
            type(exc).__name__,
        )


__all__ = [
    "MIN_SIGNALS",
    "DuplicateSignals",
    "choose_original",
    "find_signals",
    "lock_duplicates",
    "mark_if_duplicate",
    "name_key",
    "save_phones",
]
