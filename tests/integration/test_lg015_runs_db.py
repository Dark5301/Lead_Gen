"""LG-015 B1: a fixed run size of 20, sector rounds, and legacy stored runs."""

import uuid
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from pydantic import HttpUrl
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.clients.tavily import SearchResult, SourceDocument
from leadgen.config.settings import ApiConfig, Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import LeadStatus, RunStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import (
    RUN_DOMAIN_LIMIT,
    DiscoveryQuery,
    NormalizedDomain,
    SectorRunRequest,
)
from leadgen.services import discovery
from leadgen.services.budget import Meter
from leadgen.services.deps import PipelineDeps
from leadgen.services.discovery import discover_run
from leadgen.services.runs import create_run
from tests.support.infra import UnlimitedBudget
from tests.support.pipeline import FakeSearch, RecordingBroker, api_client, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
_KEY = "k" * 32

LEGACY_SEED: dict[str, Any] = {
    "mode": "seed",
    "seed_domains": [f"legacy{i}.com" for i in range(60)],
    "max_domains": 50,
}
LEGACY_SECTOR: dict[str, Any] = {
    "mode": "sector",
    "sector": "Industrial distributors",
    "region": "Ohio",
    "keywords": [],
    "company_size": "smb",
    "max_domains": 50,
}
SECTOR = SectorRunRequest(mode="sector", sector="Bearings", region="Ohio", keywords=[])


def _settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"api": ApiConfig(api_key=_KEY)})


async def _legacy_run(factory: Factory, params: dict[str, Any]) -> uuid.UUID:
    async with session_scope(factory) as session:
        run = Run(status=RunStatus.PENDING, input_params=params)
        session.add(run)
        await session.flush()
        return run.id


async def _run_domains(factory: Factory, run_id: uuid.UUID) -> list[str]:
    async with session_scope(factory) as session:
        rows = await session.scalars(
            select(Lead.domain)
            .where(Lead.run_id == run_id)
            .order_by(Lead.created_at, Lead.domain)
        )
        return list(rows.all())


# --- API ----------------------------------------------------------------------


async def test_post_with_too_many_seeds_is_a_clear_422(
    monkeypatch: pytest.MonkeyPatch, worker_settings: Settings, session_factory: Factory
) -> None:
    deps = make_deps(_settings(worker_settings), session_factory)
    broker = RecordingBroker()
    seeds = [f"www.company{i}.com" for i in range(RUN_DOMAIN_LIMIT + 3)]

    async with api_client(monkeypatch, deps, broker=broker, api_key=_KEY) as client:
        too_many = await client.post(
            "/v1/runs", json={"mode": "seed", "seed_domains": seeds}
        )
        legacy_field = await client.post(
            "/v1/runs",
            json={"mode": "seed", "seed_domains": ["acme.com"], "max_domains": 5},
        )
        size_field = await client.post(
            "/v1/runs", json={**SECTOR.model_dump(mode="json"), "company_size": "smb"}
        )

    assert too_many.status_code == 422
    assert too_many.json() == {
        "detail": "too many seed domains",
        "count": RUN_DOMAIN_LIMIT + 3,
        "limit": RUN_DOMAIN_LIMIT,
    }
    assert legacy_field.status_code == 422
    assert "max_domains" in legacy_field.text
    # LG-017-F1: refused like max_domains.
    assert size_field.status_code == 422
    assert "company_size" in size_field.text
    async with session_scope(session_factory) as session:
        assert await session.scalar(select(func.count()).select_from(Run)) == 0
    assert broker.sent == []


