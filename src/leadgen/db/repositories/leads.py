import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from sqlalchemy import (
    ColumnElement,
    Integer,
    RowMapping,
    Select,
    func,
    literal,
    literal_column,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from leadgen.db.models import Lead
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import TERMINAL_LEAD_STATES, LeadStatus, can_transition
from leadgen.domain.errors import (
    InvalidTransitionError,
    LeadNotFoundError,
    StaleStateError,
)
from leadgen.domain.schemas import ErrorLogEntry, QualificationResult

_INSERT_CHUNK_SIZE: Final = 1000
_NON_TERMINAL: Final = frozenset(LeadStatus) - TERMINAL_LEAD_STATES


def _append_error_expr(entry: ErrorLogEntry) -> ColumnElement[Any]:
    payload = literal([entry.model_dump(mode="json")], type_=JSONB)
    return Lead.error_logs.op("||")(payload)


def _index_error_count_sql() -> ColumnElement[int]:
    return literal_column(
        "(SELECT count(*) FROM jsonb_array_elements(leads.error_logs) e "
        "WHERE e->>'stage' = 'indexing')",
        type_=Integer,
    )


_EXPORTED_QUALIFICATION_KEYS: Final[tuple[str, ...]] = (
    "company_name",
    "estimated_tech_maturity",
    "needs_automation",
    "pain_points_detected",
    "personalized_pitch_angle",
    # Prompt v5 only (LG-017).
    "business_type",
    "rejection_reasons",
)
_EXPORTED_SIZES: Final[tuple[str, ...]] = ("stated_employees", "stated_locations")


def _filtered[*Ts](
    stmt: Select[*Ts],
    *,
    status: LeadStatus | None,
    min_score: int | None,
    run_id: uuid.UUID | None,
    contacts_status: ContactSearchStatus | None,
) -> Select[*Ts]:
    if status is not None:
        stmt = stmt.where(Lead.status == status)
    if min_score is not None:
        stmt = stmt.where(Lead.ai_readiness_score >= min_score)
    if run_id is not None:
        stmt = stmt.where(Lead.run_id == run_id)
    if contacts_status is not None:
        stmt = stmt.where(Lead.contacts_status == contacts_status)
    return stmt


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
        result: QualificationResult,
    ) -> Lead:
        """
        Save the AI verdict; move ENRICHING to the result's outcome.

        Raises:
            LeadNotFoundError: if no lead has this id.
            StaleStateError: if the lead is not ENRICHING.
        """
        return await self._cas(
            lead_id,
            expected={LeadStatus.ENRICHING},
            new=result.outcome,
            values={
                "qualification": result.qualification.model_dump(mode="json"),
                "ai_readiness_score": result.qualification.ai_readiness_score,
                "prompt_version": result.prompt_version,
                "model_name": result.model_name,
                "context_sha256": result.context_sha256,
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

    async def mark_failed(self, lead_id: uuid.UUID, entry: ErrorLogEntry) -> Lead:
        """
        Move a lead to FAILED and record why, in one statement.

        Raises:
            LeadNotFoundError: if no lead has this id.
            StaleStateError: if the lead is already in a final status.
        """
        return await self._cas(
            lead_id,
            expected=_NON_TERMINAL,
            new=LeadStatus.FAILED,
            values={"error_logs": _append_error_expr(entry)},
        )

    async def append_error(self, lead_id: uuid.UUID, entry: ErrorLogEntry) -> None:
        """
        Append one error entry to a lead's error_logs.

        Raises:
            LeadNotFoundError: if no lead has this id.
        """
        stmt = (
            update(Lead)
            .where(Lead.id == lead_id)
            .values(
                error_logs=_append_error_expr(entry),
                updated_at=func.now(),
            )
            .returning(Lead.id)
        )
        result = await self._session.execute(stmt)
        if not result.scalars().all():
            raise LeadNotFoundError(lead_id)

    async def get_many(self, ids: Sequence[uuid.UUID]) -> list[Lead]:
        """
        Fetch leads by id in one query.

        Ids that don't exist are left out of the result; no error is raised.
        """
        if not ids:
            return []

        stmt = select(Lead).where(Lead.id.in_(list(ids)))

        result = (await self._session.scalars(stmt)).all()

        return list(result)

    async def domains_by_id(self, ids: Collection[uuid.UUID]) -> dict[uuid.UUID, str]:
        """The domains of these leads; no query when there are none."""
        if not ids:
            return {}
        stmt = select(Lead.id, Lead.domain).where(Lead.id.in_(ids))
        return {id_: domain for id_, domain in await self._session.execute(stmt)}

    async def existing_domains(self, domains: Sequence[str]) -> set[str]:
        """Return which of these normalized domains already have a lead."""
        if not domains:
            return set()
        stmt = select(Lead.domain).where(Lead.domain.in_(list(dict.fromkeys(domains))))
        return set((await self._session.scalars(stmt)).all())

    async def pending_ids_for_run(self, run_id: uuid.UUID) -> list[uuid.UUID]:
        """
        Return ids of DISCOVERED leads in this run, oldest first.

        The order is stable: ties on created_at are broken by id.
        """
        stmt = (
            select(Lead.id)
            .where(Lead.run_id == run_id, Lead.status == LeadStatus.DISCOVERED)
            .order_by(Lead.created_at.asc(), Lead.id.asc())
        )
        return list((await self._session.scalars(stmt)).all())

    async def list_page(
        self,
        *,
        status: LeadStatus | None,
        min_score: int | None,
        limit: int,
        after: tuple[datetime, uuid.UUID] | None,
        run_id: uuid.UUID | None = None,
        contacts_status: ContactSearchStatus | None = None,
    ) -> list[Lead]:
        """
        Return leads newest first, up to limit + 1 rows.

        The extra row tells the caller that another page exists.
        When after is set, only leads strictly older than that
        (created_at, id) pair are returned.
        """
        stmt = (
            select(Lead)
            .order_by(Lead.created_at.desc(), Lead.id.desc())
            .limit(limit + 1)
        )
        stmt = _filtered(
            stmt,
            status=status,
            min_score=min_score,
            run_id=run_id,
            contacts_status=contacts_status,
        )
        if after is not None:
            stmt = stmt.where(tuple_(Lead.created_at, Lead.id) < after)

        return list((await self._session.scalars(stmt)).all())

    async def export_rows(
        self,
        *,
        status: LeadStatus | None,
        min_score: int | None,
        run_id: uuid.UUID | None,
        contacts_status: ContactSearchStatus | None,
        limit: int,
    ) -> list[RowMapping]:
        """
        Return up to ``limit`` matching leads for export, newest first.

        Only the exported values are read: single keys are taken out of the
        qualification as text, and error logs never leave the database.
        """
        original = aliased(Lead)
        stmt = _filtered(
            select(
                Lead.id.label("lead_id"),
                Lead.domain,
                Lead.status,
                Lead.ai_readiness_score,
                Lead.contacts_status,
                Lead.run_id,
                Lead.created_at,
                Lead.indexed_at,
                *(
                    Lead.qualification[key].astext.label(key)
                    for key in _EXPORTED_QUALIFICATION_KEYS
                ),
                # The checked count only, never the quote behind it.
                *(
                    Lead.qualification[key]["count"].astext.label(key)
                    for key in _EXPORTED_SIZES
                ),
                original.domain.label("possible_duplicate_of"),
            )
            .outerjoin(original, Lead.duplicate_of == original.id)
            .order_by(Lead.created_at.desc(), Lead.id.desc())
            .limit(limit),
            status=status,
            min_score=min_score,
            run_id=run_id,
            contacts_status=contacts_status,
        )
        return list((await self._session.execute(stmt)).mappings().all())

    async def indexed_after(
        self, after_id: uuid.UUID | None, *, limit: int
    ) -> list[Lead]:
        """One batch of INDEXED leads in id order, starting after ``after_id``."""
        stmt = (
            select(Lead)
            .where(Lead.status == LeadStatus.INDEXED)
            .order_by(Lead.id.asc())
            .limit(limit)
        )
        if after_id is not None:
            stmt = stmt.where(Lead.id > after_id)
        return list((await self._session.scalars(stmt)).all())

    async def count_in_status(self, status: LeadStatus) -> int:
        stmt = select(func.count()).select_from(Lead).where(Lead.status == status)
        return await self._session.scalar(stmt) or 0

    async def claim_stale(
        self,
        status: LeadStatus,
        *,
        older_than_s: int,
        limit: int,
        max_index_errors: int | None = None,
        min_attempts: int | None = None,
    ) -> list[tuple[uuid.UUID, int]]:
        """
        Claim stale non-terminal leads in a given status by bumping updated_at.

        Uses FOR UPDATE SKIP LOCKED so concurrent claims skip locked rows.
        Status is not changed.

        Raises:
            ValueError: if status is a terminal lead state.
        """
        if status in TERMINAL_LEAD_STATES:
            raise ValueError(f"cannot claim stale leads in terminal status {status}")

        query = select(Lead.id, Lead.attempt_count).where(
            Lead.status == status,
            text(
                "leads.updated_at < now() - make_interval(secs => :older_than_s)"
            ).bindparams(older_than_s=older_than_s),
        )
        if max_index_errors is not None:
            query = query.where(_index_error_count_sql() < max_index_errors)
        if min_attempts is not None:
            query = query.where(Lead.attempt_count >= min_attempts)
        cte = (
            query.order_by(Lead.updated_at.asc(), Lead.id.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
            .cte("cte")
        )

        stmt = (
            update(Lead)
            .where(Lead.id.in_(select(cte.c.id)))
            .values(updated_at=func.now())
            .returning(Lead.id, Lead.attempt_count)
            .execution_options(synchronize_session=False)
        )

        result = await self._session.execute(stmt)

        return [(lead_id, attempt_count) for lead_id, attempt_count in result.all()]

    async def count_index_capped(self, *, max_index_errors: int) -> int:
        """
        Count QUALIFIED leads that have reached the indexing error cap.
        """
        stmt = (
            select(func.count())
            .select_from(Lead)
            .where(
                Lead.status == LeadStatus.QUALIFIED,
                _index_error_count_sql() >= max_index_errors,
            )
        )
        return await self._session.scalar(stmt) or 0
