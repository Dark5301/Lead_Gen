import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.db.engine import session_scope
from leadgen.db.models import Contact, Lead
from leadgen.db.repositories.contacts import ContactRepository, sha256_hex
from leadgen.domain.contacts import (
    ContactProvider,
    ContactSearchStatus,
    ContactSeniority,
    ContactVerificationStatus,
)
from leadgen.domain.enums import LeadStatus
from leadgen.domain.schemas import ErrorLogEntry, VerifiedContact

from .support import seed_lead

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


def _verified(email: str, *, tier: int = 1) -> VerifiedContact:
    return VerifiedContact(
        full_name="Jane Doe",
        title="CEO",
        seniority=ContactSeniority.C_LEVEL,
        persona_tier=tier,
        email=email,
        phone=None,
        linkedin_url=None,
        verification_status=ContactVerificationStatus.VALID,
        source_provider=ContactProvider.HUNTER,
        provider_confidence=90,
        verified_at=datetime.now(UTC),
    )


def _error(attempt: int = 1) -> ErrorLogEntry:
    return ErrorLogEntry(
        at=datetime.now(UTC),
        stage="contacts",
        error_type="Boom",
        message="redacted",
        retryable=False,
        attempt=attempt,
    )


async def _state(factory: Factory, lead_id: uuid.UUID) -> Lead:
    async with session_scope(factory) as session:
        lead = await session.get(Lead, lead_id)
        assert lead is not None
        await session.refresh(lead)
        return lead


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (LeadStatus.QUALIFIED, True),
        (LeadStatus.INDEXED, True),
        (LeadStatus.DISQUALIFIED, False),
        (LeadStatus.FAILED, False),
        (LeadStatus.DISCOVERED, False),
    ],
)
async def test_request_only_for_qualified_or_indexed(
    session_factory: Factory, run_id: uuid.UUID, status: LeadStatus, expected: bool
) -> None:
    lead_id = await seed_lead(session_factory, run_id, status=status)
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).request(lead_id) is expected
    lead = await _state(session_factory, lead_id)
    assert lead.contacts_status == (
        ContactSearchStatus.PENDING if expected else ContactSearchStatus.NOT_REQUESTED
    )


async def test_request_is_idempotent(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).request(lead_id) is True
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).request(lead_id) is False


async def test_claim_counts_attempts_and_reads_company_size(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory,
        run_id,
        contacts_status=ContactSearchStatus.PENDING,
        company_size="enterprise",
    )
    async with session_scope(session_factory) as session:
        first = await ContactRepository(session).claim(lead_id)
    assert first is not None
    assert first.domain == "example.com"
    assert first.company_size == "enterprise"
    assert first.attempt == 1
    async with session_scope(session_factory) as session:
        second = await ContactRepository(session).claim(lead_id)
    assert second is not None
    assert second.attempt == 2
    lead = await _state(session_factory, lead_id)
    assert lead.contacts_status == ContactSearchStatus.SEARCHING
    assert lead.contacts_attempts == 2


@pytest.mark.parametrize(
    "state",
    [
        ContactSearchStatus.NOT_REQUESTED,
        ContactSearchStatus.FOUND,
        ContactSearchStatus.NONE_FOUND,
        ContactSearchStatus.FAILED,
    ],
)
async def test_claim_refuses_other_states(
    session_factory: Factory, run_id: uuid.UUID, state: ContactSearchStatus
) -> None:
    lead_id = await seed_lead(session_factory, run_id, contacts_status=state)
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).claim(lead_id) is None
    assert (await _state(session_factory, lead_id)).contacts_attempts == 0


async def test_claim_unknown_company_size_is_none(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory,
        run_id,
        contacts_status=ContactSearchStatus.PENDING,
        company_size="gigantic",
    )
    async with session_scope(session_factory) as session:
        claim = await ContactRepository(session).claim(lead_id)
    assert claim is not None
    assert claim.company_size is None


async def test_complete_saves_ranked_rows_and_replay_replaces_them(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.SEARCHING
    )
    rows = [_verified("a@example.com"), _verified("b@example.com", tier=2)]
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).complete(lead_id, rows) is True
    async with session_scope(session_factory) as session:
        saved = await ContactRepository(session).list_for_lead(lead_id)
    assert [(c.rank, c.email) for c in saved] == [
        (1, "a@example.com"),
        (2, "b@example.com"),
    ]
    assert (
        await _state(session_factory, lead_id)
    ).contacts_status == ContactSearchStatus.FOUND

    # A replay after FOUND is refused and writes nothing.
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).complete(lead_id, rows[:1]) is False
    async with session_scope(session_factory) as session:
        assert len(await ContactRepository(session).list_for_lead(lead_id)) == 2


async def test_complete_replaces_rows_left_by_an_earlier_attempt(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.SEARCHING
    )
    async with session_scope(session_factory) as session:
        session.add(
            Contact(
                lead_id=lead_id,
                full_name="Old Row",
                title="CEO",
                seniority=ContactSeniority.OWNER,
                persona_tier=1,
                email="old@example.com",
                verification_status=ContactVerificationStatus.UNVERIFIED,
                source_provider=ContactProvider.HUNTER,
                rank=1,
            )
        )
    async with session_scope(session_factory) as session:
        await ContactRepository(session).complete(
            lead_id, [_verified("new@example.com")]
        )
    async with session_scope(session_factory) as session:
        saved = await ContactRepository(session).list_for_lead(lead_id)
    assert [c.email for c in saved] == ["new@example.com"]


