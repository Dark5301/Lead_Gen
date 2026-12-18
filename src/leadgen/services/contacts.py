import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final, Literal

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.db.engine import session_scope
from leadgen.db.repositories.contacts import (
    ContactRepository,
    OperatorRequestResult,
    sha256_hex,
)
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.site_contacts import SiteContactRepository
from leadgen.domain.contacts import (
    HUNTER_QUOTA_EXHAUSTED,
    ContactAccessAction,
    ContactAccessActor,
    ContactProvider,
    ContactSearchStatus,
    ContactSeniority,
    ContactVerificationStatus,
    hunter_search_credits,
)
from leadgen.domain.errors import UpstreamError
from leadgen.domain.personas import PersonaSpec, match_title, persona_for
from leadgen.domain.schemas import (
    ContactCandidate,
    ContactList,
    ContactRead,
    NormalizedDomain,
    SiteChannelRead,
    SitePersonRead,
    VerifiedContact,
    WebsiteContacts,
)
from leadgen.services.budget import BudgetGuard, Meter
from leadgen.services.deps import ContactEnricher, EmailVerifier, PipelineDeps
from leadgen.utils.domains import normalize_domain
from leadgen.utils.emails import (
    WEBMAIL_DOMAINS,
    email_matches_domain,
    is_role_inbox,
    normalize_email,
)

# One search per lead at a time. Outlives the task timeout (180 s) by 30 s.
CONTACTS_LOCK_TTL_S: Final[int] = 210
PURGE_BATCH_SIZE: Final[int] = 1000
ACCESS_EVENT_RETENTION_DAYS: Final[int] = 400

# Delete the lock only if it still holds our token.
_RELEASE_LOCK_LUA: Final[str] = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

type ContactRequestResult = OperatorRequestResult | Literal["disabled"]

_logger = logging.getLogger(__name__)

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
    deferred: bool = False


@dataclass(frozen=True, slots=True)
class PurgeOutcome:
    leads_purged: int
    contacts_deleted: int
    leads_reset: int
    events_deleted: int
    # Website contacts (LG-015 B4), purged on the same retention.
    site_contacts_deleted: int = 0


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


async def _halt_quietly(budget: BudgetGuard, meter: Meter) -> None:
    try:
        await budget.halt(meter)
    except RedisError as exc:
        _logger.warning(
            "failed to halt budget meter=%s error_type=%s", meter, type(exc).__name__
        )


async def _verify_all(
    verifier: EmailVerifier,
    items: Sequence[RankedCandidate],
    budget: BudgetGuard | None,
) -> list[RankedCandidate]:
    results = await asyncio.gather(
        *(verifier.verify(item.candidate.email) for item in items),
        return_exceptions=True,
    )
    now = datetime.now(UTC)
    verified: list[RankedCandidate] = []
    quota_exhausted = False
    failure: BaseException | None = None
    for item, result in zip(items, results, strict=True):
        if isinstance(result, ContactVerificationStatus):
            verified.append(replace(item, status=result, verified_at=now))
        elif isinstance(result, UpstreamError) and (
            result.error_type == HUNTER_QUOTA_EXHAUSTED
        ):
            quota_exhausted = True
            verified.append(item)
        elif isinstance(result, UpstreamError) and not result.retryable:
            unknown = ContactVerificationStatus.UNKNOWN
            verified.append(replace(item, status=unknown, verified_at=now))
        elif failure is None:
            failure = result
    if quota_exhausted and budget is not None:
        await _halt_quietly(budget, "hunter_verify")
    if failure is not None:
        raise failure
    return verified


async def _affordable(
    budget: BudgetGuard, items: Sequence[RankedCandidate]
) -> list[RankedCandidate]:
    """
    Reserve one verification per candidate, in rank order, while allowed.

    The paid search has already happened, so a Redis failure stops reserving and
    leaves the remaining candidates unverified instead of losing the result.
    """
    reserved: list[RankedCandidate] = []
    for item in items:
        try:
            if not await budget.reserve("hunter_verify"):
                break
        except RedisError as exc:
            _logger.warning(
                "verify budget unavailable; verification stopped error_type=%s",
                type(exc).__name__,
            )
            break
        reserved.append(item)
    return reserved


