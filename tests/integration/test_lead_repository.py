import asyncio
import uuid
from datetime import UTC, datetime
from typing import Final

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import (
    InvalidTransitionError,
    LeadNotFoundError,
    StaleStateError,
)
from leadgen.domain.schemas import (
    CompanyQualification,
    ErrorLogEntry,
    LeadDetail,
    LeadRead,
    QualificationResult,
    QualificationView,
    RunSummary,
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
    personalized_pitch_angle="Automate the invoicing workflow.",
    reasoning="Manual processes are visible on the website.",
)
_RESULT: Final = QualificationResult(
    qualification=_QUAL,
    outcome=LeadStatus.QUALIFIED,
    prompt_version="v1",
    model_name="openai:gpt-4o-mini",
    context_sha256="a" * 64,
)
_DISQUALIFIED: Final = QualificationResult(
    qualification=_QUAL,
    outcome=LeadStatus.DISQUALIFIED,
    prompt_version="v1",
    model_name="openai:gpt-4o-mini",
    context_sha256="b" * 64,
)


async def _seed(
    factory: Factory, run_id: uuid.UUID, domain: str = "acme.com"
) -> uuid.UUID:
    async with session_scope(factory) as s:
        inserted = await LeadRepository(s).insert_discovered([domain], run_id=run_id)
    return inserted[domain]


