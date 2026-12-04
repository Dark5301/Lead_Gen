import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import Lead, Run
from leadgen.domain.enums import (
    TERMINAL_RUN_STATES,
    LeadStatus,
    RunStatus,
    can_transition_run,
)
from leadgen.domain.errors import (
    InvalidTransitionError,
    RunNotFoundError,
    RunStaleStateError,
)
from leadgen.domain.schemas import (
    RUN_CREATE_ADAPTER,
    ErrorLogEntry,
    LeadCounts,
    SectorRunRequest,
    SeedRunRequest,
)


class RunRepository:
    """
    Database operations for runs.

    Never commits, rolls back, or closes the session;
    the caller owns the transaction.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _cas(
        self,
        run_id: uuid.UUID,
        *,
        expected: Collection[RunStatus],
        new: RunStatus,
        values: Mapping[str, Any] | None = None,
        allow_reentry: bool = False,
    ) -> Run:
        """
        Change a run's status only if it is still in an expected status.

        Staying in the same status is refused unless allow_reentry is True.

        Raises:
            ValueError: if expected is empty or values sets status/updated_at.
            InvalidTransitionError: if a transition is not allowed.
            RunNotFoundError: if no run has this id.
            RunStaleStateError: if the run is not in an expected status.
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
            if not can_transition_run(status, new):
                raise InvalidTransitionError(
                    f"illegal transition from {status} to {new}"
                )

        stmt = (
            update(Run)
            .where(
                Run.id == run_id,
                Run.status.in_(list(expected)),
            )
            .values(
                status=new,
                updated_at=func.now(),
                **extra,
            )
            .returning(Run)
            .execution_options(synchronize_session=False, populate_existing=True)
        )

        run = (await self._session.scalars(stmt)).one_or_none()
        if run is not None:
            return run

        # Zero rows matched: find out why (runs only on this failure path).
        actual = await self._session.scalar(select(Run.status).where(Run.id == run_id))
        if actual is None:
            raise RunNotFoundError(run_id)
        raise RunStaleStateError(run_id, frozenset(expected), actual)

    async def create(self, request: SeedRunRequest | SectorRunRequest) -> Run:
        """Insert a new PENDING run that stores the request, and return it."""
        run = Run(
            status=RunStatus.PENDING,
            input_params=RUN_CREATE_ADAPTER.dump_python(request, mode="json"),
        )
        self._session.add(run)
        await self._session.flush()
        return run

    async def get(self, run_id: uuid.UUID) -> Run | None:
        """Return the run with this id, or None. Always reads fresh values."""
        return await self._session.get(Run, run_id, populate_existing=True)

    async def mark_running(self, run_id: uuid.UUID) -> Run:
        """
        Move a run from PENDING to RUNNING and set started_at once.

        A run already RUNNING can be marked again (a retry); started_at keeps
        its first value.

        Raises:
            RunNotFoundError: if no run has this id.
            RunStaleStateError: if the run is already COMPLETED or FAILED.
        """
        return await self._cas(
            run_id,
            expected={RunStatus.PENDING, RunStatus.RUNNING},
            new=RunStatus.RUNNING,
            values={"started_at": func.coalesce(Run.started_at, func.now())},
            allow_reentry=True,
        )

    async def mark_failed(self, run_id: uuid.UUID, entry: ErrorLogEntry) -> Run:
        """
        Move a run to FAILED and store why.

        Raises:
            RunNotFoundError: if no run has this id.
            RunStaleStateError: if the run is already COMPLETED or FAILED.
        """
        return await self._cas(
            run_id,
            expected={RunStatus.PENDING, RunStatus.RUNNING},
            new=RunStatus.FAILED,
            values={
                "error": entry.model_dump(mode="json"),
                "finished_at": func.now(),
            },
        )

    async def mark_completed(self, run_id: uuid.UUID) -> Run:
        """
        Move a run from RUNNING to COMPLETED and set finished_at.

        Safe to repeat: if the run is already COMPLETED, it is returned
        unchanged.

        Raises:
            RunNotFoundError: if no run has this id.
            RunStaleStateError: if the run is not RUNNING (and not already
                COMPLETED).
        """
        try:
            return await self._cas(
                run_id,
                expected={RunStatus.RUNNING},
                new=RunStatus.COMPLETED,
                values={"finished_at": func.now()},
            )
        except RunStaleStateError as err:
            if err.actual == RunStatus.COMPLETED:
                run = await self.get(run_id)
                if run is None:
                    raise RunNotFoundError(run_id) from err
                return run
            raise

    async def lead_counts(self, run_id: uuid.UUID) -> LeadCounts:
        """
        Count this run's leads by status.

        A lead belongs to the run that first discovered its domain. If a later
        run finds the same domain, that lead is not re-attributed to the later
        run, so it is not counted here.
        """
        stmt = (
            select(Lead.status, func.count())
            .where(Lead.run_id == run_id)
            .group_by(Lead.status)
        )
        result = await self._session.execute(stmt)
        counts: dict[LeadStatus, int] = {row[0]: row[1] for row in result.all()}
        return LeadCounts.from_mapping(counts)

    async def list_page(
        self,
        *,
        status: RunStatus | None,
        limit: int,
        after: tuple[datetime, uuid.UUID] | None,
    ) -> list[Run]:
        """
        Return runs newest first, up to limit + 1 rows.

        The extra row tells the caller that another page exists.
        """
        stmt = (
            select(Run).order_by(Run.created_at.desc(), Run.id.desc()).limit(limit + 1)
        )
        if status is not None:
            stmt = stmt.where(Run.status == status)
        if after is not None:
            stmt = stmt.where(tuple_(Run.created_at, Run.id) < after)
        return list((await self._session.scalars(stmt)).all())

    async def lead_counts_many(
        self, run_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, LeadCounts]:
        """Count leads by status for many runs with one grouped query."""
        counts: dict[uuid.UUID, dict[LeadStatus, int]] = {
            run_id: {} for run_id in run_ids
        }
        if counts:
            stmt = (
                select(Lead.run_id, Lead.status, func.count())
                .where(Lead.run_id.in_(list(counts)))
                .group_by(Lead.run_id, Lead.status)
            )
            for run_id, status, count in (await self._session.execute(stmt)).all():
                if run_id is not None:
                    counts[run_id][status] = count
        return {
            run_id: LeadCounts.from_mapping(by_status)
            for run_id, by_status in counts.items()
        }

    async def claim_stale(
        self,
        statuses: frozenset[RunStatus],
        *,
        older_than_s: int,
        limit: int,
    ) -> list[uuid.UUID]:
        """
        Claim stale non-terminal runs in the given statuses by bumping updated_at.

        Uses FOR UPDATE SKIP LOCKED so concurrent claims skip locked rows.
        Status is not changed.

        Raises:
            ValueError: if statuses is empty or contains any terminal run state.
        """
        if not statuses or statuses & TERMINAL_RUN_STATES:
            raise ValueError(
                "statuses must be non-empty and contain only non-terminal run states"
            )

        cte = (
            select(Run.id)
            .where(
                Run.status.in_(list(statuses)),
                text(
                    "runs.updated_at < now() - make_interval(secs => :older_than_s)"
                ).bindparams(older_than_s=older_than_s),
            )
            .order_by(Run.updated_at.asc(), Run.id.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
            .cte("cte")
        )

        stmt = (
            update(Run)
            .where(Run.id.in_(select(cte.c.id)))
            .values(updated_at=func.now())
            .returning(Run.id)
            .execution_options(synchronize_session=False)
        )

        return list((await self._session.scalars(stmt)).all())
