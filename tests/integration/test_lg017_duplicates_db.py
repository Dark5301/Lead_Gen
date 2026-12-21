"""LG-017 S2 B5: a possible duplicate is marked and never searched for on its own."""

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, SiteContact
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.duplicates import DuplicateRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.site_contacts import SiteContactRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus
from leadgen.services import qualification as service
from leadgen.services.assessment import assess_domain
from leadgen.services.deps import PipelineDeps
from leadgen.services.qualification import QualifyOutcome, enrich_and_qualify
from tests.integration.contacts_suite.support import QUALIFICATION
from tests.support.pipeline import (
    EVIDENCE,
    FakeSearch,
    QualifyModel,
    document,
    make_deps,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]

PHONE = "Phone: (330) 555-1234."
SAME_PHONE = "Call +1 330-555-1234 today."
NAME = "EPCO Sales LLC"


class Company:
    """One company's site and verdict."""

    def __init__(
        self, domain: str, name: str = "Other Supply", text: str = "", score: int = 8
    ) -> None:
        self.domain = domain
        self.name = name
        self.text = text
        self.score = score

    def deps(
        self, settings: Settings, factory: Factory, *, contacts: bool = True
    ) -> PipelineDeps:
        args = QUALIFICATION | {
            "company_name": self.name,
            "ai_readiness_score": self.score,
        }
        page = document(f"https://{self.domain}/about", f"{EVIDENCE}\n{self.text}")
        return make_deps(
            settings,
            factory,
            search=FakeSearch([page]),
            model=QualifyModel(args).build(),
            enricher=object() if contacts else None,
        )


class World:
    """Qualifies companies one after the other against the real database."""

    def __init__(self, settings: Settings, factory: Factory, run_id: uuid.UUID) -> None:
        self.settings = settings
        self.factory = factory
        self.run_id = run_id

    async def discover(self, domain: str) -> uuid.UUID:
        async with session_scope(self.factory) as session:
            inserted = await LeadRepository(session).insert_discovered(
                [domain], run_id=self.run_id
            )
        return inserted[domain]

    async def qualify(
        self, company: Company, *, contacts: bool = True
    ) -> tuple[Lead, QualifyOutcome]:
        lead_id = await self.discover(company.domain)
        outcome = await enrich_and_qualify(
            company.deps(self.settings, self.factory, contacts=contacts), lead_id
        )
        return await self.lead(lead_id), outcome

    async def lead(self, lead_id: uuid.UUID) -> Lead:
        async with session_scope(self.factory) as session:
            lead = await session.get(Lead, lead_id)
            assert lead is not None
            return lead

    async def phones(self, lead_id: uuid.UUID) -> list[str | None]:
        async with session_scope(self.factory) as session:
            return list(
                await session.scalars(
                    select(SiteContact.value).where(
                        SiteContact.lead_id == lead_id, SiteContact.kind == "phone"
                    )
                )
            )


@pytest.fixture
def world(
    worker_settings: Settings, session_factory: Factory, run_id: uuid.UUID
) -> World:
    return World(worker_settings, session_factory, run_id)


def _assert_normal(lead: Lead, outcome: QualifyOutcome) -> None:
    assert lead.status is LeadStatus.QUALIFIED
    assert lead.qualification is not None
    assert lead.ai_readiness_score == 8
    assert lead.duplicate_of is None
    assert lead.contacts_status is ContactSearchStatus.PENDING
    assert outcome.contacts_required is True
    assert outcome.index_required is True


def _assert_marked(lead: Lead, outcome: QualifyOutcome, original: Lead) -> None:
    assert lead.status is LeadStatus.QUALIFIED
    assert lead.duplicate_of == original.id
    assert lead.contacts_status is ContactSearchStatus.NOT_REQUESTED
    assert outcome.contacts_required is False
    # It is still a lead: only the paid search is skipped.
    assert outcome.index_required is True