async def test_legacy_runs_still_list_and_read(
    monkeypatch: pytest.MonkeyPatch, worker_settings: Settings, session_factory: Factory
) -> None:
    seed_id = await _legacy_run(session_factory, LEGACY_SEED)
    sector_id = await _legacy_run(session_factory, LEGACY_SECTOR)
    deps = make_deps(_settings(worker_settings), session_factory)

    async with api_client(monkeypatch, deps, api_key=_KEY) as client:
        listing = await client.get("/v1/runs")
        seed = await client.get(f"/v1/runs/{seed_id}")
        sector = await client.get(f"/v1/runs/{sector_id}")

    assert listing.status_code == 200
    items = {item["id"]: item for item in listing.json()["items"]}
    assert items[str(seed_id)]["seed_count"] == 60
    assert items[str(sector_id)]["label"] == "Industrial distributors \u00b7 Ohio"
    assert "company_size" not in listing.text + sector.text
    assert "max_domains" not in listing.text
    assert seed.status_code == 200
    assert len(seed.json()["run"]["input_params"]["seed_domains"]) == 60
    assert sector.status_code == 200
    assert "max_domains" not in seed.text + sector.text


# --- seed discovery -------------------------------------------------------------


async def test_a_legacy_seed_run_is_discovered_without_a_cut(
    worker_settings: Settings, session_factory: Factory
) -> None:
    run_id = await _legacy_run(session_factory, LEGACY_SEED)
    deps = make_deps(worker_settings, session_factory)

    outcome = await discover_run(deps, run_id)

    assert outcome.inserted == 60
    assert len(await _run_domains(session_factory, run_id)) == 60


# --- sector rounds ---------------------------------------------------------------


def _query(text: str) -> dict[str, Any]:
    return {
        "query": text,
        "topic": "general",
        "time_range": None,
        "exclude_domains": [],
        "rationale": "Finds matching firms.",
    }


class Planner:
    """One plan per planning call; records what each call was shown."""

    def __init__(self, plans: Sequence[Sequence[str]]) -> None:
        self.plans = [list(plan) for plan in plans]
        self.prompts: list[str] = []

    def model(self) -> FunctionModel:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            first = messages[0]
            assert isinstance(first, ModelRequest)
            prompt = next(p for p in first.parts if isinstance(p, UserPromptPart))
            self.prompts.append(str(prompt.content))
            plan = self.plans[min(len(self.prompts), len(self.plans)) - 1]
            return ModelResponse(
                parts=[
                    ToolCallPart("submit_plan", {"queries": [_query(q) for q in plan]})
                ]
            )

        return FunctionModel(respond)


class Search(FakeSearch):
    """Each query returns the domains mapped to it; unknown queries return none."""

    def __init__(
        self,
        results: dict[str, list[str]],
        *,
        fail: Callable[[str], bool] = lambda _q: False,
    ) -> None:
        super().__init__()
        self.results = results
        self.fail = fail
        self.calls_made: list[str] = []

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        assert (depth, raw) == ("basic", False)
        text = query.query if isinstance(query, DiscoveryQuery) else query
        self.calls_made.append(text)
        if self.fail(text):
            raise UpstreamError(
                service="tavily", retryable=True, status_code=503, error_type="Boom"
            )
        documents = [
            SourceDocument(
                url=HttpUrl(f"https://{domain}/about"),
                title="About",
                text="About us.",
                used_raw=False,
            )
            for domain in self.results.get(text, [])
        ]
        return SearchResult(query=text, documents=documents, response_time_s=0.0)


def _domains(prefix: str, n: int) -> list[str]:
    return [f"{prefix}{i}.com" for i in range(n)]


async def _sector_run(factory: Factory, deps: PipelineDeps) -> uuid.UUID:
    return (await create_run(deps, SECTOR)).run_id


async def _existing_leads(factory: Factory, domains: list[str]) -> None:
    async with session_scope(factory) as session:
        run = Run(status=RunStatus.COMPLETED, input_params=dict(LEGACY_SECTOR))
        session.add(run)
        await session.flush()
        await LeadRepository(session).insert_discovered(domains, run_id=run.id)


