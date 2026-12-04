import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final

from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import ContactRepository, sha256_hex
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.contacts import (
    ContactProvider,
    ContactSearchStatus,
    ContactSeniority,
    ContactVerificationStatus,
)
from leadgen.domain.errors import UpstreamError
from leadgen.domain.personas import PersonaSpec, match_title, persona_for
from leadgen.domain.schemas import (
    ContactCandidate,
    ContactList,
    ContactRead,
    NormalizedDomain,
    VerifiedContact,
)
from leadgen.services.deps import EmailVerifier, PipelineDeps
from leadgen.utils.domains import normalize_domain
from leadgen.utils.emails import (
    WEBMAIL_DOMAINS,
    email_matches_domain,
    is_role_inbox,
    normalize_email,
)

_STATUS_ORDER: Final[dict[ContactVerificationStatus, int]] = {
    ContactVerificationStatus.VALID: 0,
    ContactVerificationStatus.CATCH_ALL: 1,
    ContactVerificationStatus.UNKNOWN: 2,
    ContactVerificationStatus.UNVERIFIED: 3,
}


@dataclass(frozen=True, slots=True)
class ContactsOutcome:
    lead_id: uuid.UUID
    status: ContactSearchStatus | None
    skipped: bool
    saved_count: int


@dataclass(frozen=True, slots=True, repr=False)
class RankedCandidate:
    """A candidate that passed the filters, with its persona match and status."""

    candidate: ContactCandidate
    tier: int
    seniority: ContactSeniority
    status: ContactVerificationStatus = ContactVerificationStatus.UNVERIFIED
    verified_at: datetime | None = None

    def __repr__(self) -> str:
        return f"RankedCandidate(tier={self.tier}, status={self.status.value})"


def _base_key(item: RankedCandidate) -> tuple[int, int, int, str]:
    confidence = item.candidate.provider_confidence
    return (
        item.tier,
        1 if confidence is None else 0,
        -(confidence or 0),
        item.candidate.email,
    )


def _final_key(item: RankedCandidate) -> tuple[int, int, int, int, str]:
    return (_STATUS_ORDER[item.status], *_base_key(item))


def select_candidates(
    candidates: Sequence[ContactCandidate],
    *,
    domain: NormalizedDomain,
    persona: PersonaSpec,
    min_confidence: int,
    limit: int,
) -> list[RankedCandidate]:
    """
    Filter, de-duplicate by email, rank and cut the provider's candidates.

    Rank order: persona tier (low first), confidence (high first, unknown
    last), then email. Keeps at most ``limit`` candidates.
    """
    best: dict[str, RankedCandidate] = {}
    for candidate in candidates:
        email = normalize_email(candidate.email)
        if email is None:
            continue
        if not email_matches_domain(email, domain) or is_role_inbox(email):
            continue
        if normalize_domain(email.rpartition("@")[2]) in WEBMAIL_DOMAINS:
            continue
        if (candidate.provider_confidence or 0) < min_confidence:
            continue
        matched = match_title(candidate.title, persona)
        if matched is None:
            continue
        tier, rule = matched
        item = RankedCandidate(candidate=candidate, tier=tier, seniority=rule.seniority)
        current = best.get(email)
        if current is None or _base_key(item) < _base_key(current):
            best[email] = item
    return sorted(best.values(), key=_base_key)[:limit]


async def _verify_all(
    verifier: EmailVerifier,
    items: Sequence[RankedCandidate],
) -> list[RankedCandidate]:
    results = await asyncio.gather(
        *(verifier.verify(item.candidate.email) for item in items),
        return_exceptions=True,
    )
    now = datetime.now(UTC)
    verified: list[RankedCandidate] = []
    for item, result in zip(items, results, strict=True):
        if isinstance(result, ContactVerificationStatus):
            status = result
        elif isinstance(result, UpstreamError) and not result.retryable:
            status = ContactVerificationStatus.UNKNOWN
        else:
            raise result
        verified.append(replace(item, status=status, verified_at=now))
    return verified


