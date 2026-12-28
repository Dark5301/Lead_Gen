"""Finished researches of leads, and the state of "Research again" (LG-020)."""

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from leadgen.db.models import Lead, LeadResearch
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.domain.company_research import ResearchMode, ResearchTrigger
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import (
    RESEARCH_AGAIN_LIMIT,
    RESEARCH_IN_FLIGHT,
    RESEARCH_REPLACE_FROM,
    LeadStatus,
    ResearchStatus,
    can_transition_research,
)
from leadgen.domain.errors import InvalidTransitionError
from leadgen.domain.research_schemas import ResearchRecord
from leadgen.domain.schemas import NormalizedDomain, QualificationResult

_LATEST: Final = (LeadResearch.created_at.desc(), LeadResearch.id.desc())


class ResearchRepository:
    """
    Database operations for finished researches.

    Never commits, rolls back, or closes the session; the caller owns the
    transaction. Never logs: rows hold claims and quotes from web pages.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        lead_id: uuid.UUID,
        *,
        trigger: ResearchTrigger,
        mode: ResearchMode,
        record: ResearchRecord | None,
        before: tuple[LeadStatus, int | None],
        after: tuple[LeadStatus, int | None],
    ) -> None:
        """
        One finished research. ``record`` is None in pages mode, which has no pieces;
        ``before`` and ``after`` are the status and the score of the lead.
        """
        values: dict[str, object] = {
            "lead_id": lead_id,
            "trigger": trigger,
            "mode": mode,
            "status_before": before[0],
            "score_before": before[1],
            "status_after": after[0],
            "score_after": after[1],
        }
        if record is not None:
            stored = record.model_dump(mode="json")
            tokens = record.tokens
            values |= {
                "pieces": stored["pieces"],
                "searches": stored["searches"],
                "domains": stored["domains"],
                "credits_used": record.credits_used,
                "credits_at_last_fact": record.credits_at_last_fact,
                "stop_reason": record.stop_reason,
                "model": record.model,
                "prompt_version": record.prompt_version,
                "research_input_tokens": tokens.research.input,
                "research_output_tokens": tokens.research.output,
                "check_model": tokens.checks.model,
                "check_input_tokens": tokens.checks.input,
                "check_output_tokens": tokens.checks.output,
            }
        await self._session.execute(insert(LeadResearch).values(**values))

    async def latest(self, lead_id: uuid.UUID) -> LeadResearch | None:
        return await self._session.scalar(
            select(LeadResearch)
            .where(LeadResearch.lead_id == lead_id)
            .order_by(*_LATEST)
            .limit(1)
        )


_LOCK_KEY: Final[str] = "leads:research-again"

type ResearchAgainRequest = Literal[
    "requested", "in_flight", "contacts_in_flight", "not_finished", "full", "missing"
]


@dataclass(frozen=True, slots=True)
class ResearchAgain:
    """One lead that waits for new research, or has it running."""

    lead_id: uuid.UUID
    research_id: uuid.UUID
    domain: NormalizedDomain
    status: LeadStatus
    duplicate_of: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class ReplacedResult:
    """What the lead was in the moment its result was replaced."""

    status: LeadStatus
    score: int | None


class ResearchAgainRepository:
    """
    The small state "Research again" keeps on a lead: IDLE, WAITING, RUNNING, FAILED.

    The lead's own status does not move until ``replace_result``. Never commits,
    rolls back, or closes the session; the caller owns the transaction. Every write
    sets both ``updated_at`` and ``research_updated_at``.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _move(
        self,
        lead_id: uuid.UUID,
        *,
        expected: Collection[ResearchStatus],
        new: ResearchStatus,
        only: uuid.UUID | None = None,
        **values: Any,
    ) -> bool:
        """
        Change the state if it is an expected one, and only of the research ``only``
        when given; False when nothing changed.
        """
        for status in expected:
            if status != new and not can_transition_research(status, new):
                raise InvalidTransitionError(
                    f"illegal research transition {status} -> {new}"
                )
        stmt = (
            update(Lead)
            .where(Lead.id == lead_id, Lead.research_status.in_(list(expected)))
            .values(
                research_status=new,
                research_updated_at=func.now(),
                updated_at=func.now(),
                **values,
            )
            .returning(Lead.id)
            .execution_options(synchronize_session=False)
        )
        if only is not None:
            stmt = stmt.where(Lead.research_id == only)
        return await self._session.scalar(stmt) is not None

    async def request(self, lead_id: uuid.UUID) -> ResearchAgainRequest:
        """
        Let a finished lead wait for new research.

        One lock for the whole app, so clicks that arrive together cannot pass the
        limit; the lead's contact lock, so no contact search can start in between.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": _LOCK_KEY},
        )
        await ContactRepository(self._session).lock_lead(lead_id)
        row = (
            await self._session.execute(
                select(Lead.status, Lead.research_status, Lead.contacts_status)
                .where(Lead.id == lead_id)
                .with_for_update()
            )
        ).one_or_none()
        if row is None:
            return "missing"
        status, research_status, contacts_status = row
        if research_status in RESEARCH_IN_FLIGHT:
            return "in_flight"
        if status not in RESEARCH_REPLACE_FROM:
            return "not_finished"
        if contacts_status in (
            ContactSearchStatus.PENDING,
            ContactSearchStatus.SEARCHING,
        ):
            # A lead that stops qualifying would leave that search stuck.
            return "contacts_in_flight"
        if len(await self.in_flight()) >= RESEARCH_AGAIN_LIMIT:
            return "full"
        await self._move(
            lead_id,
            expected={ResearchStatus.IDLE, ResearchStatus.FAILED},
            new=ResearchStatus.WAITING,
            research_id=uuid.uuid4(),
            research_attempts=0,
            research_error_type=None,
        )
        return "requested"

    async def in_flight(self) -> list[tuple[uuid.UUID, str, ResearchStatus]]:
        """(id, domain, state) of every lead that waits or runs, oldest first."""
        rows = await self._session.execute(
            select(Lead.id, Lead.domain, Lead.research_status)
            .where(Lead.research_status.in_(list(RESEARCH_IN_FLIGHT)))
            .order_by(Lead.research_updated_at.asc(), Lead.id.asc())
        )
        return [(id_, domain, status) for id_, domain, status in rows]

    async def find(self, lead_id: uuid.UUID) -> ResearchAgain | None:
        """The lead when it waits or runs, otherwise None."""
        row = (
            await self._session.execute(
                select(
                    Lead.id,
                    Lead.research_id,
                    Lead.domain,
                    Lead.status,
                    Lead.duplicate_of,
                ).where(
                    Lead.id == lead_id,
                    Lead.research_status.in_(list(RESEARCH_IN_FLIGHT)),
                )
            )
        ).one_or_none()
        if row is None or row.research_id is None:
            return None
        return ResearchAgain(
            lead_id=row.id,
            research_id=row.research_id,
            domain=row.domain,
            status=row.status,
            duplicate_of=row.duplicate_of,
        )

    async def claim(self, found: ResearchAgain, *, retry: bool) -> bool:
        """
        Move WAITING to RUNNING and count the attempt.

        Only a retry of the same task may go on with a RUNNING lead: a second message
        for it must not pay for the same research twice.
        """
        expected = {ResearchStatus.WAITING}
        if retry:
            expected.add(ResearchStatus.RUNNING)
        return await self._move(
            found.lead_id,
            expected=expected,
            new=ResearchStatus.RUNNING,
            only=found.research_id,
            research_attempts=Lead.research_attempts + 1,
        )

    async def fail(self, lead_id: uuid.UUID, error_type: str) -> bool:
        """The attempt failed; the old result stays as it is."""
        return await self._move(
            lead_id,
            expected=RESEARCH_IN_FLIGHT,
            new=ResearchStatus.FAILED,
            research_error_type=error_type,
        )

    async def replace_result(
        self, found: ResearchAgain, result: QualificationResult
    ) -> ReplacedResult | None:
        """
        Put the new verdict in place of the old one and end the research.

        This bypasses ``LEAD_TRANSITIONS`` on purpose, see ``RESEARCH_REPLACE_FROM``.
        The lead leaves the search index with it: a lead that still qualifies is
        QUALIFIED until it is indexed again. Returns None, writing nothing, when this
        research is no longer the lead's running one.
        """
        previous = (
            await self._session.execute(
                select(Lead.status, Lead.ai_readiness_score)
                .where(
                    Lead.id == found.lead_id,
                    Lead.status.in_(list(RESEARCH_REPLACE_FROM)),
                    Lead.research_status == ResearchStatus.RUNNING,
                    Lead.research_id == found.research_id,
                )
                .with_for_update()
            )
        ).one_or_none()
        if previous is None:
            return None
        await self._move(
            found.lead_id,
            expected={ResearchStatus.RUNNING},
            new=ResearchStatus.IDLE,
            only=found.research_id,
            research_error_type=None,
            status=result.outcome,
            qualification=result.qualification.model_dump(mode="json"),
            ai_readiness_score=result.qualification.ai_readiness_score,
            prompt_version=result.prompt_version,
            model_name=result.model_name,
            context_sha256=result.context_sha256,
            qdrant_point_id=None,
            indexed_at=None,
        )
        return ReplacedResult(*previous)

    async def _stale(
        self, status: ResearchStatus, *, older_than_s: int, limit: int
    ) -> list[tuple[uuid.UUID, int]]:
        rows = await self._session.execute(
            select(Lead.id, Lead.research_attempts)
            .where(
                Lead.research_status == status,
                text(
                    "leads.research_updated_at"
                    " < now() - make_interval(secs => :older_than_s)"
                ).bindparams(older_than_s=older_than_s),
            )
            .order_by(Lead.research_updated_at.asc(), Lead.id.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return [(id_, attempts) for id_, attempts in rows]

    async def recover_running(
        self, *, older_than_s: int, limit: int, max_attempts: int
    ) -> tuple[list[uuid.UUID], int]:
        """
        Leads whose worker is lost wait again, or fail after ``max_attempts``.

        Returns the ids that wait again and how many failed.
        """
        waiting: list[uuid.UUID] = []
        failed = 0
        for lead_id, attempts in await self._stale(
            ResearchStatus.RUNNING, older_than_s=older_than_s, limit=limit
        ):
            if attempts >= max_attempts:
                failed += await self.fail(lead_id, "LeaseExhausted")
            elif await self._move(
                lead_id,
                expected={ResearchStatus.RUNNING},
                new=ResearchStatus.WAITING,
            ):
                waiting.append(lead_id)
        return waiting, failed

    async def claim_waiting(self, *, older_than_s: int, limit: int) -> list[uuid.UUID]:
        """Leads that waited long enough to be started again; their wait restarts."""
        stale = await self._stale(
            ResearchStatus.WAITING, older_than_s=older_than_s, limit=limit
        )
        return [
            lead_id
            for lead_id, _ in stale
            if await self._move(
                lead_id,
                expected={ResearchStatus.WAITING},
                new=ResearchStatus.WAITING,
            )
        ]


__all__ = [
    "ReplacedResult",
    "ResearchAgain",
    "ResearchAgainRepository",
    "ResearchAgainRequest",
    "ResearchRepository",
]