async def test_complete_with_no_contacts_is_none_found(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.SEARCHING
    )
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).complete(lead_id, []) is True
    assert (
        await _state(session_factory, lead_id)
    ).contacts_status == ContactSearchStatus.NONE_FOUND


async def test_complete_requires_searching(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.PENDING
    )
    async with session_scope(session_factory) as session:
        assert (
            await ContactRepository(session).complete(
                lead_id, [_verified("a@example.com")]
            )
            is False
        )
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).list_for_lead(lead_id) == []


async def test_fail_sets_failed_and_appends_error_in_one_step(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.SEARCHING
    )
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).fail(lead_id, _error()) is True
    lead = await _state(session_factory, lead_id)
    assert lead.contacts_status == ContactSearchStatus.FAILED
    assert lead.status == LeadStatus.QUALIFIED
    assert len(lead.error_logs) == 1
    assert lead.error_logs[0]["stage"] == "contacts"
    assert lead.error_logs[0]["message"] == "redacted"

    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).fail(lead_id, _error()) is False
    assert len((await _state(session_factory, lead_id)).error_logs) == 1


async def test_writes_bump_both_timestamps(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(session_factory, run_id)
    before = await _state(session_factory, lead_id)
    await asyncio.sleep(0.05)
    async with session_scope(session_factory) as session:
        await ContactRepository(session).request(lead_id)
    after = await _state(session_factory, lead_id)
    assert after.updated_at > before.updated_at
    assert after.contacts_updated_at > before.contacts_updated_at


async def test_claim_stale_selects_old_rows_and_bumps_them(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    old = await seed_lead(
        session_factory,
        run_id,
        domain="old.example.com",
        contacts_status=ContactSearchStatus.PENDING,
    )
    fresh = await seed_lead(
        session_factory,
        run_id,
        domain="fresh.example.com",
        contacts_status=ContactSearchStatus.PENDING,
    )
    other_state = await seed_lead(
        session_factory,
        run_id,
        domain="searching.example.com",
        contacts_status=ContactSearchStatus.SEARCHING,
    )
    async with session_scope(session_factory) as session:
        await session.execute(
            text(
                "UPDATE leads SET contacts_updated_at = now() - interval '2 hours' "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": [old, other_state]},
        )
    async with session_scope(session_factory) as session:
        claimed = await ContactRepository(session).claim_stale(
            ContactSearchStatus.PENDING, older_than_s=300, limit=10
        )
    assert [lead_id for lead_id, _ in claimed] == [old]
    assert fresh not in [lead_id for lead_id, _ in claimed]

    # Claiming bumped contacts_updated_at, so a second sweep finds nothing.
    async with session_scope(session_factory) as session:
        again = await ContactRepository(session).claim_stale(
            ContactSearchStatus.PENDING, older_than_s=300, limit=10
        )
    assert again == []


async def test_claim_stale_rejects_other_statuses(session_factory: Factory) -> None:
    async with session_scope(session_factory) as session:
        with pytest.raises(ValueError, match="cannot claim"):
            await ContactRepository(session).claim_stale(
                ContactSearchStatus.FOUND, older_than_s=300, limit=1
            )


async def test_claim_stale_skips_locked_rows(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.PENDING
    )
    async with session_scope(session_factory) as session:
        await session.execute(
            text("UPDATE leads SET contacts_updated_at = now() - interval '2 hours'")
        )
    async with session_factory() as holder:
        await holder.execute(
            select(Lead.id).where(Lead.id == lead_id).with_for_update()
        )
        async with session_scope(session_factory) as session:
            claimed = await ContactRepository(session).claim_stale(
                ContactSearchStatus.PENDING, older_than_s=300, limit=10
            )
        assert claimed == []
        await holder.rollback()


async def test_delete_contact_returns_digest_and_suppress_is_idempotent(
    session_factory: Factory, run_id: uuid.UUID
) -> None:
    lead_id = await seed_lead(
        session_factory, run_id, contacts_status=ContactSearchStatus.SEARCHING
    )
    async with session_scope(session_factory) as session:
        await ContactRepository(session).complete(lead_id, [_verified("a@example.com")])
    async with session_scope(session_factory) as session:
        (row,) = await ContactRepository(session).list_for_lead(lead_id)
        contact_id = row.id

    async with session_scope(session_factory) as session:
        repo = ContactRepository(session)
        assert await repo.delete_contact(uuid.uuid4(), contact_id) is None
        digest = await repo.delete_contact(lead_id, contact_id)
        assert digest == sha256_hex("a@example.com")
        await repo.suppress(digest)
        await repo.suppress(digest)
        assert await repo.suppressed_among({digest, sha256_hex("b@example.com")}) == {
            digest
        }
        assert await repo.suppressed_among(set()) == set()
    async with session_scope(session_factory) as session:
        assert await ContactRepository(session).list_for_lead(lead_id) == []
