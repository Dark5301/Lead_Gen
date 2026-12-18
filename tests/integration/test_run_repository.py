import uuid
from datetime import UTC, datetime
from typing import Final

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.db.engine import session_scope
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.errors import (
    InvalidTransitionError,
    RunNotFoundError,
    RunStaleStateError,
)
from leadgen.domain.schemas import (
    CompanyQualification,
    ErrorLogEntry,
    LeadCounts,
    QualificationResult,
    RunSummary,
    SectorRunRequest,
    SeedRunRequest,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]

_QUAL: Final = CompanyQualification(
    company_name="Acme",
    estimated_tech_maturity="Modern",
    ai_readiness_score=8,
    needs_automation=True,
    pain_points_detected=["Manual invoicing"],
    source_quotes=["We still invoice by hand."],
    personalized_pitch_angle="Automate invoicing.",
    reasoning="Manual processes visible.",
)
_RESULT: Final = QualificationResult(
    qualification=_QUAL,
    outcome=LeadStatus.QUALIFIED,
    prompt_version="v1",
    model_name="openai:gpt-4o-mini",
    context_sha256="a" * 64,
)


def _error_entry(msg: str = "boom") -> ErrorLogEntry:
    return ErrorLogEntry(
        at=datetime(2026, 11, 15, 12, 0, tzinfo=UTC),
        stage="discovery",
        error_type="UpstreamError",
        message=msg,
        retryable=False,
        attempt=1,
    )


async def test_create_and_get_seed_and_sector_runs(session_factory: Factory) -> None:
    seed_req = SeedRunRequest(mode="seed", seed_domains=["acme.com"])
    sector_req = SectorRunRequest(
        mode="sector",
        sector="logistics",
        region="US",
        keywords=["freight"],
    )

    async with session_scope(session_factory) as s:
        repo = RunRepository(s)
        seed_run = await repo.create(seed_req)
        sector_run = await repo.create(sector_req)

    assert seed_run.status is RunStatus.PENDING
    assert seed_run.started_at is None
    assert seed_run.finished_at is None
    assert seed_run.error is None

    async with session_scope(session_factory) as s:
        repo = RunRepository(s)
        fetched_seed = await repo.get(seed_run.id)
        fetched_sector = await repo.get(sector_run.id)
        missing = await repo.get(uuid.uuid4())

    assert fetched_seed is not None
    assert fetched_sector is not None
    assert missing is None
    seed_params = RunSummary.model_validate(fetched_seed).input_params
    sector_params = RunSummary.model_validate(fetched_sector).input_params
    assert seed_params.model_dump() == seed_req.model_dump()
    assert sector_params.model_dump() == sector_req.model_dump()


async def test_mark_running_sets_started_at_once_and_is_reentrant(
    session_factory: Factory,
) -> None:
    async with session_scope(session_factory) as s:
        run = await RunRepository(s).create(
            SeedRunRequest(mode="seed", seed_domains=["a.com"])
        )

    async with session_scope(session_factory) as s:
        first = await RunRepository(s).mark_running(run.id)
    assert first.status is RunStatus.RUNNING
    assert first.started_at is not None

    async with session_scope(session_factory) as s:
        second = await RunRepository(s).mark_running(run.id)
    assert second.status is RunStatus.RUNNING
    assert second.started_at == first.started_at


async def test_mark_completed_is_idempotent_and_terminal(
    session_factory: Factory,
) -> None:
    async with session_scope(session_factory) as s:
        run = await RunRepository(s).create(
            SeedRunRequest(mode="seed", seed_domains=["a.com"])
        )

    with pytest.raises(RunStaleStateError) as pending_err:
        async with session_scope(session_factory) as s:
            await RunRepository(s).mark_completed(run.id)
    assert pending_err.value.actual == RunStatus.PENDING
    assert pending_err.value.expected == frozenset({RunStatus.RUNNING})

    async with session_scope(session_factory) as s:
        await RunRepository(s).mark_running(run.id)

    async with session_scope(session_factory) as s:
        completed = await RunRepository(s).mark_completed(run.id)
    assert completed.status is RunStatus.COMPLETED
    assert completed.finished_at is not None

    async with session_scope(session_factory) as s:
        repeated = await RunRepository(s).mark_completed(run.id)
    assert repeated.status is RunStatus.COMPLETED
    assert repeated.finished_at == completed.finished_at

    with pytest.raises(RunStaleStateError) as stale:
        async with session_scope(session_factory) as s:
            await RunRepository(s).mark_running(run.id)
    assert stale.value.actual == RunStatus.COMPLETED


