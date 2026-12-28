"""LG-020 B5: "Research again" from every status, its limit, index and recovery."""

import asyncio
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq import Context

from leadgen.agents.site_people import build_site_people_agent
from leadgen.clients.qdrant import lead_point_id
from leadgen.config.settings import ApiConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, LeadResearch, SiteContact
from leadgen.db.repositories.contacts import ContactRepository
from leadgen.db.repositories.leads import LeadRepository
from leadgen.db.repositories.research import (
    ResearchAgainRepository,
    ResearchAgainRequest,
)
from leadgen.db.repositories.site_contacts import SiteContactRepository
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import RESEARCH_AGAIN_LIMIT, LeadStatus, ResearchStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.site_contacts import SiteContactItem
from leadgen.services.deps import PipelineDeps
from leadgen.services.indexing import index_lead
from leadgen.services.research_again import (
    ResearchAgainOutcome,
    request_research_again,
    research_again,
)
from leadgen.workers.exceptions import TerminalTaskError
from leadgen.workers.names import TASK_CONTACTS, TASK_INDEX, TASK_RESEARCH_AGAIN
from leadgen.workers.tasks.research_again import research_again_task
from leadgen.workers.tasks.sweeper import sweep_stale
from tests.integration.contacts_suite.support import fake_context, seed_lead
from tests.support.infra import MemoryRedis, UnlimitedBudget
from tests.support.pipeline import MemoryQdrant, RecordingBroker, api_client
from tests.support.research import (
    Checker,
    FakeProbe,
    FakeRobots,
    FakeWeb,
    Script,
    ScriptedAgent,
    agent_deps,
    agent_settings,
    busy,
    homepage,
    page,
    turn,
    verdict,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
QUOTE = "Email your list and we price it by hand"
PHONE = "Call (330) 555-0142."
_KEY = "k" * 32
FINISHED = (
    LeadStatus.QUALIFIED,
    LeadStatus.INDEXED,
    LeadStatus.DISQUALIFIED,
    LeadStatus.FAILED,
)
OLD_CONTACT = SiteContactItem(
    kind="email", source_url="https://acme.com/contact", value="sales@acme.com"
)


class NoCredits(UnlimitedBudget):
    async def is_exhausted(self, meter: Any, need: int = 1) -> bool:
        return bool(meter == "tavily" and need > 0)


class World:
    """One finished lead, acme.com, and everything around it."""

    def __init__(self, factory: Factory, run_id: uuid.UUID) -> None:
        self.factory = factory
        self.run_id = run_id
        self.redis = MemoryRedis()
        self.qdrant = MemoryQdrant()
        self.qdrant.collections["qualified_leads"] = {}
        self.broker = RecordingBroker()
        self.web = FakeWeb(pages=[page("https://acme.com/quote", f"{QUOTE}. {PHONE}")])
        self.probe = FakeProbe(homepage({"/quote": "Request a Quote"}, "Acme Supply"))

    def deps(
        self,
        scoring: Sequence[Script] = (),
        script: Sequence[Script] | None = None,
        *,
        settings: Settings | None = None,
        contacts: bool = True,
        people: bool = False,
        **more: Any,
    ) -> PipelineDeps:
        settings = settings or agent_settings()
        return agent_deps(
            settings,
            session_factory=self.factory,
            agent=ScriptedAgent([turn()] if script is None else script),
            checker=Checker(),
            scorer=ScriptedAgent(scoring),
            web=self.web,
            robots=FakeRobots(),
            host_probe=self.probe,
            redis=cast("Redis", self.redis),
            store=self.qdrant.store(),
            enricher=object() if contacts else None,
            site_people_agent=(
                build_site_people_agent(settings.llm, "people prompt")
                if people
                else None
            ),
            **more,
        )

    async def seed(self, status: LeadStatus, **fields: Any) -> uuid.UUID:
        lead_id = await seed_lead(
            self.factory, self.run_id, domain="acme.com", status=status
        )
        if fields:
            async with session_scope(self.factory) as session:
                await session.execute(
                    update(Lead).where(Lead.id == lead_id).values(**fields)
                )
        if status is LeadStatus.INDEXED:
            point = lead_point_id("acme.com")
            self.qdrant.collections["qualified_leads"][point] = cast("Any", "old")
        return lead_id

    async def click(self, lead_id: uuid.UUID) -> ResearchAgainRequest:
        return await request_research_again(self.deps(), lead_id)

    async def again(
        self, lead_id: uuid.UUID, deps: PipelineDeps
    ) -> ResearchAgainOutcome:
        assert await self.click(lead_id) == "requested"
        return await research_again(deps, lead_id)

    async def task(
        self, lead_id: uuid.UUID, deps: PipelineDeps, *, retries: int = 0
    ) -> None:
        context = fake_context(retries=retries, task_name=TASK_RESEARCH_AGAIN)
        cast("Any", context).broker = self.broker
        await research_again_task(str(lead_id), context, deps)

    async def lead(self, lead_id: uuid.UUID) -> Lead:
        async with session_scope(self.factory) as session:
            lead = await session.get(Lead, lead_id)
            assert lead is not None
            return lead

    async def rows(self, lead_id: uuid.UUID) -> list[LeadResearch]:
        async with session_scope(self.factory) as session:
            return list(
                await session.scalars(
                    select(LeadResearch).where(LeadResearch.lead_id == lead_id)
                )
            )

    async def site_values(self, lead_id: uuid.UUID) -> set[str | None]:
        async with session_scope(self.factory) as session:
            return set(
                await session.scalars(
                    select(SiteContact.value).where(SiteContact.lead_id == lead_id)
                )
            )

    async def give_old_contact(self, lead_id: uuid.UUID) -> None:
        async with session_scope(self.factory) as session:
            await SiteContactRepository(session).replace(lead_id, [OLD_CONTACT])

    def points(self) -> dict[uuid.UUID, Any]:
        points: dict[uuid.UUID, Any] = dict(self.qdrant.collections["qualified_leads"])
        return points

    def kicked(self) -> list[str]:
        return [message.task_name for message in self.broker.sent]


@pytest.fixture
def world(session_factory: Factory, run_id: uuid.UUID) -> World:
    return World(session_factory, run_id)


GOOD = verdict(QUOTE, 1, ai_readiness_score=9)
BAD = verdict(QUOTE, 1, ai_readiness_score=2, needs_automation=False)


# --- the state table ------------------------------------------------------------


@pytest.mark.parametrize("status", FINISHED)
async def test_a_lead_that_qualifies_is_replaced_and_indexed_again(
    world: World, status: LeadStatus
) -> None:
    lead_id = await world.seed(status)
    before = await world.lead(lead_id)
    assert await world.click(lead_id) == "requested"
    waiting = await world.lead(lead_id)
    # Until the new result is ready the old one is all there is.
    assert waiting.status is status
    assert waiting.qualification == before.qualification
    assert waiting.research_status is ResearchStatus.WAITING

    deps = world.deps([GOOD])
    await world.task(lead_id, deps)

    lead = await world.lead(lead_id)
    assert (lead.status, lead.ai_readiness_score) == (LeadStatus.QUALIFIED, 9)
    assert (lead.research_status, lead.research_error_type) == (
        ResearchStatus.IDLE,
        None,
    )
    assert (lead.indexed_at, lead.qdrant_point_id) == (None, None)
    [row] = await world.rows(lead_id)
    assert (row.trigger, row.status_before, row.status_after) == (
        "again",
        status,
        "QUALIFIED",
    )
    assert (row.score_before, row.score_after) == (before.ai_readiness_score, 9)
    first_time = status in (LeadStatus.DISQUALIFIED, LeadStatus.FAILED)
    assert world.kicked() == [TASK_INDEX, *([TASK_CONTACTS] if first_time else [])]
    assert lead.contacts_status is (
        ContactSearchStatus.PENDING if first_time else ContactSearchStatus.NOT_REQUESTED
    )
    assert world.redis.data == {}

    await index_lead(deps, lead_id)
    assert (await world.lead(lead_id)).status is LeadStatus.INDEXED
    assert world.points()[lead_point_id("acme.com")].ai_readiness_score == 9


@pytest.mark.parametrize("status", FINISHED)
async def test_a_lead_that_does_not_qualify_leaves_the_index(
    world: World, status: LeadStatus
) -> None:
    lead_id = await world.seed(status)
    await world.give_old_contact(lead_id)
    assert await world.click(lead_id) == "requested"

    await world.task(lead_id, world.deps([BAD]))

    lead = await world.lead(lead_id)
    assert (lead.status, lead.ai_readiness_score) == (LeadStatus.DISQUALIFIED, 2)
    assert (lead.indexed_at, lead.qdrant_point_id) == (None, None)
    assert lead.contacts_status is ContactSearchStatus.NOT_REQUESTED
    assert world.points() == {}
    assert world.kicked() == []
    assert await world.site_values(lead_id) == {"sales@acme.com"}


async def test_a_point_that_cannot_be_deleted_changes_nothing(world: World) -> None:
    lead_id = await world.seed(LeadStatus.INDEXED)
    deps = world.deps([BAD])

    async def broken(domain: str) -> None:
        raise UpstreamError(
            service="qdrant", retryable=True, status_code=None, error_type="Down"
        )

    cast("Any", deps.vector_store).delete_lead = broken
    outcome = await world.again(lead_id, deps)

    assert outcome.status is LeadStatus.DISQUALIFIED
    assert (await world.lead(lead_id)).status is LeadStatus.DISQUALIFIED


@pytest.mark.parametrize("status", FINISHED)
async def test_the_old_result_survives_a_site_that_refuses(
    world: World, status: LeadStatus
) -> None:
    lead_id = await world.seed(status)
    before = await world.lead(lead_id)
    points = dict(world.points())
    world.probe.result = homepage(status=403)
    assert await world.click(lead_id) == "requested"

    await world.task(lead_id, world.deps())

    lead = await world.lead(lead_id)
    assert (lead.research_status, lead.research_error_type) == (
        ResearchStatus.FAILED,
        "SiteRefused",
    )
    for name in (
        "status",
        "qualification",
        "ai_readiness_score",
        "indexed_at",
        "qdrant_point_id",
        "error_logs",
        "contacts_status",
    ):
        assert getattr(lead, name) == getattr(before, name)
    assert world.points() == points
    assert await world.rows(lead_id) == []
    # It can be tried again right away.
    assert await world.click(lead_id) == "requested"


async def test_a_model_that_stays_away_fails_only_the_attempt(world: World) -> None:
    lead_id = await world.seed(LeadStatus.INDEXED)
    assert await world.click(lead_id) == "requested"
    first = world.deps([busy()])
    with pytest.raises(UpstreamError):
        await world.task(lead_id, first)
    assert (await world.lead(lead_id)).research_status is ResearchStatus.RUNNING
    paid = list(world.web.calls)

    last = first.settings.worker.max_retries - 1
    with pytest.raises(TerminalTaskError):
        await world.task(lead_id, world.deps([busy()], []), retries=last)

    lead = await world.lead(lead_id)
    assert lead.status is LeadStatus.INDEXED
    assert lead.research_status is ResearchStatus.FAILED
    assert lead.research_error_type
    assert lead.error_logs == []
    # The retry only scored again.
    assert world.web.calls == paid


async def test_pages_mode_stores_the_old_and_the_new_score(world: World) -> None:
    lead_id = await world.seed(LeadStatus.DISQUALIFIED)
    deps = world.deps([GOOD], settings=agent_settings(research={"mode": "pages"}))

    outcome = await world.again(lead_id, deps)

    assert outcome.status is LeadStatus.QUALIFIED
    [row] = await world.rows(lead_id)
    assert (row.mode, row.pieces, row.credits_used) == ("pages", None, None)
    assert (row.score_before, row.score_after) == (8, 9)


# --- contacts and duplicates ----------------------------------------------------


@pytest.mark.parametrize(
    "status", [LeadStatus.QUALIFIED, LeadStatus.INDEXED, LeadStatus.DISQUALIFIED]
)
@pytest.mark.parametrize(
    "made", [ContactSearchStatus.FOUND, ContactSearchStatus.NONE_FOUND]
)
async def test_a_contact_search_is_never_made_twice(
    world: World, status: LeadStatus, made: ContactSearchStatus
) -> None:
    lead_id = await world.seed(status, contacts_status=made)

    outcome = await world.again(lead_id, world.deps([GOOD]))

    assert not outcome.contacts_required
    assert (await world.lead(lead_id)).contacts_status is made


async def _older_twin(world: World) -> uuid.UUID:
    """A qualified lead with the same phone number and the same name."""
    twin = await seed_lead(world.factory, world.run_id, domain="acme-old.com")
    async with session_scope(world.factory) as session:
        lead = await session.get(Lead, twin)
        assert lead is not None
        assert lead.qualification is not None
        lead.qualification = lead.qualification | {"company_name": "Acme Supply"}
        await SiteContactRepository(session).replace(
            twin,
            [
                SiteContactItem(
                    kind="phone",
                    source_url="https://acme-old.com/",
                    value="+13305550142",
                )
            ],
        )
    return twin


@pytest.mark.parametrize("status", [LeadStatus.DISQUALIFIED, LeadStatus.FAILED])
async def test_a_first_qualification_goes_through_the_duplicate_check(
    world: World, status: LeadStatus
) -> None:
    twin = await _older_twin(world)
    lead_id = await world.seed(status)

    outcome = await world.again(lead_id, world.deps([GOOD]))

    lead = await world.lead(lead_id)
    assert lead.duplicate_of == twin
    assert not outcome.contacts_required
    assert lead.contacts_status is ContactSearchStatus.NOT_REQUESTED
    # Its phone is there for the next lead to be compared with.
    assert len(await world.site_values(lead_id)) == 1


async def test_the_duplicate_check_never_costs_old_website_contacts(
    world: World,
) -> None:
    lead_id = await world.seed(LeadStatus.DISQUALIFIED)
    await world.give_old_contact(lead_id)

    outcome = await world.again(lead_id, world.deps([GOOD]))

    assert outcome.has_site_contacts
    assert await world.site_values(lead_id) == {"sales@acme.com"}


async def test_a_mark_that_is_set_never_changes(world: World) -> None:
    await _older_twin(world)
    other = await seed_lead(world.factory, world.run_id, domain="other.com")
    lead_id = await world.seed(LeadStatus.DISQUALIFIED, duplicate_of=other)

    outcome = await world.again(lead_id, world.deps([GOOD]))

    assert (await world.lead(lead_id)).duplicate_of == other
    assert not outcome.contacts_required


@pytest.mark.parametrize("status", [LeadStatus.QUALIFIED, LeadStatus.INDEXED])
async def test_a_lead_that_qualified_before_is_not_checked_again(
    world: World, status: LeadStatus
) -> None:
    await _older_twin(world)
    lead_id = await world.seed(status)

    await world.again(lead_id, world.deps([GOOD]))

    assert (await world.lead(lead_id)).duplicate_of is None


async def test_website_contacts_are_replaced_when_everything_worked(
    world: World,
) -> None:
    lead_id = await world.seed(LeadStatus.QUALIFIED)
    await world.give_old_contact(lead_id)
    assert await world.click(lead_id) == "requested"

    await world.task(lead_id, world.deps([GOOD, {"people": []}], people=True))

    assert await world.site_values(lead_id) == {
        "(330) 555-0142",
        "https://acme.com/quote",
    }


@pytest.mark.parametrize("case", ["failed", "off"])
async def test_website_contacts_stay_when_the_people_search_did_not_work(
    world: World, case: str
) -> None:
    lead_id = await world.seed(LeadStatus.QUALIFIED)
    await world.give_old_contact(lead_id)
    assert await world.click(lead_id) == "requested"

    people = case == "failed"
    scoring: list[Script] = [GOOD, busy()] if people else [GOOD]
    await world.task(lead_id, world.deps(scoring, people=people))

    assert await world.site_values(lead_id) == {"sales@acme.com"}


# --- who may ask ------------------------------------------------------------------


async def test_the_answers_to_a_click(world: World) -> None:
    lead_id = await world.seed(LeadStatus.QUALIFIED)
    fresh = await seed_lead(
        world.factory, world.run_id, domain="fresh.com", status=LeadStatus.DISCOVERED
    )
    searching = await seed_lead(
        world.factory,
        world.run_id,
        domain="searching.com",
        contacts_status=ContactSearchStatus.PENDING,
    )

    assert await world.click(lead_id) == "requested"
    assert await world.click(lead_id) == "in_flight"
    assert await world.click(fresh) == "not_finished"
    assert await world.click(searching) == "contacts_in_flight"
    assert await world.click(uuid.uuid4()) == "missing"

    async with session_scope(world.factory) as session:
        contacts = ContactRepository(session)
        assert await contacts.request_operator(lead_id) == "researching"
        assert await contacts.request_many([lead_id]) == []
        assert lead_id not in await contacts.backfill_candidates(
            run_id=None, min_score=None, limit=100
        )


async def _seed_many(world: World, count: int) -> list[uuid.UUID]:
    return [
        await seed_lead(world.factory, world.run_id, domain=f"lead{n}.com")
        for n in range(count)
    ]


async def test_clicks_that_arrive_together_never_pass_the_limit(world: World) -> None:
    ids = await _seed_many(world, RESEARCH_AGAIN_LIMIT + 5)

    answers = await asyncio.gather(*(world.click(lead_id) for lead_id in ids))

    assert answers.count("requested") == RESEARCH_AGAIN_LIMIT
    assert answers.count("full") == 5


async def test_two_clicks_on_one_lead_start_one_research(world: World) -> None:
    lead_id = await world.seed(LeadStatus.QUALIFIED)

    answers = await asyncio.gather(world.click(lead_id), world.click(lead_id))

    assert sorted(answers) == ["in_flight", "requested"]


async def test_the_routes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    lead_id = await world.seed(LeadStatus.INDEXED)
    settings = agent_settings(api=ApiConfig(api_key=cast("Any", _KEY)))
    deps = world.deps([GOOD], settings=settings, budget=NoCredits())
    broker = RecordingBroker()

    async with api_client(monkeypatch, deps, broker=broker, api_key=_KEY) as client:
        empty = await client.get("/v1/research-again")
        accepted = await client.post(f"/v1/leads/{lead_id}/research-again")
        twice = await client.post(f"/v1/leads/{lead_id}/research-again")
        missing = await client.post(f"/v1/leads/{uuid.uuid4()}/research-again")
        queue = await client.get("/v1/research-again")
        contacts = await client.post(f"/v1/leads/{lead_id}/contacts/request")
        client.headers.pop("X-API-Key")
        locked = await client.post(f"/v1/leads/{lead_id}/research-again")

    assert empty.json() == {
        "limit": 10,
        "max_credits": 12,
        "credits_short": True,
        "items": [],
    }
    assert accepted.status_code == 202
    assert accepted.json() == {"lead_id": str(lead_id), "research_status": "WAITING"}
    assert (twice.status_code, twice.json()["detail"]) == (409, "research in progress")
    assert missing.status_code == 404
    assert queue.json()["items"] == [
        {"id": str(lead_id), "domain": "acme.com", "research_status": "WAITING"}
    ]
    assert queue.headers["cache-control"] == "no-store"
    assert (contacts.status_code, contacts.json()["detail"]) == (
        409,
        "research in progress",
    )
    assert locked.status_code == 401
    assert [m.task_name for m in broker.sent] == [TASK_RESEARCH_AGAIN]


async def test_the_lead_page_shows_the_research_and_why_a_lead_failed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead_id = await world.seed(LeadStatus.DISQUALIFIED)
    await world.again(lead_id, world.deps([GOOD]))
    refused = await seed_lead(
        world.factory, world.run_id, domain="closed.com", status=LeadStatus.FAILED
    )
    async with session_scope(world.factory) as session:
        await session.execute(
            update(Lead)
            .where(Lead.id == refused)
            .values(
                error_logs=[
                    {
                        "stage": "enrichment",
                        "error_type": "SiteRefused",
                        "message": "the homepage answered 403",
                        "retryable": False,
                        "attempt": 1,
                        "at": datetime.now(UTC).isoformat(),
                    }
                ]
            )
        )
    settings = agent_settings(api=ApiConfig(api_key=cast("Any", _KEY)))

    async with api_client(
        monkeypatch, world.deps(settings=settings), api_key=_KEY
    ) as client:
        detail = (await client.get(f"/v1/leads/{lead_id}/detail")).json()
        failed = (await client.get(f"/v1/leads/{refused}/detail")).json()
        listed = (await client.get("/v1/leads")).json()["items"]

    research = detail["research"]
    assert [p["piece"] for p in research["pieces"]][:2] == [
        "quoting_ordering",
        "online_ordering",
    ]
    assert len(research["pieces"]) == 7
    assert (research["status_before"], research["score_before"]) == ("DISQUALIFIED", 8)
    assert (research["status_after"], research["score_after"]) == ("QUALIFIED", 9)
    assert research["cut_short"] is False
    assert detail["failure_kind"] is None
    assert (failed["failure_kind"], failed["research"]) == ("site_refused", None)
    # Facts are on the lead's own page only.
    assert all("research" not in item for item in listed)
    assert {item["research_status"] for item in listed} == {"IDLE"}


# --- waiting, recovery, races ------------------------------------------------------


async def test_a_lead_waits_when_the_credits_are_gone(world: World) -> None:
    lead_id = await world.seed(LeadStatus.QUALIFIED)

    outcome = await world.again(lead_id, world.deps(budget=NoCredits()))

    lead = await world.lead(lead_id)
    assert outcome.deferred
    assert (lead.research_status, lead.research_attempts) == (ResearchStatus.WAITING, 0)
    assert world.web.calls == []


async def test_a_second_message_does_not_pay_twice(world: World) -> None:
    lead_id = await world.seed(LeadStatus.QUALIFIED)
    assert await world.click(lead_id) == "requested"
    async with session_scope(world.factory) as session:
        repo = ResearchAgainRepository(session)
        found = await repo.find(lead_id)
        assert found is not None
        assert await repo.claim(found, retry=False)

    assert (await research_again(world.deps(), lead_id)).skipped
    assert world.web.calls == []


async def test_the_result_of_an_older_research_is_thrown_away(world: World) -> None:
    """The sweeper gave up on this worker, and somebody clicked again."""
    lead_id = await world.seed(LeadStatus.INDEXED)

    async def swap() -> None:
        async with session_scope(world.factory) as session:
            await session.execute(
                update(Lead).where(Lead.id == lead_id).values(research_id=uuid.uuid4())
            )

    loop = asyncio.get_running_loop()

    def score(prompt: str) -> dict[str, Any]:
        asyncio.run_coroutine_threadsafe(swap(), loop).result(10)
        return GOOD

    outcome = await world.again(lead_id, world.deps([score]))

    assert outcome.skipped
    assert (await world.lead(lead_id)).status is LeadStatus.INDEXED
    assert await world.rows(lead_id) == []


async def test_an_index_task_of_the_old_result_does_not_finish_the_lead(
    world: World,
) -> None:
    lead_id = await world.seed(LeadStatus.QUALIFIED, context_sha256="a" * 64)
    deps = world.deps([GOOD])
    embed = deps.embedder.embed

    async def replaced_meanwhile(texts: Sequence[str]) -> list[list[float]]:
        async with session_scope(world.factory) as session:
            await session.execute(
                update(Lead).where(Lead.id == lead_id).values(context_sha256="b" * 64)
            )
        return await embed(texts)

    cast("Any", deps.embedder).embed = replaced_meanwhile

    assert (await index_lead(deps, lead_id)).skipped
    assert (await world.lead(lead_id)).status is LeadStatus.QUALIFIED


async def _age(world: World, lead_id: uuid.UUID, **values: Any) -> None:
    long_ago = datetime.now(UTC) - timedelta(hours=3)
    async with session_scope(world.factory) as session:
        await session.execute(
            update(Lead)
            .where(Lead.id == lead_id)
            .values(research_id=uuid.uuid4(), research_updated_at=long_ago, **values)
        )


async def _sweep(world: World, deps: PipelineDeps) -> None:
    context = cast("Any", fake_context())
    context.broker = world.broker
    await sweep_stale(cast("Context", context), deps)


async def test_the_sweeper_recovers_waiting_and_stuck_leads(world: World) -> None:
    waiting, stuck, spent, fresh = await _seed_many(world, 4)
    await _age(world, waiting, research_status=ResearchStatus.WAITING)
    await _age(
        world, stuck, research_status=ResearchStatus.RUNNING, research_attempts=1
    )
    await _age(
        world, spent, research_status=ResearchStatus.RUNNING, research_attempts=5
    )
    assert await world.click(fresh) == "requested"

    await _sweep(world, world.deps(contacts=False))

    states = [(await world.lead(i)).research_status for i in (waiting, stuck, spent)]
    assert states == [
        ResearchStatus.WAITING,
        ResearchStatus.WAITING,
        ResearchStatus.FAILED,
    ]
    lead = await world.lead(spent)
    assert (lead.status, lead.research_error_type) == (
        LeadStatus.QUALIFIED,
        "LeaseExhausted",
    )
    assert world.kicked().count(TASK_RESEARCH_AGAIN) == 2


async def test_the_sweeper_starts_nothing_without_credits(world: World) -> None:
    waiting, stuck = await _seed_many(world, 2)
    await _age(world, waiting, research_status=ResearchStatus.WAITING)
    await _age(world, stuck, research_status=ResearchStatus.RUNNING)

    await _sweep(world, world.deps(contacts=False, budget=NoCredits()))

    assert TASK_RESEARCH_AGAIN not in world.kicked()
    assert (await world.lead(stuck)).research_status is ResearchStatus.WAITING
    # Still stale, so it starts with the first sweep after the reset.
    await _sweep(world, world.deps(contacts=False))
    assert world.kicked().count(TASK_RESEARCH_AGAIN) == 1


async def test_the_old_repository_rules_still_hold(world: World) -> None:
    """Nothing but ``replace_result`` moves a finished lead."""
    lead_id = await world.seed(LeadStatus.DISQUALIFIED)
    async with session_scope(world.factory) as session:
        with pytest.raises(Exception, match="DISQUALIFIED"):
            await LeadRepository(session).claim_for_enrichment(lead_id)