@pytest.mark.parametrize(
    ("phone", "name", "link"),
    [
        (True, True, False),
        (True, False, True),
        (False, True, True),
        (True, True, True),
    ],
)
async def test_two_signals_mark_the_second_lead(
    world: World, phone: bool, name: bool, link: bool
) -> None:
    original, first = await world.qualify(Company("epco.co", NAME, PHONE))
    _assert_normal(original, first)

    words = [SAME_PHONE] * phone + ["Write to sales@epco.co."] * link
    lead, outcome = await world.qualify(
        Company("epco-sales.com", "Epco Sales" if name else "Hose Hut", " ".join(words))
    )

    _assert_marked(lead, outcome, original)


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("Hose Hut", SAME_PHONE),
        ("Epco Sales", "No phone here."),
        ("Hose Hut", "See www.epco.co."),
    ],
    ids=["phone", "name", "link"],
)
async def test_one_signal_is_not_enough(world: World, name: str, words: str) -> None:
    await world.qualify(Company("epco.co", NAME, PHONE))

    lead, outcome = await world.qualify(Company("epco-sales.com", name, words))

    _assert_normal(lead, outcome)


async def test_the_mark_is_set_when_contact_search_is_off(world: World) -> None:
    original, _ = await world.qualify(Company("epco.co", NAME, PHONE), contacts=False)

    lead, outcome = await world.qualify(
        Company("epco-sales.com", NAME, SAME_PHONE), contacts=False
    )

    _assert_marked(lead, outcome, original)


