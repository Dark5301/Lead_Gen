import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import Lead, SiteContact
from leadgen.domain.enums import LeadStatus

_LOCK_KEY: Final[str] = "leads:duplicates"
# A phone number is compared by its last 10 digits: "+1 330 555 1234" and
# "(330) 555-1234" are the same number.
PHONE_DIGITS: Final[int] = 10


@dataclass(frozen=True, slots=True)
class DuplicateCandidate:
    """A stored lead that shares a phone or is linked to."""

    id: uuid.UUID
    domain: str
    company_name: str = field(repr=False)
    created_at: datetime
    duplicate_of: uuid.UUID | None
    same_phone: bool


class DuplicateRepository:
    """
    Finds and marks leads that look like the same company.

    Never commits, rolls back, or closes the session; the caller owns the
    transaction. Never logs: phone numbers are personal data.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock(self) -> None:
        """
        Let one duplicate check run at a time, until the transaction ends.

        Without it, two leads of one company that qualify together would each
        miss the other, and both contact searches would be paid for.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": _LOCK_KEY},
        )

    async def candidates(
        self,
        lead_id: uuid.UUID,
        *,
        numbers: Collection[str],
        domains: Collection[str],
    ) -> list[DuplicateCandidate]:
        """
        Qualified leads with one of these phone numbers or on one of these domains.

        ``numbers`` are the last ``PHONE_DIGITS`` digits. A lead already marked as
        a duplicate of this one is left out, so two leads never point at each other.
        """
        digits = func.right(
            func.regexp_replace(SiteContact.value, r"\D", "", "g"), PHONE_DIGITS
        )
        same_phone = Lead.id.in_(
            select(SiteContact.lead_id).where(
                SiteContact.kind == "phone", digits.in_(sorted(numbers))
            )
        )
        stmt = select(
            Lead.id,
            Lead.domain,
            func.coalesce(Lead.qualification["company_name"].astext, ""),
            Lead.created_at,
            Lead.duplicate_of,
            same_phone,
        ).where(
            Lead.id != lead_id,
            Lead.status.in_((LeadStatus.QUALIFIED, LeadStatus.INDEXED)),
            Lead.duplicate_of.is_distinct_from(lead_id),
            or_(same_phone, Lead.domain.in_(sorted(domains))),
        )
        rows = (await self._session.execute(stmt)).all()
        return [DuplicateCandidate(*row) for row in rows]

    async def mark(self, lead_id: uuid.UUID, original_id: uuid.UUID) -> None:
        await self._session.execute(
            update(Lead)
            .where(Lead.id == lead_id)
            .values(duplicate_of=original_id, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )


__all__ = ["PHONE_DIGITS", "DuplicateCandidate", "DuplicateRepository"]
