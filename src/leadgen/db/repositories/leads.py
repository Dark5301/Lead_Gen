import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from sqlalchemy import func, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import Lead
from leadgen.domain.enums import TERMINAL_LEAD_STATES, LeadStatus, can_transition
from leadgen.domain.errors import (
    InvalidTransitionError,
    LeadNotFoundError,
    StaleStateError,
)

_INSERT_CHUNK_SIZE: Final = 1000
_NON_TERMINAL: Final = frozenset(LeadStatus) - TERMINAL_LEAD_STATES


class LeadRepository:
    """
    Database operations for leads.

    Never commits, rolls back, or closes the session;
    the caller owns the transaction.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _cas(
        self,
        lead_id: uuid.UUID,
        *,
        expected: Collection[LeadStatus],
        new: LeadStatus,
        values: Mapping[str, Any] | None = None,
        allow_reentry: bool = False,
    ) -> Lead:
        """
        Change a lead's status only if it is still in an expected status.

        Staying in the same status is refused unless allow_reentry is True.

        Raises:
            ValueError: if expected is empty or values sets status/updated_at.
            InvalidTransitionError: if a transition is not allowed.
            LeadNotFoundError: if no lead has this id.
            StaleStateError: if the lead is not in an expected status.
        """
        if not expected:
            raise ValueError("expected must not be empty")

        extra = values or {}
        reserved = extra.keys() & {"status", "updated_at"}
        if reserved:
            raise ValueError(
                f"values must not set reserved columns: {sorted(reserved)}"
            )
        for status in expected:
            if status == new and allow_reentry:
                continue
            if not can_transition(status, new):
                raise InvalidTransitionError(
                    f"illegal transition from {status} to {new}"
                )

        stmt = (
            update(Lead)
            .where(
                Lead.id == lead_id,
                Lead.status.in_(list(expected)),
            )
            .values(
                status=new,
                updated_at=func.now(),
                **extra,
            )
            .returning(Lead)
            .execution_options(synchronize_session=False, populate_existing=True)
        )

        lead = (await self._session.scalars(stmt)).one_or_none()
        if lead is not None:
            return lead

        # Zero rows matched: find out why (runs only on this failure path).
        actual = await self._session.scalar(
            select(Lead.status).where(Lead.id == lead_id)
        )
        if actual is None:
            raise LeadNotFoundError(lead_id)
        raise StaleStateError(lead_id, frozenset(expected), actual)

    async def insert_discovered(
        self,
        domains: Sequence[str],
        *,
        run_id: uuid.UUID,
    ) -> dict[str, uuid.UUID]:
        """
        Add new leads with status DISCOVERED and return {domain: id} for them.

        Domains must already be normalized. Duplicate inputs are removed
        (order kept). A domain that already exists is skipped, so it is
        missing from the result. Large lists are split into chunks of 1,000
        and all chunks run in the caller's transaction.
        """
        unique_domains = list(dict.fromkeys(domains))
        inserted: dict[str, uuid.UUID] = {}

        for start in range(0, len(unique_domains), _INSERT_CHUNK_SIZE):
            chunk = unique_domains[start : start + _INSERT_CHUNK_SIZE]

            rows = [
                {"domain": d, "run_id": run_id, "status": LeadStatus.DISCOVERED}
                for d in chunk
            ]

            stmt = (
                insert(Lead)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["domain"])
                .returning(Lead.domain, Lead.id)
            )

            result = await self._session.execute(stmt)
            for domain, lead_id in result.all():
                inserted[domain] = lead_id

        return inserted

    async def claim_for_enrichment(self, lead_id: uuid.UUID) -> Lead:
        """
        Move a lead from DISCOVERED to ENRICHING and count the attempt.

        A lead already ENRICHING can be claimed again (a retry).

        Raises:
            LeadNotFoundError: if no lead has this id.
            StaleStateError: if the lead is not DISCOVERED or ENRICHING.
        """
        return await self._cas(
            lead_id,
            expected={LeadStatus.DISCOVERED, LeadStatus.ENRICHING},
            new=LeadStatus.ENRICHING,
            values={"attempt_count": Lead.attempt_count + 1},
            allow_reentry=True,
        )

    async def record_qualification(
        self,
        lead_id: uuid.UUID,
        *,
        qualified: bool,
        qualification: Mapping[str, Any],
        ai_readiness_score: int,
        prompt_version: str,
        model_name: str,
        context_sha256: str,
    ) -> Lead:
        """
        Save the AI verdict; move ENRICHING to QUALIFIED or DISQUALIFIED.

        Raises:
            LeadNotFoundError: if no lead has this id.
            StaleStateError: if the lead is not ENRICHING.
        """
        new_status = LeadStatus.QUALIFIED if qualified else LeadStatus.DISQUALIFIED

        return await self._cas(
            lead_id,
            expected={LeadStatus.ENRICHING},
            new=new_status,
            values={
                "qualification": dict(qualification),
                "ai_readiness_score": ai_readiness_score,
                "prompt_version": prompt_version,
                "model_name": model_name,
                "context_sha256": context_sha256,
            },
        )

    async def mark_indexed(
        self,
        lead_id: uuid.UUID,
        *,
        qdrant_point_id: uuid.UUID,
    ) -> Lead:
        """
        Move QUALIFIED to INDEXED and record the Qdrant point id.

        Safe to repeat: if the lead is already INDEXED with the same point id,
        it is returned unchanged.

        Raises:
            LeadNotFoundError: if no lead has this id.
            StaleStateError: if the lead is not QUALIFIED (and not already
                INDEXED with this point id).
        """
        try:
            return await self._cas(
                lead_id,
                expected={LeadStatus.QUALIFIED},
                new=LeadStatus.INDEXED,
                values={
                    "qdrant_point_id": qdrant_point_id,
                    "indexed_at": func.now(),
                },
            )
        except StaleStateError:
            lead = await self._session.get(Lead, lead_id, populate_existing=True)
            if (
                lead is not None
                and lead.status == LeadStatus.INDEXED
                and lead.qdrant_point_id == qdrant_point_id
            ):
                return lead
            raise

    async def mark_failed(self, lead_id: uuid.UUID) -> Lead:
        """
        Move a lead to FAILED from any status that is not yet final.

        Raises:
            LeadNotFoundError: if no lead has this id.
            StaleStateError: if the lead is already in a final status.
        """
        return await self._cas(
            lead_id,
            expected=_NON_TERMINAL,
            new=LeadStatus.FAILED,
        )

    async def append_error(
        self,
        lead_id: uuid.UUID,
        entry: Mapping[str, Any],
    ) -> None:
        """
        Append one error entry to a lead's error_logs.

        The entry must contain only JSON-friendly values (strings, numbers,
        booleans), so write "at" as an ISO-8601 string, not a datetime.

        Raises:
            LeadNotFoundError: if no lead has this id.
        """
        new_payload = literal([dict(entry)], type_=JSONB)

        stmt = (
            update(Lead)
            .where(Lead.id == lead_id)
            .values(
                error_logs=Lead.error_logs.op("||")(new_payload),
                updated_at=func.now(),
            )
            .returning(Lead.id)
        )

        result = await self._session.execute(stmt)

        if not result.scalars().all():
            raise LeadNotFoundError(lead_id)