async def test_existing_leads_are_skipped_and_rounds_continue_to_the_limit(
    worker_settings: Settings, session_factory: Factory
) -> None:
    await _existing_leads(session_factory, _domains("old", 5))
    planner = Planner(
        [
            ["q1 bearings ohio", "q2 bearings ohio"],
            ["q3 bearings ohio", "q1 bearings ohio"],
            ["q4 bearings ohio"],
        ]
    )
    search = Search(
        {
            "q1 bearings ohio": [*_domains("old", 5), *_domains("a", 3)],
            "q2 bearings ohio": _domains("b", 2),
            "q3 bearings ohio": _domains("c", 2),
            "q4 bearings ohio": _domains("d", 5),
        }
    )
    deps = make_deps(
        worker_settings, session_factory, search=search, model=planner.model()
    )
    run_id = await _sector_run(session_factory, deps)

    outcome = await discover_run(deps, run_id)

    domains = await _run_domains(session_factory, run_id)
    assert outcome.inserted == RUN_DOMAIN_LIMIT == len(domains)
    assert not any(d.startswith("old") for d in domains)
    assert len(planner.prompts) == 3
    # The repeated q1 is never searched twice.
    assert search.calls_made.count("q1 bearings ohio") == 1
    first, second = planner.prompts[0], planner.prompts[1]
    assert "round:" not in first
    assert "round: 2" in second
    assert "- q1 bearings ohio" in second
    assert "old0.com" in second
    assert "a0.com" in second


@pytest.mark.parametrize(
    ("per_round", "plans", "searches"),
    # Two queries a round meet the planning cap first, five meet the search cap.
    [(2, 4, 8), (5, 2, 10)],
)
async def test_the_planning_and_search_caps_hold(
    worker_settings: Settings,
    session_factory: Factory,
    per_round: int,
    plans: int,
    searches: int,
) -> None:
    rounds = [[f"r{r} query {i}" for i in range(per_round)] for r in range(6)]
    planner = Planner(rounds)
    # One new domain per round: neither cap leaves enough to fill the run.
    search = Search(
        {q: [f"{q.replace(' ', '-')}.com"] for plan in rounds for q in plan[:1]}
        | {q: [] for plan in rounds for q in plan[1:]}
    )
    deps = make_deps(
        worker_settings, session_factory, search=search, model=planner.model()
    )
    run_id = await _sector_run(session_factory, deps)

    outcome = await discover_run(deps, run_id)

    assert plans <= discovery.DISCOVERY_MAX_PLANNING_CALLS
    assert searches <= discovery.DISCOVERY_MAX_SEARCHES
    assert len(planner.prompts) == plans
    assert len(search.calls_made) == searches
    assert outcome.inserted == plans


class SpentAfterFirstPlan(UnlimitedBudget):
    def __init__(self) -> None:
        super().__init__()
        self.llm_recorded = 0

    async def record(self, meter: Meter, amount: int = 1) -> None:
        if meter == "llm":
            self.llm_recorded += amount

    async def is_exhausted(self, meter: Meter, need: int = 1) -> bool:
        return self.llm_recorded > 0


async def test_a_spent_budget_stops_further_rounds_and_keeps_results(
    worker_settings: Settings, session_factory: Factory
) -> None:
    planner = Planner([["q1 bearings ohio"], ["q2 bearings ohio"]])
    search = Search({"q1 bearings ohio": _domains("a", 3)})
    budget = SpentAfterFirstPlan()
    deps = make_deps(
        worker_settings,
        session_factory,
        search=search,
        model=planner.model(),
        budget=budget,
    )
    run_id = await _sector_run(session_factory, deps)

    outcome = await discover_run(deps, run_id)

    assert len(planner.prompts) == 1
    assert outcome.inserted == 3
    assert budget.llm_recorded == 1