async def test_two_leads_that_qualify_together_give_one_search_and_one_mark(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    companies = [
        Company("epco.co", NAME, f"{PHONE} See epco-sales.com."),
        Company("epco-sales.com", NAME, f"{SAME_PHONE} See www.epco.co."),
    ]
    ids = [await world.discover(c.domain) for c in companies]
    # Both hold their verdict and wait here, so both transactions open together.
    barrier = asyncio.Barrier(2)

    async def assess_together(*args: Any, **kwargs: Any) -> Any:
        assessment = await assess_domain(*args, **kwargs)
        await barrier.wait()
        return assessment

    monkeypatch.setattr(service, "assess_domain", assess_together)

    outcomes = await asyncio.gather(
        *(
            enrich_and_qualify(c.deps(world.settings, world.factory), lead_id)
            for c, lead_id in zip(companies, ids, strict=True)
        )
    )

    leads = [await world.lead(lead_id) for lead_id in ids]
    assert sorted(o.contacts_required for o in outcomes) == [False, True]
    (marked,) = [lead for lead in leads if lead.duplicate_of is not None]
    (original,) = [lead for lead in leads if lead.duplicate_of is None]
    assert marked.duplicate_of == original.id
    assert marked.contacts_status is ContactSearchStatus.NOT_REQUESTED
    assert original.contacts_status is ContactSearchStatus.PENDING


async def test_a_disqualified_lead_is_never_an_original(world: World) -> None:
    other, _ = await world.qualify(Company("epco.co", NAME, PHONE, score=3))
    assert other.status is LeadStatus.DISQUALIFIED
    assert await world.phones(other.id) == []

    lead, outcome = await world.qualify(
        Company("epco-sales.com", NAME, f"{SAME_PHONE} See epco.co.")
    )

    _assert_normal(lead, outcome)


async def test_a_disqualified_lead_is_never_marked(world: World) -> None:
    await world.qualify(Company("epco.co", NAME, PHONE))

    lead, _ = await world.qualify(
        Company("epco-sales.com", NAME, f"{SAME_PHONE} See epco.co.", score=3)
    )

    assert lead.status is LeadStatus.DISQUALIFIED
    assert lead.duplicate_of is None


async def test_a_chain_points_to_the_first_lead(world: World) -> None:
    original, _ = await world.qualify(Company("epco.co", NAME, PHONE))
    second, _ = await world.qualify(
        Company("epco-sales.com", "Hut", f"{PHONE} epco.co")
    )
    assert second.duplicate_of == original.id

    # Shares two signals with the second lead and only the phone with the first.
    third, outcome = await world.qualify(
        Company("epco-third.com", "Third Co", f"{PHONE} See epco-sales.com.")
    )

    _assert_marked(third, outcome, original)


async def test_deleting_the_original_clears_the_mark(world: World) -> None:
    original, _ = await world.qualify(Company("epco.co", NAME, PHONE))
    marked, _ = await world.qualify(Company("epco-sales.com", NAME, PHONE))
    assert marked.duplicate_of == original.id

    async with session_scope(world.factory) as session:
        await session.execute(delete(Lead).where(Lead.id == original.id))

    assert (await world.lead(marked.id)).duplicate_of is None


async def test_a_lead_cannot_be_its_own_duplicate(world: World) -> None:
    lead_id = await world.discover("epco.co")

    with pytest.raises(IntegrityError, match="ck_leads_duplicate_of_other"):
        async with session_scope(world.factory) as session:
            await DuplicateRepository(session).mark(lead_id, lead_id)


# --- a failure never costs the verdict ------------------------------------------


async def _database_error(session: AsyncSession) -> None:
    """A real database error: without a savepoint it ends the transaction."""
    await session.execute(text("SELECT '330-555-1234'::int"))


@pytest.mark.parametrize("method", ["lock", "candidates", "mark"])
async def test_a_failing_lookup_keeps_the_verdict(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
) -> None:
    await world.qualify(Company("epco.co", NAME, PHONE))

    async def broken(self: DuplicateRepository, *_a: object, **_k: object) -> None:
        await _database_error(self._session)

    monkeypatch.setattr(DuplicateRepository, method, broken)
    lead, outcome = await world.qualify(Company("epco-sales.com", NAME, SAME_PHONE))

    _assert_normal(lead, outcome)
    assert await world.phones(lead.id) == ["+1 330-555-1234"]
    records = [r for r in caplog.records if "duplicate check skipped" in r.message]
    assert [r.message for r in records] == [
        f"duplicate check skipped lead_id={lead.id} error_type=DBAPIError"
    ]
    assert records[0].exc_info is None
    assert "330-555" not in caplog.text


async def test_failing_phone_rows_keep_the_verdict_and_the_mark(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    original, _ = await world.qualify(Company("epco.co", NAME, PHONE))

    async def broken(self: SiteContactRepository, *_a: object) -> None:
        await _database_error(self._session)

    monkeypatch.setattr(SiteContactRepository, "replace", broken)
    lead, outcome = await world.qualify(Company("epco-sales.com", NAME, SAME_PHONE))

    _assert_marked(lead, outcome, original)
    assert "site phones not saved" in caplog.text
    assert "330-555" not in caplog.text


async def test_the_phones_are_saved_with_the_verdict(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker dies before the website contacts: the next lead still matches."""

    async def nothing(*_a: object) -> None:
        return None

    monkeypatch.setattr(service, "capture_site_contacts", nothing)
    original, _ = await world.qualify(Company("epco.co", NAME, PHONE))
    assert await world.phones(original.id) == ["(330) 555-1234"]

    lead, outcome = await world.qualify(Company("epco-sales.com", NAME, SAME_PHONE))

    _assert_marked(lead, outcome, original)


# --- every path to a paid search ------------------------------------------------


async def test_only_the_operator_can_search_a_marked_lead(world: World) -> None:
    original, _ = await world.qualify(Company("epco.co", NAME, PHONE), contacts=False)
    marked, _ = await world.qualify(
        Company("epco-sales.com", NAME, PHONE), contacts=False
    )
    assert marked.duplicate_of == original.id

    async with session_scope(world.factory) as session:
        contacts = ContactRepository(session)
        assert await contacts.request(marked.id) is False
        assert await contacts.backfill_candidates(
            run_id=None, min_score=None, limit=10
        ) == [original.id]
        assert await contacts.request_many([marked.id, original.id]) == [original.id]
    assert (
        await world.lead(marked.id)
    ).contacts_status is ContactSearchStatus.NOT_REQUESTED

    async with session_scope(world.factory) as session:
        contacts = ContactRepository(session)
        assert await contacts.request_operator(marked.id) == "requested"
        assert await contacts.claim(marked.id) is not None
