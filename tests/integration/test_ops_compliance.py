"""LG-011 I15: disqualifiers and excluded domains."""

import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.config.settings import PipelineConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.runs import RunRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import NoValidDomainsError
from leadgen.domain.schemas import MAX_ERROR_MESSAGE_CHARS, SeedRunRequest
from leadgen.services.discovery import discover_run
from leadgen.services.qualification import enrich_and_qualify
from leadgen.services.runs import create_run
from tests.integration.contacts_suite.support import (
    FakeEnricher,
    contacts_settings,
    seed_lead,
)
from tests.support.pipeline import (
    EVIDENCE,
    FakeSearch,
    QualifyModel,
    document,
    make_deps,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


def _with_pipeline(settings: Settings, **values: Any) -> Settings:
    return settings.model_copy(update={"pipeline": PipelineConfig(**values)})


async def _lead(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        return lead


async def test_a_disqualified_lead_fails_without_model_or_contacts(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, domain="acme.com", status=LeadStatus.DISCOVERED
    )
    enricher = FakeEnricher()
    deps = make_deps(
        _with_pipeline(
            contacts_settings(worker_settings),
            disqualifier_tokens=("no solicitation",),
        ),
        session_factory,
        search=FakeSearch(
            [document("https://acme.com/legal", f"{EVIDENCE} No-solicitation!")]
        ),
        enricher=enricher,
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.FAILED
    assert not outcome.index_required
    assert not outcome.contacts_required
    assert outcome.agent_requests == 0
    assert enricher.calls == 0
    lead = await _lead(session_factory, lead_id)
    assert lead.contacts_status is ContactSearchStatus.NOT_REQUESTED
    [entry] = lead.error_logs
    assert entry["error_type"] == "ComplianceExcluded"
    assert entry["stage"] == "enrichment"
    assert entry["retryable"] is False
    assert entry["message"] == "disqualifier tokens: no solicitation"


async def test_the_message_lists_matched_tokens_in_config_order(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, domain="acme.com", status=LeadStatus.DISCOVERED
    )
    deps = make_deps(
        _with_pipeline(
            worker_settings,
            disqualifier_tokens=("zebra farm", "never mentioned", "acme"),
        ),
        session_factory,
        search=FakeSearch(
            [document("https://acme.com/", f"{EVIDENCE} Acme runs a zebra farm.")]
        ),
    )

    await enrich_and_qualify(deps, lead_id)

    [entry] = (await _lead(session_factory, lead_id)).error_logs
    assert entry["message"] == "disqualifier tokens: zebra farm, acme"


async def test_a_very_long_token_list_still_fails_the_lead_cleanly(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, domain="acme.com", status=LeadStatus.DISCOVERED
    )
    tokens = tuple(f"token{n:02d} " + "x" * 32 for n in range(50))
    deps = make_deps(
        _with_pipeline(worker_settings, disqualifier_tokens=tokens),
        session_factory,
        search=FakeSearch(
            [document("https://acme.com/", f"{EVIDENCE} {' '.join(tokens)}")]
        ),
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.FAILED
    [entry] = (await _lead(session_factory, lead_id)).error_logs
    assert len(entry["message"]) == MAX_ERROR_MESSAGE_CHARS


async def test_third_party_pages_do_not_disqualify(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    qual_args: dict[str, Any],
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, domain="acme.com", status=LeadStatus.DISCOVERED
    )
    model = QualifyModel({**qual_args, "ai_readiness_score": 9})
    deps = make_deps(
        _with_pipeline(worker_settings, disqualifier_tokens=("no solicitation",)),
        session_factory,
        search=FakeSearch(
            [
                document("https://acme.com/about"),
                document("https://news.example.org/a", "Acme: no solicitation"),
            ]
        ),
        model=model.build(),
    )

    outcome = await enrich_and_qualify(deps, lead_id)

    assert outcome.status is LeadStatus.QUALIFIED
    assert model.calls == 1


async def test_excluded_seeds_are_rejected_at_creation(
    worker_settings: Settings, session_factory: Factory
) -> None:
    deps = make_deps(
        _with_pipeline(worker_settings, exclude_domains=("blocked.com",)),
        session_factory,
    )

    created = await create_run(
        deps,
        SeedRunRequest(
            mode="seed",
            seed_domains=["https://shop.blocked.com/x", "acme.com", "nonsense"],
        ),
    )

    assert created.accepted_count == 1
    assert set(created.rejected_inputs) == {"https://shop.blocked.com/x", "nonsense"}

    with pytest.raises(NoValidDomainsError) as info:
        await create_run(
            deps, SeedRunRequest(mode="seed", seed_domains=["blocked.com"])
        )
    assert info.value.rejected == ["blocked.com"]
    async with session_scope(session_factory) as session:
        assert await session.scalar(select(func.count()).select_from(Run)) == 1


async def test_an_exclusion_added_later_still_applies(
    worker_settings: Settings, session_factory: Factory
) -> None:
    request = SeedRunRequest(mode="seed", seed_domains=["blocked.com", "acme.com"])
    created = await create_run(make_deps(worker_settings, session_factory), request)
    later = make_deps(
        _with_pipeline(worker_settings, exclude_domains=("blocked.com",)),
        session_factory,
    )

    outcome = await discover_run(later, created.run_id)

    assert outcome.inserted == 1
    async with session_scope(session_factory) as session:
        domains = (await session.scalars(select(Lead.domain))).all()
    assert list(domains) == ["acme.com"]


async def test_platform_domains_are_never_seeds(
    worker_settings: Settings, session_factory: Factory
) -> None:
    deps = make_deps(worker_settings, session_factory)

    created = await create_run(
        deps, SeedRunRequest(mode="seed", seed_domains=["linkedin.com", "acme.com"])
    )
    outcome = await discover_run(deps, created.run_id)

    assert created.accepted_count == 1
    assert created.rejected_inputs == ["linkedin.com"]
    assert outcome.inserted == 1
    async with session_scope(session_factory) as session:
        assert (await session.scalars(select(Lead.domain))).all() == ["acme.com"]


async def test_only_platform_seeds_are_refused(
    worker_settings: Settings, session_factory: Factory
) -> None:
    deps = make_deps(worker_settings, session_factory)

    with pytest.raises(NoValidDomainsError) as info:
        await create_run(
            deps,
            SeedRunRequest(mode="seed", seed_domains=["linkedin.com", "github.com"]),
        )

    assert info.value.rejected == ["linkedin.com", "github.com"]


async def test_discovery_drops_platform_seeds_from_a_stored_run(
    worker_settings: Settings, session_factory: Factory
) -> None:
    # Stored before platforms were refused at creation.
    async with session_scope(session_factory) as session:
        run = await RunRepository(session).create(
            SeedRunRequest(mode="seed", seed_domains=["linkedin.com", "acme.com"])
        )

    outcome = await discover_run(make_deps(worker_settings, session_factory), run.id)

    assert outcome.inserted == 1