async def verify_candidates(
    verifier: EmailVerifier | None,
    ranked: Sequence[RankedCandidate],
    *,
    top_n: int,
    budget: BudgetGuard | None = None,
) -> list[RankedCandidate]:
    """
    Verify the first ``top_n`` candidates at the same time.

    With a budget, only candidates that get a reservation are verified. A
    retryable provider error is re-raised. An exhausted provider quota halts
    the verify budget and leaves the candidate UNVERIFIED; any other terminal
    error gives that candidate UNKNOWN. Candidates that are not verified stay
    UNVERIFIED with no verified_at. INVALID candidates are dropped and the
    rest are re-ranked: valid, catch_all, unknown, unverified.
    """
    head = list(ranked[:top_n]) if verifier is not None else []
    if budget is not None and head:
        head = await _affordable(budget, head)
    tail = list(ranked[len(head) :])
    checked = (
        await _verify_all(verifier, head, budget)
        if verifier is not None and head
        else []
    )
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


def _skipped(lead_id: uuid.UUID, *, deferred: bool = False) -> ContactsOutcome:
    return ContactsOutcome(
        lead_id=lead_id, status=None, skipped=True, saved_count=0, deferred=deferred
    )


def _lock_key(lead_id: uuid.UUID) -> str:
    return f"leadgen:lock:contacts:{lead_id}"


async def _release_lock(redis: Redis, key: str, token: str) -> None:
    try:
        await redis.eval(_RELEASE_LOCK_LUA, 1, key, token)
    except RedisError as exc:
        # The lock expires on its own; the search itself already finished.
        _logger.warning(
            "failed to release contacts lock error_type=%s", type(exc).__name__
        )


async def _defer_for_budget(deps: PipelineDeps, lead_id: uuid.UUID) -> ContactsOutcome:
    """Put an unclaimed search off without it counting against the lead."""
    async with session_scope(deps.session_factory) as session:
        await ContactRepository(session).refund_kick(lead_id)
    return _skipped(lead_id, deferred=True)


async def enrich_contacts(deps: PipelineDeps, lead_id: uuid.UUID) -> ContactsOutcome:
    """
    Find, filter, verify and save the decision-makers of one qualified lead.

    The provider is only called outside of any database session. When the
    budget does not allow the search, it is deferred without using an attempt
    or a sweeper kick, and the sweeper picks it up later. Redis errors are
    raised, so the task is retried.
    """
    enricher = deps.contact_enricher
    if enricher is None:
        return _skipped(lead_id)
    units = hunter_search_credits(deps.settings.contacts.candidate_limit)
    if await deps.budget.is_exhausted("hunter_search", need=units):
        return await _defer_for_budget(deps, lead_id)

    key = _lock_key(lead_id)
    token = str(uuid.uuid4())
    held = await deps.redis.set(key, token, nx=True, ex=CONTACTS_LOCK_TTL_S)
    if not held:
        return _skipped(lead_id)

    try:
        return await _search_contacts(deps, enricher, lead_id)
    finally:
        await _release_lock(deps.redis, key, token)


async def _search_contacts(
    deps: PipelineDeps,
    enricher: ContactEnricher,
    lead_id: uuid.UUID,
) -> ContactsOutcome:
    cfg = deps.settings.contacts
    # Reserve the most the search can cost: ceil(candidate_limit / 10).
    units = hunter_search_credits(cfg.candidate_limit)
    if not await deps.budget.reserve("hunter_search", units):
        return await _defer_for_budget(deps, lead_id)

    try:
        async with session_scope(deps.session_factory) as session:
            claim = await ContactRepository(session).claim(lead_id)
    except BaseException:
        await deps.budget.release("hunter_search", units)
        raise
    if claim is None:
        await deps.budget.release("hunter_search", units)
        return _skipped(lead_id)

    persona = persona_for(claim.company_size)
    try:
        found = await enricher.find_candidates(claim.domain, persona=persona)
    except UpstreamError as exc:
        if exc.error_type != HUNTER_QUOTA_EXHAUSTED:
            # An HTTP error status (403, 5xx, ...) bills nothing. Without a
            # status the call may still have been billed: keep the reservation.
            if exc.status_code is not None and exc.status_code != 200:
                await deps.budget.release("hunter_search", units)
            raise
        await _halt_quietly(deps.budget, "hunter_search")
        await deps.budget.release("hunter_search", units)
        async with session_scope(deps.session_factory) as session:
            await ContactRepository(session).refund_attempt(lead_id)
        return ContactsOutcome(
            lead_id=lead_id,
            status=ContactSearchStatus.SEARCHING,
            skipped=False,
            saved_count=0,
            deferred=True,
        )

    unbilled = units - min(found.billed, units)
    if unbilled:
        await deps.budget.release("hunter_search", unbilled)

    ranked = select_candidates(
        found.candidates,
        domain=claim.domain,
        persona=persona,
        min_confidence=cfg.min_provider_confidence,
        limit=cfg.max_contacts_per_lead,
    )
    final = await verify_candidates(
        deps.email_verifier, ranked, top_n=cfg.verify_top_n, budget=deps.budget
    )

    async with session_scope(deps.session_factory) as session:
        repo = ContactRepository(session)
        # Before reading suppressions, so a concurrent delete cannot be undone.
        await repo.lock_lead(lead_id)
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


