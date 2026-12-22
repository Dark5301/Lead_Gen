import uuid
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.clients.contacts import CandidateSearch
from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.domain.contacts import (
    ContactSearchStatus,
    ContactVerificationStatus,
)
from leadgen.domain.enums import LeadStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.personas import CONTACT_PERSONA, PersonaSpec
from leadgen.domain.schemas import ContactCandidate, NormalizedDomain
from leadgen.services.contacts import (
    delete_contact,
    enrich_contacts,
    list_contacts,
)

from .support import (
    FakeEnricher,
    FakeVerifier,
    build_deps,
    candidate,
    contacts_settings,
    seed_lead,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


def _candidates() -> list[ContactCandidate]:
    return [
        candidate("ceo@example.com", title="CEO", confidence=95, name="Ceo Person"),
        candidate("coo@example.com", title="COO", confidence=90, name="Coo Person"),
        candidate("cto@example.com", title="CTO", confidence=85, name="Cto Person"),
        candidate("info@example.com", title="CEO", confidence=99),
        candidate("low@example.com", title="CEO", confidence=10),
        candidate("outside@other.com", title="CEO", confidence=99),
        candidate("intern@example.com", title="Intern", confidence=99),
    ]


async def _pending(factory: Factory, run_id: uuid.UUID, **kwargs: object) -> uuid.UUID:
    lead_id = await seed_lead(factory, run_id, **kwargs)  # type: ignore[arg-type]
    async with session_scope(factory) as session:
        assert await ContactRepository(session).request(lead_id)
    return lead_id


async def test_qualified_lead_gets_ranked_verified_contacts(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    enricher = FakeEnricher(_candidates())
    verifier = FakeVerifier({"coo@example.com": ContactVerificationStatus.CATCH_ALL})
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=enricher,
        verifier=verifier,
    )

    outcome = await enrich_contacts(deps, lead_id)

    assert outcome.skipped is False
    assert outcome.status is ContactSearchStatus.FOUND
    assert outcome.saved_count == 3
    assert enricher.calls == 1
    async with session_scope(session_factory) as session:
        rows = await ContactRepository(session).list_for_lead(lead_id)
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.status == LeadStatus.QUALIFIED
    assert lead.contacts_status == ContactSearchStatus.FOUND
    assert [(r.rank, r.email) for r in rows] == [
        (1, "ceo@example.com"),
        (2, "cto@example.com"),
        (3, "coo@example.com"),
    ]
    by_email = {r.email: r for r in rows}
    assert by_email["ceo@example.com"].verification_status == (
        ContactVerificationStatus.VALID
    )
    assert by_email["coo@example.com"].verification_status == (
        ContactVerificationStatus.CATCH_ALL
    )
    assert all(r.verified_at is not None for r in rows)


@pytest.mark.parametrize(
    "stored",
    [
        None,
        {
            "mode": "sector",
            "sector": "Bearings",
            "region": "Ohio",
            "keywords": [],
            "company_size": "enterprise",
            "max_domains": 50,
        },
    ],
    ids=["seed-run", "old-enterprise-run"],
)
@pytest.mark.parametrize("operator", [False, True], ids=["automatic", "console"])
async def test_every_search_uses_the_small_business_persona(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    stored: dict[str, Any] | None,
    operator: bool,
) -> None:
    """LG-017-F1: whatever size the run was stored with, and whoever asks."""
    if stored is not None:
        async with session_scope(session_factory) as session:
            await session.execute(
                update(Run).where(Run.id == run_id).values(input_params=stored)
            )
    if operator:
        lead_id = await seed_lead(session_factory, run_id)
        async with session_scope(session_factory) as session:
            assert (
                await ContactRepository(session).request_operator(lead_id)
                == "requested"
            )
    else:
        lead_id = await _pending(session_factory, run_id)
    enricher = FakeEnricher(_candidates())
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=enricher,
        verifier=FakeVerifier(),
    )
    await enrich_contacts(deps, lead_id)
    assert enricher.personas == [CONTACT_PERSONA]


async def test_none_found_when_every_candidate_is_filtered(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher([candidate("info@example.com")]),
        verifier=FakeVerifier(),
    )
    outcome = await enrich_contacts(deps, lead_id)
    assert outcome.status is ContactSearchStatus.NONE_FOUND
    assert outcome.saved_count == 0


async def test_invalid_emails_are_dropped(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(_candidates()),
        verifier=FakeVerifier({"ceo@example.com": ContactVerificationStatus.INVALID}),
    )
    await enrich_contacts(deps, lead_id)
    async with session_scope(session_factory) as session:
        emails = [
            c.email for c in await ContactRepository(session).list_for_lead(lead_id)
        ]
    assert "ceo@example.com" not in emails


