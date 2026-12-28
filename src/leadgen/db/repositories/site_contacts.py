import uuid
from collections.abc import Sequence
from typing import Final

from sqlalchemy import TextClause, delete, exists, func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import SiteContact
from leadgen.db.repositories.contacts import sha256_hex
from leadgen.domain.site_contacts import MAX_SITE_POSITION, SiteContactItem

# Display order: channels by kind, then people, each by position.
_KIND_ORDER: Final[dict[str, int]] = {
    "email": 0,
    "phone": 1,
    "contact_page": 2,
    "person": 3,
}


def _expired_clause(retention_days: int) -> TextClause:
    return text(
        "site_contacts.created_at < now() - make_interval(days => :retention_days)"
    ).bindparams(retention_days=retention_days)


class SiteContactRepository:
    """
    Database operations for website contacts.

    Never commits, rolls back, or closes the session; the caller owns the
    transaction. Never logs: every column but the ids is personal data.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def has_any(self, lead_id: uuid.UUID) -> bool:
        return bool(
            await self._session.scalar(
                select(exists().where(SiteContact.lead_id == lead_id))
            )
        )

    async def replace(
        self, lead_id: uuid.UUID, items: Sequence[SiteContactItem]
    ) -> int:
        """Replace a lead's website contacts with ``items``; returns rows saved."""
        await self._session.execute(
            delete(SiteContact)
            .where(SiteContact.lead_id == lead_id)
            .execution_options(synchronize_session=False)
        )
        positions: dict[str, int] = {}
        rows: list[dict[str, object]] = []
        for item in items:
            position = positions.get(item.kind, 0) + 1
            if position > MAX_SITE_POSITION:
                continue
            positions[item.kind] = position
            rows.append(
                {
                    "lead_id": lead_id,
                    "kind": item.kind,
                    "value": item.value,
                    "full_name": item.full_name,
                    "role": item.role,
                    "quote": item.quote,
                    "email": item.email,
                    "source_url": item.source_url,
                    "position": position,
                }
            )
        if rows:
            await self._session.execute(insert(SiteContact), rows)
        return len(rows)

    async def list_for_lead(self, lead_id: uuid.UUID) -> list[SiteContact]:
        """A lead's website contacts: channels (email, phone, page), then people."""
        rows = (
            await self._session.scalars(
                select(SiteContact).where(SiteContact.lead_id == lead_id)
            )
        ).all()
        return sorted(rows, key=lambda r: (_KIND_ORDER[r.kind], r.position))

    async def delete_item(
        self, lead_id: uuid.UUID, item_id: uuid.UUID
    ) -> tuple[bool, str | None]:
        """
        Delete one website contact of a lead.

        Returns (deleted, digest): the SHA-256 hex digest of the email it held,
        or None when it held none.
        """
        stmt = (
            delete(SiteContact)
            .where(SiteContact.id == item_id, SiteContact.lead_id == lead_id)
            .returning(SiteContact.kind, SiteContact.value, SiteContact.email)
            .execution_options(synchronize_session=False)
        )
        row = (await self._session.execute(stmt)).one_or_none()
        if row is None:
            return False, None
        kind, value, email = row
        address = value if kind == "email" else email
        return True, None if address is None else sha256_hex(address)

    async def expired_lead_ids(
        self, *, retention_days: int, limit: int
    ) -> list[uuid.UUID]:
        """Leads that hold at least one website contact older than the retention."""
        stmt = (
            select(SiteContact.lead_id)
            .where(_expired_clause(retention_days))
            .distinct()
            .order_by(SiteContact.lead_id)
            .limit(limit)
        )
        return list((await self._session.scalars(stmt)).all())

    async def count_expired(self, *, retention_days: int) -> tuple[int, int]:
        """Return (leads, website contacts) that a purge would touch right now."""
        stmt = select(
            func.count(SiteContact.lead_id.distinct()), func.count(SiteContact.id)
        ).where(_expired_clause(retention_days))
        leads, items = (await self._session.execute(stmt)).one()
        return leads, items

    async def delete_expired(self, lead_id: uuid.UUID, *, retention_days: int) -> int:
        """Delete one lead's expired website contacts and return how many went."""
        stmt = (
            delete(SiteContact)
            .where(SiteContact.lead_id == lead_id, _expired_clause(retention_days))
            .returning(SiteContact.id)
            .execution_options(synchronize_session=False)
        )
        return len((await self._session.scalars(stmt)).all())


__all__ = ["SiteContactRepository"]