async def _claim(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as s:
        return await LeadRepository(s).claim_for_enrichment(lead_id)


async def _qualify(
    factory: Factory,
    lead_id: uuid.UUID,
    result: QualificationResult = _RESULT,
) -> Lead:
    async with session_scope(factory) as s:
        return await LeadRepository(s).record_qualification(lead_id, result)


async def _index(factory: Factory, lead_id: uuid.UUID, point_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as s:
        return await LeadRepository(s).mark_indexed(lead_id, qdrant_point_id=point_id)


def _entry(n: int) -> ErrorLogEntry:
    return ErrorLogEntry(
        at=datetime(2026, 10, 18, 10, 0, tzinfo=UTC),
        stage="enrichment",
        error_type="Timeout",
        message=f"try {n}",
        retryable=True,
        attempt=n,
    )


async def _fail_inside_scope(factory: Factory, run_id: uuid.UUID) -> None:
    async with session_scope(factory) as s:
        await LeadRepository(s).insert_discovered(["rollback.com"], run_id=run_id)
        raise RuntimeError("abort")


async def test_insert_returns_only_new_domains(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    async with session_scope(session_factory) as s:
        first = await LeadRepository(s).insert_discovered(
            ["a.com", "b.com", "a.com"], run_id=run_id
        )
    async with session_scope(session_factory) as s:
        second = await LeadRepository(s).insert_discovered(
            ["a.com", "b.com", "c.com"], run_id=run_id
        )
    assert set(first) == {"a.com", "b.com"}
    assert set(second) == {"c.com"}


async def test_insert_spans_chunks(session_factory: Factory, run_id: uuid.UUID) -> None:
    domains = [f"co{i}.example" for i in range(2500)]
    async with session_scope(session_factory) as s:
        mapping = await LeadRepository(s).insert_discovered(domains, run_id=run_id)
    assert len(mapping) == 2500
    assert len(set(mapping.values())) == 2500


async def test_insert_rejects_unnormalized_domain(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    with pytest.raises(IntegrityError):
        async with session_scope(session_factory) as s:
            await LeadRepository(s).insert_discovered(
                ["https://Acme.COM"], run_id=run_id
            )


async def test_claim_is_reentrant_and_counts_attempts(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    for expected_attempt in (1, 2):
        lead = await _claim(session_factory, lead_id)
        assert lead.status is LeadStatus.ENRICHING
        assert lead.attempt_count == expected_attempt


async def test_stale_and_not_found_are_distinct(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    await _qualify(session_factory, lead_id)

    with pytest.raises(StaleStateError) as stale:
        await _claim(session_factory, lead_id)
    assert stale.value.lead_id == lead_id
    assert stale.value.actual == LeadStatus.QUALIFIED
    assert stale.value.expected == frozenset(
        {LeadStatus.DISCOVERED, LeadStatus.ENRICHING}
    )

    missing_id = uuid.uuid4()
    with pytest.raises(LeadNotFoundError) as missing:
        await _claim(session_factory, missing_id)
    assert missing.value.lead_id == missing_id


async def test_qualification_single_winner_under_race(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    results = await asyncio.gather(
        _qualify(session_factory, lead_id),
        _qualify(session_factory, lead_id),
        return_exceptions=True,
    )
    assert sum(isinstance(r, Lead) for r in results) == 1
    assert sum(isinstance(r, StaleStateError) for r in results) == 1


async def test_mark_indexed_is_idempotent(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    await _qualify(session_factory, lead_id)
    point_id = uuid.uuid5(uuid.NAMESPACE_URL, "acme.com")
    for _ in range(2):
        lead = await _index(session_factory, lead_id, point_id)
        assert lead.status is LeadStatus.INDEXED
        assert lead.indexed_at is not None
    with pytest.raises(StaleStateError):
        await _index(session_factory, lead_id, uuid.uuid4())


async def test_mark_failed_and_terminal_is_stale(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    async with session_scope(session_factory) as s:
        lead = await LeadRepository(s).mark_failed(lead_id, _entry(1))
    assert lead.status is LeadStatus.FAILED
    assert len(lead.error_logs) == 1
    assert lead.error_logs[0]["message"] == "try 1"
    with pytest.raises(StaleStateError):
        async with session_scope(session_factory) as s:
            await LeadRepository(s).mark_failed(lead_id, _entry(2))
    async with session_scope(session_factory) as s:
        logs = await s.scalar(select(Lead.error_logs).where(Lead.id == lead_id))
    assert logs is not None
    assert len(logs) == 1
    assert logs[0]["message"] == "try 1"


async def test_record_qualification_persists_derived_score(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    lead = await _qualify(session_factory, lead_id)
    assert lead.status is LeadStatus.QUALIFIED
    assert lead.ai_readiness_score == _QUAL.ai_readiness_score == 8
    assert CompanyQualification.model_validate(lead.qualification) == _QUAL
    assert lead.prompt_version == _RESULT.prompt_version
    assert lead.model_name == _RESULT.model_name
    assert lead.context_sha256 == _RESULT.context_sha256


async def test_record_qualification_disqualified_outcome(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    lead = await _qualify(session_factory, lead_id, _DISQUALIFIED)
    assert lead.status is LeadStatus.DISQUALIFIED
    assert lead.context_sha256 == _DISQUALIFIED.context_sha256


async def test_lead_read_and_detail_from_orm(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    await _qualify(session_factory, lead_id)
    async with session_scope(session_factory) as s:
        repo = LeadRepository(s)
        await repo.append_error(lead_id, _entry(1))
        await repo.append_error(lead_id, _entry(2))
    async with session_scope(session_factory) as s:
        lead = await s.get(Lead, lead_id)
        assert lead is not None
        read = LeadRead.model_validate(lead)
        detail = LeadDetail.model_validate(lead)
    assert read.status is LeadStatus.QUALIFIED
    assert read.qualification == QualificationView.model_validate(
        _QUAL.model_dump(mode="json")
    )
    assert detail.attempt_count == 1
    assert len(detail.error_logs) == 2
    assert detail.error_logs[0].at.tzinfo is not None


async def test_run_summary_from_orm(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    async with session_scope(session_factory) as s:
        run = await s.get(Run, run_id)
        assert run is not None
        summary = RunSummary.model_validate(run)
    assert summary.input_params.mode == "seed"
    assert summary.error is None


async def test_append_error_stores_objects_in_order(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    async with session_scope(session_factory) as s:
        repo = LeadRepository(s)
        await repo.append_error(lead_id, _entry(1))
        await repo.append_error(lead_id, _entry(2))
    async with session_scope(session_factory) as s:
        row = (
            await s.execute(
                text(
                    "SELECT jsonb_typeof(error_logs -> -1), "
                    "jsonb_array_length(error_logs) FROM leads WHERE id = :id"
                ),
                {"id": lead_id},
            )
        ).one()
        logs = await s.scalar(select(Lead.error_logs).where(Lead.id == lead_id))
    assert tuple(row) == ("object", 2)
    assert logs is not None
    assert [e["message"] for e in logs] == ["try 1", "try 2"]


async def test_append_error_unknown_lead_raises_not_found(
    session_factory: Factory,
) -> None:
    with pytest.raises(LeadNotFoundError):
        async with session_scope(session_factory) as s:
            await LeadRepository(s).append_error(uuid.uuid4(), _entry(1))


async def test_cas_refuses_same_status_without_reentry(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    with pytest.raises(InvalidTransitionError):
        async with session_scope(session_factory) as s:
            await LeadRepository(s)._cas(
                lead_id, expected={LeadStatus.ENRICHING}, new=LeadStatus.ENRICHING
            )


async def test_cas_rejects_reserved_columns(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    await _claim(session_factory, lead_id)
    with pytest.raises(ValueError, match="reserved"):
        async with session_scope(session_factory) as s:
            await LeadRepository(s)._cas(
                lead_id,
                expected={LeadStatus.ENRICHING},
                new=LeadStatus.QUALIFIED,
                values={"status": LeadStatus.FAILED},
            )


async def test_cas_advances_updated_at(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _seed(session_factory, run_id)
    async with session_scope(session_factory) as s:
        before = await s.scalar(select(Lead.updated_at).where(Lead.id == lead_id))
    assert before is not None
    after = await _claim(session_factory, lead_id)
    assert after.updated_at > before


async def test_session_scope_rolls_back_on_error(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    with pytest.raises(RuntimeError, match="abort"):
        await _fail_inside_scope(session_factory, run_id)
    async with session_scope(session_factory) as s:
        retry = await LeadRepository(s).insert_discovered(
            ["rollback.com"], run_id=run_id
        )
    assert set(retry) == {"rollback.com"}