async def verify_candidates(
    verifier: EmailVerifier | None,
    ranked: Sequence[RankedCandidate],
    *,
    top_n: int,
) -> list[RankedCandidate]:
    """
    Verify the first ``top_n`` candidates at the same time.

    A retryable provider error is re-raised. A terminal error on one
    candidate gives that candidate UNKNOWN. Candidates that are not verified
    stay UNVERIFIED with no verified_at. INVALID candidates are dropped and
    the rest are re-ranked: valid, catch_all, unknown, unverified.
    """
    head = list(ranked[:top_n]) if verifier is not None else []
    tail = list(ranked[len(head) :])
    checked = await _verify_all(verifier, head) if verifier is not None and head else []
    merged = [
        item
        for item in (*checked, *tail)
        if item.status is not ContactVerificationStatus.INVALID
    ]
    return sorted(merged, key=_final_key)


def _to_verified(item: RankedCandidate) -> VerifiedContact:
    candidate = item.candidate
    return VerifiedContact(
        full_name=candidate.full_name,
        title=candidate.title,
        seniority=item.seniority,
        persona_tier=item.tier,
        email=candidate.email,
        phone=candidate.phone,
        linkedin_url=candidate.linkedin_url,
        verification_status=item.status,
        source_provider=ContactProvider.HUNTER,
        provider_confidence=candidate.provider_confidence,
        verified_at=item.verified_at,
    )


def _skipped(lead_id: uuid.UUID) -> ContactsOutcome:
    return ContactsOutcome(lead_id=lead_id, status=None, skipped=True, saved_count=0)


async def enrich_contacts(deps: PipelineDeps, lead_id: uuid.UUID) -> ContactsOutcome:
    """
    Find, filter, verify and save the decision-makers of one qualified lead.

    The provider is only called outside of any database session.
    """
    enricher = deps.contact_enricher
    if enricher is None:
        return _skipped(lead_id)
    cfg = deps.settings.contacts

    async with session_scope(deps.session_factory) as session:
        claim = await ContactRepository(session).claim(lead_id)
    if claim is None:
        return _skipped(lead_id)

    persona = persona_for(claim.company_size)
    found = await enricher.find_candidates(claim.domain, persona=persona)
    ranked = select_candidates(
        found,
        domain=claim.domain,
        persona=persona,
        min_confidence=cfg.min_provider_confidence,
        limit=cfg.max_contacts_per_lead,
    )
    final = await verify_candidates(deps.email_verifier, ranked, top_n=cfg.verify_top_n)

    async with session_scope(deps.session_factory) as session:
        repo = ContactRepository(session)
        suppressed = await repo.suppressed_among(
            {sha256_hex(item.candidate.email) for item in final}
        )
        kept = [
            _to_verified(item)
            for item in final
            if sha256_hex(item.candidate.email) not in suppressed
        ]
        saved = await repo.complete(lead_id, kept)
    if not saved:
        return _skipped(lead_id)

    return ContactsOutcome(
        lead_id=lead_id,
        status=ContactSearchStatus.FOUND if kept else ContactSearchStatus.NONE_FOUND,
        skipped=False,
        saved_count=len(kept),
    )


async def list_contacts(deps: PipelineDeps, lead_id: uuid.UUID) -> ContactList | None:
    """Return a lead's saved contacts in rank order, or None if no such lead."""
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        if not leads:
            return None
        rows = await ContactRepository(session).list_for_lead(lead_id)
        return ContactList(
            lead_id=lead_id,
            contacts_status=leads[0].contacts_status,
            items=[ContactRead.model_validate(r) for r in rows],
        )


async def delete_contact(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    contact_id: uuid.UUID,
) -> bool:
    """Delete one contact and suppress its email. False if it doesn't exist."""
    async with session_scope(deps.session_factory) as session:
        repo = ContactRepository(session)
        digest = await repo.delete_contact(lead_id, contact_id)
        if digest is None:
            return False
        await repo.suppress(digest)
    return True


__all__ = [
    "ContactsOutcome",
    "RankedCandidate",
    "delete_contact",
    "enrich_contacts",
    "list_contacts",
    "select_candidates",
    "verify_candidates",
]