async def request_contacts(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    *,
    actor: ContactAccessActor,
) -> ContactRequestResult:
    """
    Ask for a lead's contacts to be searched (again).

    The caller kicks the worker task when the result is "requested" or "reset".
    """
    if deps.contact_enricher is None:
        return "disabled"
    async with session_scope(deps.session_factory) as session:
        repo = ContactRepository(session)
        result = await repo.request_operator(lead_id)
        if result in ("requested", "reset"):
            await repo.record_access(
                lead_id, action=ContactAccessAction.REQUEST, actor=actor
            )
    return result


async def find_backfill_candidates(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID | None,
    min_score: int | None,
    limit: int,
) -> list[uuid.UUID]:
    async with session_scope(session_factory) as session:
        return await ContactRepository(session).backfill_candidates(
            run_id=run_id, min_score=min_score, limit=limit
        )


async def backfill_contacts(
    session_factory: async_sessionmaker[AsyncSession],
    lead_ids: Sequence[uuid.UUID],
) -> list[uuid.UUID]:
    """Request a search for leads that never had one. Returns the changed ids."""
    async with session_scope(session_factory) as session:
        repo = ContactRepository(session)
        changed = await repo.request_many(lead_ids)
        for lead_id in changed:
            await repo.record_access(
                lead_id,
                action=ContactAccessAction.BACKFILL,
                actor=ContactAccessActor.CLI,
            )
    return changed


async def count_expired_contacts(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    retention_days: int,
) -> tuple[int, int]:
    """Return (leads, contacts) that a purge would touch."""
    async with session_scope(session_factory) as session:
        return await ContactRepository(session).count_expired(
            retention_days=retention_days
        )


async def count_expired_site_contacts(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    retention_days: int,
) -> tuple[int, int]:
    """Return (leads, website contacts) that a purge would touch."""
    async with session_scope(session_factory) as session:
        return await SiteContactRepository(session).count_expired(
            retention_days=retention_days
        )


async def _purge_site_contacts(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    retention_days: int,
    actor: ContactAccessActor,
) -> int:
    """Delete website contacts older than the retention, one lead per transaction."""
    deleted_total = 0
    while True:
        async with session_scope(session_factory) as session:
            batch = await SiteContactRepository(session).expired_lead_ids(
                retention_days=retention_days, limit=PURGE_BATCH_SIZE
            )
        progressed = False
        for lead_id in batch:
            async with session_scope(session_factory) as session:
                await ContactRepository(session).lock_lead(lead_id)
                deleted = await SiteContactRepository(session).delete_expired(
                    lead_id, retention_days=retention_days
                )
                if deleted == 0:
                    continue
                await ContactRepository(session).record_access(
                    lead_id, action=ContactAccessAction.PURGE, actor=actor
                )
            progressed = True
            deleted_total += deleted
        if len(batch) < PURGE_BATCH_SIZE or not progressed:
            return deleted_total