async def test_mark_failed_from_pending_and_running_and_not_found(
    session_factory: Factory,
) -> None:
    async with session_scope(session_factory) as s:
        repo = RunRepository(s)
        run_a = await repo.create(SeedRunRequest(mode="seed", seed_domains=["a.com"]))
        run_b = await repo.create(SeedRunRequest(mode="seed", seed_domains=["b.com"]))

    async with session_scope(session_factory) as s:
        failed_a = await RunRepository(s).mark_failed(run_a.id, _error_entry("first"))
    assert failed_a.status is RunStatus.FAILED
    assert failed_a.finished_at is not None
    assert failed_a.error is not None
    assert failed_a.error["message"] == "first"

    async with session_scope(session_factory) as s:
        await RunRepository(s).mark_running(run_b.id)
    async with session_scope(session_factory) as s:
        failed_b = await RunRepository(s).mark_failed(run_b.id, _error_entry("second"))
    assert failed_b.status is RunStatus.FAILED

    with pytest.raises(RunStaleStateError):
        async with session_scope(session_factory) as s:
            await RunRepository(s).mark_completed(run_a.id)

    missing_id = uuid.uuid4()
    with pytest.raises(RunNotFoundError) as missing:
        async with session_scope(session_factory) as s:
            await RunRepository(s).mark_running(missing_id)
    assert missing.value.run_id == missing_id


async def test_lead_counts_groups_by_status_and_isolates_runs(
    session_factory: Factory,
) -> None:
    async with session_scope(session_factory) as s:
        runs = RunRepository(s)
        run_a = await runs.create(SeedRunRequest(mode="seed", seed_domains=["a.com"]))
        run_b = await runs.create(SeedRunRequest(mode="seed", seed_domains=["b.com"]))

    async with session_scope(session_factory) as s:
        empty_counts = await RunRepository(s).lead_counts(run_a.id)
    assert empty_counts == LeadCounts(
        discovered=0,
        enriching=0,
        qualified=0,
        disqualified=0,
        indexed=0,
        failed=0,
    )

    async with session_scope(session_factory) as s:
        leads = LeadRepository(s)
        ids_a = await leads.insert_discovered(
            ["d1.com", "d2.com", "d3.com", "d4.com"], run_id=run_a.id
        )
        await leads.claim_for_enrichment(ids_a["d2.com"])
        await leads.claim_for_enrichment(ids_a["d3.com"])
        await leads.record_qualification(ids_a["d3.com"], _RESULT)
        await leads.mark_failed(ids_a["d4.com"], _error_entry("no evidence"))
        await leads.insert_discovered(["d1.com", "other.com"], run_id=run_b.id)

    async with session_scope(session_factory) as s:
        counts_a = await RunRepository(s).lead_counts(run_a.id)
        counts_b = await RunRepository(s).lead_counts(run_b.id)

    assert counts_a == LeadCounts(
        discovered=1,
        enriching=1,
        qualified=1,
        disqualified=0,
        indexed=0,
        failed=1,
    )
    assert counts_b == LeadCounts(
        discovered=1,
        enriching=0,
        qualified=0,
        disqualified=0,
        indexed=0,
        failed=0,
    )


async def test_cas_guards_and_invalid_transition(session_factory: Factory) -> None:
    async with session_scope(session_factory) as s:
        run = await RunRepository(s).create(
            SeedRunRequest(mode="seed", seed_domains=["a.com"])
        )

    with pytest.raises(ValueError, match="empty"):
        async with session_scope(session_factory) as s:
            await RunRepository(s)._cas(run.id, expected=[], new=RunStatus.RUNNING)

    with pytest.raises(ValueError, match="reserved"):
        async with session_scope(session_factory) as s:
            await RunRepository(s)._cas(
                run.id,
                expected={RunStatus.PENDING},
                new=RunStatus.RUNNING,
                values={"status": RunStatus.FAILED},
            )

    with pytest.raises(InvalidTransitionError):
        async with session_scope(session_factory) as s:
            await RunRepository(s)._cas(
                run.id,
                expected={RunStatus.COMPLETED},
                new=RunStatus.RUNNING,
            )
