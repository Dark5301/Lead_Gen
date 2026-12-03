import hashlib
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import (
    ColumnElement,
    delete,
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

from leadgen.db.models import Contact, ContactSuppression, Lead, Run
from leadgen.domain.contacts import ContactSearchStatus, can_transition_contact
from leadgen.domain.enums import LeadStatus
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
_COMPANY_SIZES: Final[frozenset[str]] = frozenset({"smb", "mid_market", "enterprise"})


def sha256_hex(value: str) -> str:
    """Return the lowercase SHA-256 hex digest of a string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _append_error_expr(entry: ErrorLogEntry) -> ColumnElement[object]:
    payload = literal([entry.model_dump(mode="json")], type_=JSONB)
    return Lead.error_logs.op("||")(payload)


def _require_transition(current: ContactSearchStatus, new: ContactSearchStatus) -> None:
    if current != new and not can_transition_contact(current, new):
        raise InvalidTransitionError(f"illegal contact transition {current} -> {new}")


@dataclass(frozen=True, slots=True)
class ContactClaim:
    """What a worker needs to search for one lead's contacts."""

    domain: str
    company_size: Literal["smb", "mid_market", "enterprise"] | None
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
            )
            .values(
                contacts_status=ContactSearchStatus.PENDING,
                contacts_updated_at=func.now(),
                updated_at=func.now(),
            )
            .returning(Lead.id)
            .execution_options(synchronize_session=False)
        )
        return await self._session.scalar(stmt) is not None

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

        params = await self._session.scalar(
            select(Run.input_params)
            .join(Lead, Lead.run_id == Run.id)
            .where(Lead.id == lead_id)
        )
        raw_size = params.get("company_size") if params is not None else None
        company_size = raw_size if raw_size in _COMPANY_SIZES else None
        return ContactClaim(domain=domain, company_size=company_size, attempt=attempt)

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


__all__ = ["ContactClaim", "ContactRepository", "sha256_hex"]
