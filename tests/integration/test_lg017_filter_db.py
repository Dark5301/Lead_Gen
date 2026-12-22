"""LG-017-F1 B2: sector runs with the discovery filter."""

import asyncio
import logging
import re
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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool

from leadgen.agents.discovery_filter import (
    DISCOVERY_FILTER_OUTPUT_TOOL,
    build_discovery_filter_agent,
)
from leadgen.clients.tavily import SearchResult, SourceDocument
from leadgen.config.settings import Settings
from leadgen.db.engine import session_scope
from leadgen.db.models import Lead, Run
from leadgen.db.repositories.leads import LeadRepository
from leadgen.domain.enums import RunStatus
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import (
    RUN_DOMAIN_LIMIT,
    DiscoveryQuery,
    NormalizedDomain,
    SectorRunRequest,
)
from leadgen.services import discovery
from leadgen.services.deps import PipelineDeps
from leadgen.services.discovery import discover_run
from leadgen.services.runs import create_run, get_run
from tests.support.pipeline import FakeSearch, make_deps

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]
SECTOR = SectorRunRequest(mode="sector", sector="Bearings", region="Ohio", keywords=[])
_CANDIDATE = re.compile(r'<candidate index="(\d+)" domain="([^"]+)">')


def _q(n: int) -> str:
    return f"q{n} bearings ohio"


class Search(FakeSearch):
    def __init__(self, results: dict[str, list[str]]) -> None:
        super().__init__()
        self.results = results
        self.made = 0

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        self.made += 1
        text = query.query if isinstance(query, DiscoveryQuery) else query
        return SearchResult(
            query=text,
            documents=[
                SourceDocument(
                    url=HttpUrl(f"https://{domain}/about"),
                    title="MARKER-TITLE",
                    text=f"MARKER-SNIPPET {domain}",
                    used_raw=False,
                )
                for domain in self.results.get(text, [])
            ],
            response_time_s=0.0,
        )


class Models:
    """Plays the planner (one query per round) and the filter."""

    def __init__(
        self,
        drop: Callable[[str], bool] = lambda _d: False,
        *,
        on_filter: Callable[[int], Any] = lambda _n: None,
    ) -> None:
        self.drop = drop
        self.on_filter = on_filter
        self.plans: list[str] = []
        # The domains each filter call was shown, in order.
        self.judged: list[list[str]] = []

    def model(self) -> FunctionModel:
        async def respond(
            messages: list[ModelMessage], info: AgentInfo
        ) -> ModelResponse:
            first = messages[0]
            assert isinstance(first, ModelRequest)
            prompt = str(
                next(p for p in first.parts if isinstance(p, UserPromptPart)).content
            )
            tool = info.output_tools[0].name
            if tool != DISCOVERY_FILTER_OUTPUT_TOOL:
                self.plans.append(prompt)
                query: dict[str, Any] = {
                    "query": _q(len(self.plans)),
                    "topic": "general",
                    "time_range": None,
                    "exclude_domains": [],
                    "rationale": "Finds matching firms.",
                }
                return ModelResponse(parts=[ToolCallPart(tool, {"queries": [query]})])
            shown = _CANDIDATE.findall(prompt)
            self.judged.append([domain for _, domain in shown])
            waiting = self.on_filter(len(self.judged))
            if waiting is not None:
                await waiting
            drops = [
                {
                    "candidate_index": int(index),
                    "reason": "outside_region",
                    "evidence": f"MARKER-SNIPPET {domain}",
                }
                for index, domain in shown
                if self.drop(domain)
            ]
            return ModelResponse(parts=[ToolCallPart(tool, {"drops": drops})])

        return FunctionModel(respond)


def _names(prefix: str, n: int) -> list[str]:
    return [f"{prefix}{i}.com" for i in range(n)]


def _deps(
    settings: Settings, factory: Factory, search: Search, models: Models
) -> PipelineDeps:
    return make_deps(
        settings,
        factory,
        search=search,
        model=models.model(),
        discovery_filter_agent=build_discovery_filter_agent(settings.llm, "filter"),
    )


async def _discover(
    deps: PipelineDeps, monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, list[str]]:
    """Run discovery; return the run and the domains in the order they count."""
    inserted: list[str] = []
    original = LeadRepository.insert_discovered

    async def spy(self: LeadRepository, domains: Any, **kwargs: Any) -> Any:
        inserted.extend(domains)
        return await original(self, domains, **kwargs)

    monkeypatch.setattr(LeadRepository, "insert_discovered", spy)
    run_id = (await create_run(deps, SECTOR)).run_id
    await discover_run(deps, run_id)
    read = await get_run(deps, run_id)
    assert read is not None
    assert read.run.status is RunStatus.COMPLETED
    return run_id, inserted


def _summary(caplog: pytest.LogCaptureFixture) -> str:
    lines = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("sector discovery ")
    ]
    assert len(lines) == 1
    return lines[0]


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