async def test_a_spent_budget_still_defers_before_the_run_starts(
    worker_settings: Settings, session_factory: Factory
) -> None:
    class Spent(UnlimitedBudget):
        async def is_exhausted(self, meter: Meter, need: int = 1) -> bool:
            return True

    planner = Planner([["q1 bearings ohio"]])
    deps = make_deps(
        worker_settings, session_factory, model=planner.model(), budget=Spent()
    )
    run_id = await _sector_run(session_factory, deps)

    outcome = await discover_run(deps, run_id)

    assert outcome.deferred
    assert outcome.skipped
    assert planner.prompts == []


async def test_a_failing_follow_up_round_keeps_the_first_round(
    worker_settings: Settings, session_factory: Factory
) -> None:
    planner = Planner([["q1 bearings ohio"], ["q2 bearings ohio"]])
    search = Search(
        {"q1 bearings ohio": _domains("a", 4)},
        fail=lambda q: q.startswith("q2"),
    )
    deps = make_deps(
        worker_settings, session_factory, search=search, model=planner.model()
    )
    run_id = await _sector_run(session_factory, deps)

    outcome = await discover_run(deps, run_id)

    assert outcome.inserted == 4
    assert outcome.searches_failed == 1
    assert len(planner.prompts) == 2


async def test_a_failing_first_round_still_fails_the_run(
    worker_settings: Settings, session_factory: Factory
) -> None:
    planner = Planner([["q1 bearings ohio"]])
    search = Search({}, fail=lambda _q: True)
    deps = make_deps(
        worker_settings, session_factory, search=search, model=planner.model()
    )
    run_id = await _sector_run(session_factory, deps)

    with pytest.raises(UpstreamError):
        await discover_run(deps, run_id)
    assert await _run_domains(session_factory, run_id) == []


async def test_no_follow_up_round_starts_after_the_cutoff(
    worker_settings: Settings, session_factory: Factory
) -> None:
    planner = Planner([["q1 bearings ohio"], ["q2 bearings ohio"]])
    search = Search(
        {"q1 bearings ohio": _domains("a", 2), "q2 bearings ohio": _domains("b", 2)}
    )
    deps = make_deps(
        worker_settings, session_factory, search=search, model=planner.model()
    )
    run_id = await _sector_run(session_factory, deps)
    ticks = iter([0.0, discovery.DISCOVERY_FOLLOWUP_CUTOFF_S + 1])

    outcome = await discover_run(deps, run_id, clock=lambda: next(ticks))

    assert len(planner.prompts) == 1
    assert outcome.inserted == 2


async def test_a_round_with_nothing_new_ends_the_search(
    worker_settings: Settings, session_factory: Factory
) -> None:
    planner = Planner(
        [["q1 bearings ohio"], ["q2 bearings ohio"], ["q3 bearings ohio"]]
    )
    search = Search(
        {
            "q1 bearings ohio": _domains("a", 2),
            "q2 bearings ohio": _domains("a", 2),
            "q3 bearings ohio": _domains("c", 2),
        }
    )
    deps = make_deps(
        worker_settings, session_factory, search=search, model=planner.model()
    )
    run_id = await _sector_run(session_factory, deps)

    outcome = await discover_run(deps, run_id)

    assert len(planner.prompts) == 2
    assert outcome.inserted == 2


async def test_a_lead_from_another_run_never_counts(
    worker_settings: Settings, session_factory: Factory
) -> None:
    await _existing_leads(session_factory, ["known.com"])
    async with session_scope(session_factory) as session:
        lead = (
            await session.scalars(select(Lead).where(Lead.domain == "known.com"))
        ).one()
        assert lead.status is LeadStatus.DISCOVERED
    planner = Planner([["q1 bearings ohio"]])
    search = Search({"q1 bearings ohio": ["known.com", "fresh.com"]})
    deps = make_deps(
        worker_settings, session_factory, search=search, model=planner.model()
    )
    run_id = await _sector_run(session_factory, deps)

    outcome = await discover_run(deps, run_id)

    assert await _run_domains(session_factory, run_id) == ["fresh.com"]
    assert outcome.inserted == 1
