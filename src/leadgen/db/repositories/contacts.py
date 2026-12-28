import hashlib
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import (
    ColumnElement,
    Select,
    TextClause,
    delete,
    exists,
    func,
    insert,
    literal,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import (
    Contact,
    ContactAccessEvent,
    ContactSuppression,
    Lead,
)
from leadgen.domain.contacts import (
    OPERATOR_RESET_FROM,
    PURGE_RESET_FROM,
    ContactAccessAction,
    ContactAccessActor,
    ContactSearchStatus,
    can_transition_contact,
)
from leadgen.domain.enums import RESEARCH_IN_FLIGHT, LeadStatus
from leadgen.domain.errors import InvalidTransitionError
from leadgen.domain.schemas import ErrorLogEntry, VerifiedContact

_ELIGIBLE_LEAD_STATUSES: Final[tuple[LeadStatus, ...]] = (
    LeadStatus.QUALIFIED,
    LeadStatus.INDEXED,
)
_IN_FLIGHT: Final[tuple[ContactSearchStatus, ...]] = (
    ContactSearchStatus.PENDING,
    ContactSearchStatus.SEARCHING,
)

type OperatorRequestResult = Literal[
    "requested", "reset", "in_flight", "researching", "not_eligible", "missing"
]


def sha256_hex(value: str) -> str:
    """Return the lowercase SHA-256 hex digest of a string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _append_error_expr(entry: ErrorLogEntry) -> ColumnElement[object]:
    payload = literal([entry.model_dump(mode="json")], type_=JSONB)
    return Lead.error_logs.op("||")(payload)


def _expired_clause(retention_days: int) -> TextClause:
    return text(
        "contacts.created_at < now() - make_interval(days => :retention_days)"
    ).bindparams(retention_days=retention_days)


def _not_researched_again() -> ColumnElement[bool]:
    """
    A lead that is being researched again may stop qualifying, which would leave its
    contact search stuck; so neither starts while the other is under way (LG-020).
    """
    return Lead.research_status.not_in(list(RESEARCH_IN_FLIGHT))


def _require_transition(current: ContactSearchStatus, new: ContactSearchStatus) -> None:
    if current != new and not can_transition_contact(current, new):
        raise InvalidTransitionError(f"illegal contact transition {current} -> {new}")


@dataclass(frozen=True, slots=True)
class ContactClaim:
    """What a worker needs to search for one lead's contacts."""

    domain: str
    attempt: int


class ContactRepository:
    """
    Database operations for contacts and the contact search state of a lead.

    Never commits, rolls back, or closes the session;
    the caller owns the transaction. Every write on ``leads`` sets both
    ``updated_at`` and ``contacts_updated_at``. Only leads that are QUALIFIED
    or INDEXED can have a contact search.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def request(self, lead_id: uuid.UUID) -> bool:
        """
        Move NOT_REQUESTED to PENDING. Return False if nothing changed.

        A possible duplicate is refused: only ``request_operator`` may search it.
        """
        _require_transition(
            ContactSearchStatus.NOT_REQUESTED, ContactSearchStatus.PENDING
        )
        stmt = (
            update(Lead)
            .where(
                Lead.id == lead_id,
                Lead.contacts_status == ContactSearchStatus.NOT_REQUESTED,
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
                Lead.duplicate_of.is_(None),
            )
            .values(
                contacts_status=ContactSearchStatus.PENDING,
                contacts_kicks=0,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    async def lock_lead(self, lead_id: uuid.UUID) -> None:
        """
        Serialize contact writes for one lead until the transaction ends.

        Call it before reading anything the following write depends on, so a
        deletion or purge cannot slip between a read and a write.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"contacts:{lead_id}"},
        )

    async def request_operator(self, lead_id: uuid.UUID) -> OperatorRequestResult:
        """
        Open or reopen a lead's contact search on an operator's behalf.

        NOT_REQUESTED moves to PENDING ("requested"). A finished search is
        reopened ("reset"): this bypasses the transition graph on purpose, see
        ``OPERATOR_RESET_FROM``. Both start with fresh attempt and kick counts.
        """
        await self.lock_lead(lead_id)
        previous = (
            select(Lead.id, Lead.contacts_status.label("previous"))
            .where(Lead.id == lead_id)
            .with_for_update()
            .cte("previous")
        )
        stmt = (
            update(Lead)
            .where(
                Lead.id == previous.c.id,
                Lead.contacts_status.in_(
                    (ContactSearchStatus.NOT_REQUESTED, *OPERATOR_RESET_FROM)
                ),
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
                _not_researched_again(),
            )
            .values(
                contacts_status=ContactSearchStatus.PENDING,
                contacts_attempts=0,
                contacts_kicks=0,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(previous.c.previous)
            .execution_options(synchronize_session=False)
        )
        before = (await self._session.execute(stmt)).scalar_one_or_none()
        if before is not None:
            if before == ContactSearchStatus.NOT_REQUESTED:
                return "requested"
            return "reset"

        row = (
            await self._session.execute(
                select(Lead.status, Lead.contacts_status, Lead.research_status).where(
                    Lead.id == lead_id
                )
            )
        ).one_or_none()
        if row is None:
            return "missing"
        status, contacts_status, research_status = row
        if research_status in RESEARCH_IN_FLIGHT:
            return "researching"
        if status in _ELIGIBLE_LEAD_STATUSES and contacts_status in _IN_FLIGHT:
            return "in_flight"
        return "not_eligible"

    async def request_many(self, ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
        """
        Move many NOT_REQUESTED leads to PENDING. Return the ids that changed.

        Possible duplicates are refused, as in ``request``.
        """
        if not ids:
            return []
        _require_transition(
            ContactSearchStatus.NOT_REQUESTED, ContactSearchStatus.PENDING
        )
        stmt = (
            update(Lead)
            .where(
                Lead.id.in_(list(ids)),
                Lead.contacts_status == ContactSearchStatus.NOT_REQUESTED,
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
                Lead.duplicate_of.is_(None),
                _not_researched_again(),
            )
            .values(
                contacts_status=ContactSearchStatus.PENDING,
                contacts_attempts=0,
                contacts_kicks=0,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.id)
            .execution_options(synchronize_session=False)
        )
        changed = set((await self._session.scalars(stmt)).all())
        return [lead_id for lead_id in ids if lead_id in changed]

    async def backfill_candidates(
        self,
        *,
        run_id: uuid.UUID | None,
        min_score: int | None,
        limit: int,
    ) -> list[uuid.UUID]:
        """
        Eligible leads that never had a contact search, best score first.

        Possible duplicates are left out, as in ``request``.
        """
        stmt: Select[uuid.UUID] = (
            select(Lead.id)
            .where(
                Lead.contacts_status == ContactSearchStatus.NOT_REQUESTED,
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
                Lead.duplicate_of.is_(None),
                _not_researched_again(),
            )
            .order_by(
                Lead.ai_readiness_score.desc(),
                Lead.created_at.asc(),
                Lead.id.asc(),
            )
            .limit(limit)
        )
        if run_id is not None:
            stmt = stmt.where(Lead.run_id == run_id)
        if min_score is not None:
            stmt = stmt.where(Lead.ai_readiness_score >= min_score)
        return list((await self._session.scalars(stmt)).all())

    async def claim(self, lead_id: uuid.UUID) -> ContactClaim | None:
        """
        Move PENDING or SEARCHING to SEARCHING and count the attempt.

        Returns None when the lead is missing or not in a claimable state.
        """
        _require_transition(ContactSearchStatus.PENDING, ContactSearchStatus.SEARCHING)
        stmt = (
            update(Lead)
            .where(
                Lead.id == lead_id,
                Lead.contacts_status.in_(_IN_FLIGHT),
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
            )
            .values(
                contacts_status=ContactSearchStatus.SEARCHING,
                contacts_attempts=Lead.contacts_attempts + 1,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.domain, Lead.contacts_attempts)
            .execution_options(synchronize_session=False)
        )
        row = (await self._session.execute(stmt)).one_or_none()
        if row is None:
            return None
        domain, attempt = row
        return ContactClaim(domain=domain, attempt=attempt)

    async def refund_attempt(self, lead_id: uuid.UUID) -> None:
        """
        Give back the attempt counted by ``claim``.

        Used when the provider's quota ran out: that must not use up one of the
        lead's attempts. The search stays SEARCHING for the sweeper.
        """
        await self._session.execute(
            update(Lead)
            .where(
                Lead.id == lead_id,
                Lead.contacts_status == ContactSearchStatus.SEARCHING,
                Lead.contacts_attempts > 0,
            )
            .values(
                contacts_attempts=Lead.contacts_attempts - 1,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .execution_options(synchronize_session=False)
        )

    async def complete(
        self,
        lead_id: uuid.UUID,
        contacts: Sequence[VerifiedContact],
    ) -> bool:
        """
        Save the final contacts (ranks 1..n) and finish the search.

        Moves SEARCHING to FOUND, or NONE_FOUND when there are no contacts.
        Replaces any earlier rows for the lead. Returns False, writing nothing,
        when the lead is no longer SEARCHING.
        """
        new = ContactSearchStatus.FOUND if contacts else ContactSearchStatus.NONE_FOUND
        _require_transition(ContactSearchStatus.SEARCHING, new)
        stmt = (
            update(Lead)
            .where(
                Lead.id == lead_id,
                Lead.contacts_status == ContactSearchStatus.SEARCHING,
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
            )
            .values(
                contacts_status=new,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.id)
            .execution_options(synchronize_session=False)
        )
        if await self._session.scalar(stmt) is None:
            return False

        await self._session.execute(
            delete(Contact)
            .where(Contact.lead_id == lead_id)
            .execution_options(synchronize_session=False)
        )
        if contacts:
            rows = [
                {
                    "lead_id": lead_id,
                    "full_name": contact.full_name,
                    "title": contact.title,
                    "seniority": contact.seniority,
                    "persona_tier": contact.persona_tier,
                    "email": contact.email,
                    "phone": contact.phone,
                    "linkedin_url": contact.linkedin_url,
                    "verification_status": contact.verification_status,
                    "source_provider": contact.source_provider,
                    "provider_confidence": contact.provider_confidence,
                    "rank": rank,
                    "verified_at": contact.verified_at,
                }
                for rank, contact in enumerate(contacts, start=1)
            ]
            await self._session.execute(insert(Contact), rows)
        return True

    async def fail(self, lead_id: uuid.UUID, entry: ErrorLogEntry) -> bool:
        """
        Move PENDING or SEARCHING to FAILED and record why, in one statement.

        Returns False when the lead is missing or not in a failable state.
        """
        _require_transition(ContactSearchStatus.SEARCHING, ContactSearchStatus.FAILED)
        stmt = (
            update(Lead)
            .where(
                Lead.id == lead_id,
                Lead.contacts_status.in_(_IN_FLIGHT),
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
            )
            .values(
                contacts_status=ContactSearchStatus.FAILED,
                error_logs=_append_error_expr(entry),
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    async def claim_stale(
        self,
        status: ContactSearchStatus,
        *,
        older_than_s: int,
        limit: int,
    ) -> list[tuple[uuid.UUID, int]]:
        """
        Claim stale PENDING or SEARCHING leads by bumping contacts_updated_at.

        Uses FOR UPDATE SKIP LOCKED so concurrent claims skip locked rows.
        Status is not changed. Returns (lead_id, contacts_attempts) pairs.

        Raises:
            ValueError: if status is not PENDING or SEARCHING.
        """
        if status not in _IN_FLIGHT:
            raise ValueError(f"cannot claim stale contact searches in {status}")

        query = select(Lead.id, Lead.contacts_attempts).where(
            Lead.contacts_status == status,
            Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
            text(
                "leads.contacts_updated_at < "
                "now() - make_interval(secs => :older_than_s)"
            ).bindparams(older_than_s=older_than_s),
        )
        cte = (
            query.order_by(Lead.contacts_updated_at.asc(), Lead.id.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
            .cte("cte")
        )
        stmt = (
            update(Lead)
            .where(Lead.id.in_(select(cte.c.id)))
            .values(contacts_updated_at=func.now(), updated_at=func.now())
            .returning(Lead.id, Lead.contacts_attempts)
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return [(lead_id, attempts) for lead_id, attempts in result.all()]

    async def refund_kick(self, lead_id: uuid.UUID) -> bool:
        """
        Give back one sweeper kick for a search that the budget deferred.

        Only a PENDING lead with a kick to give back is changed. This is the
        one write on ``leads`` that leaves both timestamps alone, so the
        refund does not delay the lead's next turn.
        """
        stmt = text(
            "UPDATE leads SET contacts_kicks = GREATEST(contacts_kicks - 1, 0) "
            "WHERE id = :id AND contacts_status = 'PENDING' AND contacts_kicks > 0 "
            "RETURNING id"
        ).bindparams(id=lead_id)
        return await self._session.scalar(stmt) is not None

    async def claim_stale_pending(
        self,
        *,
        older_than_s: int,
        limit: int,
    ) -> list[tuple[uuid.UUID, int]]:
        """
        Claim stale PENDING leads and count one more kick for each.

        Returns (lead_id, contacts_kicks) pairs, counting this claim.
        """
        cte = (
            select(Lead.id)
            .where(
                Lead.contacts_status == ContactSearchStatus.PENDING,
                Lead.status.in_(_ELIGIBLE_LEAD_STATUSES),
                text(
                    "leads.contacts_updated_at < "
                    "now() - make_interval(secs => :older_than_s)"
                ).bindparams(older_than_s=older_than_s),
            )
            .order_by(Lead.contacts_updated_at.asc(), Lead.id.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
            .cte("cte")
        )
        stmt = (
            update(Lead)
            .where(Lead.id.in_(select(cte.c.id)))
            .values(
                contacts_kicks=Lead.contacts_kicks + 1,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.id, Lead.contacts_kicks)
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return [(lead_id, kicks) for lead_id, kicks in result.all()]

    async def record_access(
        self,
        lead_id: uuid.UUID,
        *,
        action: ContactAccessAction,
        actor: ContactAccessActor,
        contact_id: uuid.UUID | None = None,
    ) -> None:
        """Append one audit row. Holds ids only, never contact data."""
        await self._session.execute(
            insert(ContactAccessEvent).values(
                lead_id=lead_id,
                contact_id=contact_id,
                action=action,
                actor=actor,
            )
        )

    async def expired_lead_ids(
        self, *, retention_days: int, limit: int
    ) -> list[uuid.UUID]:
        """Leads that hold at least one contact older than the retention."""
        stmt = (
            select(Contact.lead_id)
            .where(_expired_clause(retention_days))
            .distinct()
            .order_by(Contact.lead_id)
            .limit(limit)
        )
        return list((await self._session.scalars(stmt)).all())

    async def count_expired(self, *, retention_days: int) -> tuple[int, int]:
        """Return (leads, contacts) that a purge would touch right now."""
        stmt = select(
            func.count(Contact.lead_id.distinct()), func.count(Contact.id)
        ).where(_expired_clause(retention_days))
        leads, contacts = (await self._session.execute(stmt)).one()
        return leads, contacts

    async def delete_expired(self, lead_id: uuid.UUID, *, retention_days: int) -> int:
        """Delete one lead's expired contacts and return how many went."""
        stmt = (
            delete(Contact)
            .where(Contact.lead_id == lead_id, _expired_clause(retention_days))
            .returning(Contact.id)
            .execution_options(synchronize_session=False)
        )
        return len((await self._session.scalars(stmt)).all())

    async def reset_if_emptied(self, lead_id: uuid.UUID) -> bool:
        """
        Reopen a FOUND lead that no longer holds any contact.

        Bypasses the transition graph on purpose, see ``PURGE_RESET_FROM``.
        """
        stmt = (
            update(Lead)
            .where(
                Lead.id == lead_id,
                Lead.contacts_status.in_(PURGE_RESET_FROM),
                ~exists().where(Contact.lead_id == lead_id),
            )
            .values(
                contacts_status=ContactSearchStatus.NOT_REQUESTED,
                contacts_attempts=0,
                contacts_kicks=0,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

    async def delete_access_events_older_than(self, days: int) -> int:
        stmt = (
            delete(ContactAccessEvent)
            .where(
                text(
                    "contact_access_events.at < now() - make_interval(days => :days)"
                ).bindparams(days=days)
            )
            .returning(ContactAccessEvent.id)
            .execution_options(synchronize_session=False)
        )
        return len((await self._session.scalars(stmt)).all())

    async def list_for_lead(self, lead_id: uuid.UUID) -> list[Contact]:
        """Return a lead's contacts in rank order."""
        stmt = (
            select(Contact)
            .where(Contact.lead_id == lead_id)
            .order_by(Contact.rank.asc())
        )
        return list((await self._session.scalars(stmt)).all())

    async def delete_contact(
        self,
        lead_id: uuid.UUID,
        contact_id: uuid.UUID,
    ) -> str | None:
        """
        Delete one contact of a lead.

        Returns the SHA-256 hex digest of the deleted email, or None when no
        such contact exists for that lead.
        """
        stmt = (
            delete(Contact)
            .where(Contact.id == contact_id, Contact.lead_id == lead_id)
            .returning(Contact.email)
            .execution_options(synchronize_session=False)
        )
        email = await self._session.scalar(stmt)
        return None if email is None else sha256_hex(email)

    async def suppress(self, email_sha256: str) -> None:
        """Remember an email digest so it is never saved again."""
        stmt = (
            pg_insert(ContactSuppression)
            .values(email_sha256=email_sha256)
            .on_conflict_do_nothing(index_elements=["email_sha256"])
        )
        await self._session.execute(stmt)

    async def suppressed_among(self, digests: Collection[str]) -> set[str]:
        """Return which of the given email digests are suppressed."""
        if not digests:
            return set()
        stmt = select(ContactSuppression.email_sha256).where(
            ContactSuppression.email_sha256.in_(list(digests))
        )
        return set((await self._session.scalars(stmt)).all())


__all__ = ["ContactClaim", "ContactRepository", "OperatorRequestResult", "sha256_hex"]