async def test_dropped_domains_never_count_and_are_judged_once(
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = [
        d for pair in zip(_names("a", 10), _names("bad", 10), strict=True) for d in pair
    ]
    models = Models(lambda d: d.startswith("bad"))
    search = Search(
        {
            _q(1): first,
            # Everything from round one again, then enough to pass the limit.
            _q(2): [*first, *_names("c", 15)],
        }
    )

    run_id, inserted = await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    # Kept in their original order, up to twenty without the dropped ones.
    assert inserted == [*_names("a", 10), *_names("c", 10)]
    assert len(inserted) == RUN_DOMAIN_LIMIT
    assert models.judged == [first, _names("c", 15)]
    async with session_scope(session_factory) as session:
        stored = set((await session.scalars(select(Lead.domain))).all())
    assert stored == set(inserted)
    # The next plan is told about them, after the known ones.
    known = next(
        line
        for line in models.plans[1].splitlines()
        if line.startswith("known_domains")
    )
    assert known == "known_domains: " + ", ".join(
        [*_names("a", 10), *_names("bad", 10)]
    )
    assert _summary(caplog) == (
        "sector discovery new=20 known=0 plans=2 searches=2 searches_failed=0 "
        "stop=limit dropped_kind=0 dropped_region=10 filter_failed=0"
    )
    assert (
        f"discovery candidate dropped run_id={run_id} domain=bad0.com "
        "reason=outside_region"
    ) in caplog.messages
    assert "MARKER" not in caplog.text


async def test_known_domains_in_the_prompt_stay_capped(
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(discovery, "DISCOVERY_MAX_KNOWN_IN_PROMPT", 3)
    models = Models(lambda d: d.startswith("bad"))
    search = Search({_q(1): [*_names("bad", 5), *_names("a", 2)]})

    await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    assert "known_domains: a0.com, a1.com, bad0.com\n" in models.plans[1]


async def test_existing_leads_are_never_judged(
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with session_scope(session_factory) as session:
        run = Run(status=RunStatus.COMPLETED, input_params=SECTOR.model_dump())
        session.add(run)
        await session.flush()
        await LeadRepository(session).insert_discovered(_names("old", 3), run_id=run.id)
    models = Models(lambda _d: True)
    search = Search({_q(1): _names("old", 2), _q(2): ["old2.com"]})

    _, inserted = await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    assert inserted == []
    assert models.judged == []
    # Nothing added and nothing dropped still ends the search.
    assert len(models.plans) == 2
    assert "stop=no_new_domains" in _summary(caplog)
    assert "filter_failed=0" in _summary(caplog)


async def test_a_round_that_only_dropped_does_not_end_the_search(
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    models = Models(lambda d: d.startswith("bad"))
    search = Search({_q(1): ["a0.com"], _q(2): ["bad0.com"], _q(3): ["c0.com"]})

    _, inserted = await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    assert inserted == ["a0.com", "c0.com"]
    # Round four finds nothing at all.
    assert len(models.plans) == 4
    assert "stop=no_new_domains" in _summary(caplog)


async def test_the_caps_hold_when_every_round_only_drops(
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    models = Models(lambda _d: True)
    search = Search({_q(n): [f"bad{n}.com"] for n in range(1, 9)})

    _, inserted = await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    assert inserted == []
    assert len(models.plans) == discovery.DISCOVERY_MAX_PLANNING_CALLS
    assert search.made <= discovery.DISCOVERY_MAX_SEARCHES
    assert "stop=planning_cap" in _summary(caplog)


async def test_a_failing_filter_never_fails_the_run(
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(_call: int) -> None:
        raise RuntimeError("MARKER-ERROR")

    models = Models(on_filter=fail)
    search = Search({_q(1): _names("a", 3), _q(2): _names("b", 2)})

    _, inserted = await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    assert inserted == [*_names("a", 3), *_names("b", 2)]
    assert "filter_failed=2" in _summary(caplog)
    assert "MARKER" not in caplog.text


async def test_the_round_timeout_ends_the_round_during_the_filter(
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(discovery, "DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S", 1.0)
    models = Models(on_filter=lambda n: asyncio.sleep(30) if n == 2 else None)
    search = Search({_q(1): _names("a", 2), _q(2): _names("b", 2)})

    _, inserted = await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    assert len(models.judged) == 2
    assert inserted == _names("a", 2)
    assert "stop=error:TimeoutError" in _summary(caplog)
    assert "filter_failed=0" in _summary(caplog)


async def test_no_session_is_open_during_the_filter_call(
    engine: AsyncEngine,
    worker_settings: Settings,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    in_use: list[int] = []

    def check(_call: int) -> None:
        assert isinstance(engine.pool, QueuePool)
        in_use.append(engine.pool.checkedout())

    models = Models(on_filter=check)
    search = Search({_q(1): ["a0.com"]})

    await _discover(
        _deps(worker_settings, session_factory, search, models), monkeypatch
    )

    assert in_use == [0]
    assert "filter_failed=0" in _summary(caplog)
