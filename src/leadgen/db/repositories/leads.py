import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from sqlalchemy import func, literal, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import Lead
from leadgen.domain.enums import LeadStatus, can_transition
from leadgen.domain.errors import InvalidTransitionError, StaleStateError

_INSERT_CHUNK_SIZE: Final = 1000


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
    ) -> None:
        """
        Internal helper used by public methods to safely change a lead's status.
        Staying in the same status is allowed (used for retries).

        Raises:
            ValueError: if expected is empty.
            InvalidTransitionError: if a transition is not allowed.
            StaleStateError: if no lead matched the id and expected statuses.
        """
        if not expected:
            raise ValueError("expected must not be empty")

        for status in expected:
            if status != new and not can_transition(status, new):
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
                **(values or {}),
            )
            .returning(Lead.id)
        )

        result = await self._session.execute(stmt)

        updated_ids = result.scalars().all()

        if not updated_ids:
            raise StaleStateError(
                f"lead {lead_id} was not in expected status {sorted(expected)}"
            )

    async def insert_discovered(
        self,
        domains: Sequence[str],
        run_id: uuid.UUID | None = None,
    ) -> list[uuid.UUID]:
        """
        Add new leads with status DISCOVERED and return their ids.

        Domains must already be normalized. A domain that already exists is
        skipped, so the returned list can be shorter than the input.

        Large lists are split into chunks of 1,000 and all chunks run in the
        caller's transaction.
        """
        if not domains:
            return []

        inserted_ids: list[uuid.UUID] = []

        for start in range(0, len(domains), _INSERT_CHUNK_SIZE):
            chunk = domains[start : start + _INSERT_CHUNK_SIZE]

            rows = [
                {"domain": d, "run_id": run_id, "status": LeadStatus.DISCOVERED}
                for d in chunk
            ]

            stmt = (
                insert(Lead)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["domain"])
                .returning(Lead.id)
            )

            result = await self._session.execute(stmt)

            inserted_ids.extend(result.scalars().all())

        return inserted_ids

    async def claim_for_enrichment(self, lead_id: uuid.UUID) -> None:
        """
        Move a lead from DISCOVERED to ENRICHING.
        A lead already ENRICHING can be claimed again (a retry).

        Raises:
            StaleStateError: if the lead is not DISCOVERED or ENRICHING.
        """
        await self._cas(
            lead_id,
            expected={LeadStatus.DISCOVERED, LeadStatus.ENRICHING},
            new=LeadStatus.ENRICHING,
        )

    async def mark_failed(self, lead_id: uuid.UUID) -> None:
        """
        Move a lead to FAILED from any status that is not yet final.

        Raises:
            StaleStateError: if the lead is already in a final status, or doesn't exist.
        """
        await self._cas(
            lead_id,
            expected={
                LeadStatus.DISCOVERED,
                LeadStatus.ENRICHING,
                LeadStatus.QUALIFIED,
            },
            new=LeadStatus.FAILED,
        )

    async def record_qualification(
        self,
        lead_id: uuid.UUID,
        *,
        qualified: bool,
        qualification: Mapping[str, Any],
        ai_readiness_score: int,
        prompt_version: str,
        model_name: str | None = None,
        context_sha256: str | None = None,
    ) -> None:
        """
        Save the AI verdict and move the lead from ENRICHING to QUALIFIED or DISQUALIFIED.

        Raises:
            StaleStateError: if the lead is not ENRICHING.
        """
        new_status = LeadStatus.QUALIFIED if qualified else LeadStatus.DISQUALIFIED

        extras = {
            "qualification": dict(qualification),
            "ai_readiness_score": ai_readiness_score,
            "prompt_version": prompt_version,
            "model_name": model_name,
            "context_sha256": context_sha256,
        }

        await self._cas(
            lead_id,
            expected={LeadStatus.ENRICHING},
            new=new_status,
            values=extras,
        )

    async def mark_indexed(
        self,
        lead_id: uuid.UUID,
        *,
        qdrant_point_id: uuid.UUID,
    ) -> None:
        """
        Move a lead from QUALIFIED to INDEXED and record its Qdrant point id.

        Raises:
            StaleStateError: if the lead is not QUALIFIED.
        """
        await self._cas(
            lead_id,
            expected={LeadStatus.QUALIFIED},
            new=LeadStatus.INDEXED,
            values={
                "qdrant_point_id": qdrant_point_id,
                "indexed_at": func.now(),
            },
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
            LookupError: if no lead has this id.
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
            raise LookupError(f"lead {lead_id} not found")