async def test_verifier_none_stores_everything_unverified(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(
        contacts_settings(worker_settings, verifier="none"),
        session_factory,
        enricher=FakeEnricher(_candidates()),
        verifier=None,
    )
    await enrich_contacts(deps, lead_id)
    async with session_scope(session_factory) as session:
        rows = await ContactRepository(session).list_for_lead(lead_id)
    assert rows
    assert all(
        r.verification_status == ContactVerificationStatus.UNVERIFIED for r in rows
    )
    assert all(r.verified_at is None for r in rows)


@pytest.mark.parametrize("status", [LeadStatus.DISQUALIFIED, LeadStatus.FAILED])
async def test_ineligible_leads_make_zero_provider_calls(
    worker_settings: Settings,
    session_factory: Factory,
    run_id: uuid.UUID,
    status: LeadStatus,
) -> None:
    lead_id = await seed_lead(session_factory, run_id, status=status)
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).request(lead_id) is False
    enricher = FakeEnricher(_candidates())
    deps = build_deps(
        contacts_settings(worker_settings), session_factory, enricher=enricher
    )
    outcome = await enrich_contacts(deps, lead_id)
    assert outcome.skipped is True
    assert enricher.calls == 0
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.contacts_status == ContactSearchStatus.NOT_REQUESTED


async def test_disabled_deps_skip_without_touching_the_database(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(worker_settings, session_factory, enricher=None)
    outcome = await enrich_contacts(deps, lead_id)
    assert outcome.skipped is True
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.contacts_status == ContactSearchStatus.PENDING
    assert lead.contacts_attempts == 0


async def test_rekick_on_found_is_skipped_with_zero_calls(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    enricher = FakeEnricher(_candidates())
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=enricher,
        verifier=FakeVerifier(),
    )
    await enrich_contacts(deps, lead_id)
    calls = enricher.calls
    again = await enrich_contacts(deps, lead_id)
    assert again.skipped is True
    assert enricher.calls == calls


async def test_replay_from_searching_gives_identical_rows(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(_candidates()),
        verifier=FakeVerifier(),
    )
    await enrich_contacts(deps, lead_id)
    async with session_scope(session_factory) as session:
        first = [
            (c.rank, c.email)
            for c in await ContactRepository(session).list_for_lead(lead_id)
        ]
        await session.execute(
            text("UPDATE leads SET contacts_status = 'SEARCHING' WHERE id = :id"),
            {"id": lead_id},
        )
    outcome = await enrich_contacts(deps, lead_id)
    assert outcome.skipped is False
    async with session_scope(session_factory) as session:
        second = [
            (c.rank, c.email)
            for c in await ContactRepository(session).list_for_lead(lead_id)
        ]
    assert first == second


async def test_provider_failure_leaves_the_search_in_flight(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    err = UpstreamError(
        service="contacts",
        retryable=True,
        status_code=503,
        error_type="HttpStatusError",
    )
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(errors=[err]),
    )
    with pytest.raises(UpstreamError):
        await enrich_contacts(deps, lead_id)
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.contacts_status == ContactSearchStatus.SEARCHING
    assert lead.contacts_attempts == 1


async def test_indexing_during_the_search_does_not_disturb_it(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)

    class _IndexingEnricher(FakeEnricher):
        async def find_candidates(
            self, domain: NormalizedDomain, *, persona: PersonaSpec
        ) -> CandidateSearch:
            async with session_scope(session_factory) as session:
                await session.execute(
                    text(
                        "UPDATE leads SET status = 'INDEXED', "
                        "qdrant_point_id = gen_random_uuid(), indexed_at = now() "
                        "WHERE id = :id"
                    ),
                    {"id": lead_id},
                )
            return await super().find_candidates(domain, persona=persona)

    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=_IndexingEnricher(_candidates()),
        verifier=FakeVerifier(),
    )
    outcome = await enrich_contacts(deps, lead_id)
    assert outcome.status is ContactSearchStatus.FOUND
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.status == LeadStatus.INDEXED
    assert lead.contacts_status == ContactSearchStatus.FOUND


async def test_contacts_search_on_an_already_indexed_lead(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id, status=LeadStatus.INDEXED)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(_candidates()),
        verifier=FakeVerifier(),
    )
    outcome = await enrich_contacts(deps, lead_id)
    assert outcome.status is ContactSearchStatus.FOUND
    async with session_scope(session_factory) as session:
        lead = await session.get(Lead, lead_id)
    assert lead is not None
    assert lead.status == LeadStatus.INDEXED


async def test_deleted_contact_is_suppressed_on_a_rerun(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await _pending(session_factory, run_id)
    deps = build_deps(
        contacts_settings(worker_settings),
        session_factory,
        enricher=FakeEnricher(_candidates()),
        verifier=FakeVerifier(),
    )
    await enrich_contacts(deps, lead_id)
    listing = await list_contacts(deps, lead_id)
    assert listing is not None
    victim = next(c for c in listing.items if c.rank == 1)
    assert await delete_contact(deps, lead_id, victim.id) is True
    assert await delete_contact(deps, lead_id, victim.id) is False

    async with session_scope(session_factory) as session:
        await session.execute(
            text("UPDATE leads SET contacts_status = 'SEARCHING' WHERE id = :id"),
            {"id": lead_id},
        )
    await enrich_contacts(deps, lead_id)
    final = await list_contacts(deps, lead_id)
    assert final is not None
    assert "ceo@example.com" not in [c.email for c in final.items]
    assert [c.rank for c in final.items] == [1, 2]


async def test_list_contacts_unknown_lead_is_none(
    worker_settings: Settings, session_factory: Factory
) -> None:
    deps = build_deps(worker_settings, session_factory, enricher=None)
    assert await list_contacts(deps, uuid.uuid4()) is None