async def purge_expired(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    retention_days: int | None,
    actor: ContactAccessActor,
) -> PurgeOutcome:
    """
    Delete contacts older than the retention period, one lead per transaction.

    Then does the same for website contacts. Also drops audit rows older than
    400 days. Suppressions are never purged. Does nothing when
    ``retention_days`` is None.
    """
    if retention_days is None:
        return PurgeOutcome(0, 0, 0, 0)

    leads_purged = contacts_deleted = leads_reset = 0
    while True:
        async with session_scope(session_factory) as session:
            batch = await ContactRepository(session).expired_lead_ids(
                retention_days=retention_days, limit=PURGE_BATCH_SIZE
            )
        progressed = False
        for lead_id in batch:
            async with session_scope(session_factory) as session:
                repo = ContactRepository(session)
                await repo.lock_lead(lead_id)
                deleted = await repo.delete_expired(
                    lead_id, retention_days=retention_days
                )
                if deleted == 0:
                    continue
                reset = await repo.reset_if_emptied(lead_id)
                await repo.record_access(
                    lead_id, action=ContactAccessAction.PURGE, actor=actor
                )
            progressed = True
            leads_purged += 1
            contacts_deleted += deleted
            leads_reset += int(reset)
        if len(batch) < PURGE_BATCH_SIZE or not progressed:
            break

    site_deleted = await _purge_site_contacts(
        session_factory, retention_days=retention_days, actor=actor
    )

    async with session_scope(session_factory) as session:
        events_deleted = await ContactRepository(
            session
        ).delete_access_events_older_than(ACCESS_EVENT_RETENTION_DAYS)

    return PurgeOutcome(
        leads_purged,
        contacts_deleted,
        leads_reset,
        events_deleted,
        site_contacts_deleted=site_deleted,
    )


async def list_contacts(deps: PipelineDeps, lead_id: uuid.UUID) -> ContactList | None:
    """Return a lead's saved contacts in rank order, or None if no such lead."""
    async with session_scope(deps.session_factory) as session:
        leads = await LeadRepository(session).get_many([lead_id])
        if not leads:
            return None
        repo = ContactRepository(session)
        rows = await repo.list_for_lead(lead_id)
        site_rows = await SiteContactRepository(session).list_for_lead(lead_id)
        await repo.record_access(
            lead_id, action=ContactAccessAction.LIST, actor=ContactAccessActor.API
        )
        return ContactList(
            lead_id=lead_id,
            contacts_status=leads[0].contacts_status,
            items=[ContactRead.model_validate(row) for row in rows],
            website=WebsiteContacts(
                channels=[
                    SiteChannelRead(
                        id=row.id,
                        kind=row.kind,
                        value=row.value,
                        # A general inbox, labelled so it is never taken for
                        # a decision-maker.
                        is_role_inbox=row.kind == "email"
                        and is_role_inbox(row.value or ""),
                        source_url=row.source_url,
                        created_at=row.created_at,
                    )
                    for row in site_rows
                    if row.kind != "person"
                ],
                people=[
                    SitePersonRead.model_validate(row)
                    for row in site_rows
                    if row.kind == "person"
                ],
            ),
        )


async def delete_contact(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    contact_id: uuid.UUID,
) -> bool:
    """Delete one contact and suppress its email. False if it doesn't exist."""
    async with session_scope(deps.session_factory) as session:
        repo = ContactRepository(session)
        await repo.lock_lead(lead_id)
        digest = await repo.delete_contact(lead_id, contact_id)
        if digest is None:
            return False
        await repo.suppress(digest)
        await repo.record_access(
            lead_id,
            action=ContactAccessAction.DELETE,
            actor=ContactAccessActor.API,
            contact_id=contact_id,
        )
    return True


async def delete_site_contact(
    deps: PipelineDeps,
    lead_id: uuid.UUID,
    item_id: uuid.UUID,
) -> bool:
    """
    Delete one website contact and suppress the email it held, if any.

    False if it doesn't exist. A suppressed email is never saved again, as a
    decision-maker or from the website.
    """
    async with session_scope(deps.session_factory) as session:
        repo = ContactRepository(session)
        await repo.lock_lead(lead_id)
        deleted, digest = await SiteContactRepository(session).delete_item(
            lead_id, item_id
        )
        if not deleted:
            return False
        if digest is not None:
            await repo.suppress(digest)
        await repo.record_access(
            lead_id,
            action=ContactAccessAction.DELETE,
            actor=ContactAccessActor.API,
            contact_id=item_id,
        )
    return True


__all__ = [
    "ACCESS_EVENT_RETENTION_DAYS",
    "CONTACTS_LOCK_TTL_S",
    "PURGE_BATCH_SIZE",
    "ContactRequestResult",
    "ContactsOutcome",
    "PurgeOutcome",
    "RankedCandidate",
    "backfill_contacts",
    "count_expired_contacts",
    "count_expired_site_contacts",
    "delete_contact",
    "delete_site_contact",
    "enrich_contacts",
    "find_backfill_candidates",
    "list_contacts",
    "purge_expired",
    "request_contacts",
    "select_candidates",
    "verify_candidates",
]
