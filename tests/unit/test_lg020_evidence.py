"""LG-020 B4: gathering is apart from judging, refusals, and what a retry keeps."""

import json
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from leadgen.agents.deps import (
    MAX_CONTEXT_CHARS,
    QualificationDeps,
    evidence_documents,
    render_context,
)
from leadgen.clients.probe import ProbeKind, ProbeResult
from leadgen.clients.tavily import MAX_PAGE_CHARS, SourceDocument
from leadgen.config.settings import Settings
from leadgen.domain.company_research import RESEARCH_PIECES
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research_schemas import (
    ResearchedPiece,
    ResearchFact,
    ResearchRecord,
    ResearchTokens,
    TokenCount,
)
from leadgen.domain.schemas import MAX_EVIDENCE_DOCUMENTS
from leadgen.services import evidence as evidence_mod
from leadgen.services.assessment import (
    Assessment,
    AssessmentDone,
    AssessmentFailed,
    assess_domain,
)
from leadgen.services.eval_snapshot import EvalSnapshot, replay_deps
from leadgen.services.evidence_store import (
    MEMORY_TTL_S,
    ResearchMemory,
    StoredPage,
    StoredResearch,
)
from leadgen.services.qualification import must_wait_for_budget
from leadgen.services.research import ResearchTrace
from leadgen.services.robots import HostRules
from leadgen.utils.robots import parse_robots
from leadgen.utils.text import GAP_MARKER, quote_in_context
from tests.support.infra import MemoryRedis, UnlimitedBudget
from tests.support.pipeline import SessionFactory, make_deps
from tests.support.research import (
    FINISH,
    Checker,
    FakeProbe,
    FakeRobots,
    FakeWeb,
    Script,
    ScriptedAgent,
    agent_deps,
    agent_settings,
    busy,
    fact,
    homepage,
    open_links,
    page,
    search,
    turn,
    verdict,
)

_ROOT = Path(__file__).resolve().parents[2]
_LEAD = uuid.UUID(int=20)

QUOTE = "Email your list and we price it by hand"
OWN_PAGES = {"/quote": "Request a Quote", "/about": "About", "/history": "Our history"}
RFQ = page("https://acme.com/quote", f"{QUOTE}. Acme Supply of Toledo.")
ABOUT = page("https://acme.com/about", "Acme Supply was founded in Toledo.")
STORY = page(
    "https://www.epicor.com/acme",
    "Acme Supply (www.acme.com) of Toledo runs Prophet 21.",
    title="Acme runs P21",
)
CARD = {"names": ["Acme Supply"], "towns": ["Toledo"]}
P21 = "Acme Supply (www.acme.com) of Toledo runs Prophet 21"


class Case:
    """One company in agent mode with everything it touched."""

    def __init__(
        self,
        script: Sequence[Script] = (),
        *,
        scoring: Sequence[Script] = (),
        probe: ProbeResult | None = None,
        web: FakeWeb | None = None,
        robots: FakeRobots | None = None,
        settings: Settings | None = None,
        redis: Any | None = None,
    ) -> None:
        self.agent = ScriptedAgent(script)
        self.checker = Checker()
        self.scorer = ScriptedAgent(scoring)
        self.probe = FakeProbe(probe or homepage(OWN_PAGES, "Acme Supply"))
        self.web = web or FakeWeb(pages=[RFQ, ABOUT])
        self.robots = robots or FakeRobots()
        self.redis = redis or MemoryRedis()
        self.settings = settings or agent_settings()
        self.deps = agent_deps(
            self.settings,
            agent=self.agent,
            checker=self.checker,
            scorer=self.scorer,
            web=self.web,
            robots=self.robots,
            host_probe=self.probe,
        )
        self.trace = ResearchTrace()
        self.seen: list[QualificationDeps] = []

    async def memory(self) -> ResearchMemory:
        memory = ResearchMemory(cast("Redis", self.redis), _LEAD)
        await memory.load()
        return memory

    async def assess(self, memory: ResearchMemory | None = None) -> Assessment:
        return await assess_domain(
            self.deps,
            "acme.com",
            on_evidence=self.seen.append,
            trace=self.trace,
            memory=memory,
        )

    async def failure(self) -> AssessmentFailed:
        result = await self.assess()
        assert isinstance(result, AssessmentFailed)
        return result

    def untouched(self) -> bool:
        """Neither Tavily nor a model was asked anything."""
        return (
            self.web.calls == []
            and self.agent.prompts == []
            and self.checker.prompts == []
            and self.scorer.prompts == []
        )


def _refusing(text: str) -> HostRules:
    return HostRules("rules", parse_robots(text))


# --- pages mode is what it was -----------------------------------------------------


class _Seen(Exception):
    pass


async def _hashes(snapshot: EvalSnapshot, domains: Sequence[str]) -> dict[str, str]:
    """The hash of what the scoring model would read, for each domain."""
    settings = agent_settings(research={"mode": "pages"})
    deps = replay_deps(make_deps(settings, cast("SessionFactory", None)), snapshot)
    found: dict[str, str] = {}
    for domain in domains:

        def keep(seen: QualificationDeps, domain: str = domain) -> None:
            found[domain] = seen.context_sha256
            raise _Seen

        try:
            await assess_domain(deps, domain, on_evidence=keep)
        except _Seen, UpstreamError:
            continue
    return found


async def test_pages_mode_reads_exactly_what_it_read_before() -> None:
    """The hashes are those of commit 04df0f8, on three made-up companies."""
    raw = (_ROOT / "tests/golden/pages_snapshot_v2.json").read_bytes()
    snapshot = EvalSnapshot.model_validate_json(raw)

    assert await _hashes(snapshot, [p.domain for p in snapshot.probes]) == {
        "millracesupply.com": (
            "d8b123a814a9d1a6df3268d2d84f71dfbdaff5211a326524464d167caae6fd8a"
        ),
        "oxbowbearing.com": (
            "6f806c59e08ca59ccdc7c64b6a5b11a9f7c33f899103619ef3cf8370c1fbf6c9"
        ),
        "tannerfasteners.co.uk": (
            "64bb4926fc11f8d48f9fd39709523c3a01ae76652156d1b033b718627225d995"
        ),
    }


async def test_pages_mode_replays_the_real_snapshots_with_the_same_hashes() -> None:
    """Only where the recorded files are; git ignores them."""
    report_path = _ROOT / "eval-report-lg018-high-a.json"
    paths = [
        _ROOT / "eval/snapshots" / name
        for name in ("lg016-2026-12-20.json", "lg017-new.json")
    ]
    if not all(p.exists() for p in [report_path, *paths]):
        pytest.skip("the recorded snapshots are not on this machine")
    outcomes = json.loads(report_path.read_bytes())["report"]["outcomes"]
    expected = {
        o["domain"]: o["context_sha256"] for o in outcomes if o.get("context_sha256")
    }

    found: dict[str, str] = {}
    for path in paths:
        snapshot = EvalSnapshot.model_validate_json(path.read_bytes())
        recorded = {p.domain for p in snapshot.probes}
        found |= await _hashes(snapshot, [d for d in expected if d in recorded])

    assert len(expected) > 40
    assert found == expected


# --- who may be read ---------------------------------------------------------------


async def test_a_homepage_robots_may_not_read_ends_the_lead_without_any_call() -> None:
    case = Case()
    case.robots.hosts["acme.com"] = _refusing("User-agent: *\nDisallow: /")

    failure = await case.failure()

    assert failure.error_type == "SiteRefused"
    assert case.probe.asked == []
    assert case.untouched()


@pytest.mark.parametrize("name", ["leadgen-probe", "TavilyBot"])
async def test_a_rule_for_either_of_our_names_counts(name: str) -> None:
    case = Case()
    case.robots.hosts["acme.com"] = _refusing(f"User-agent: {name}\nDisallow: /")

    assert (await case.failure()).error_type == "SiteRefused"
    assert case.untouched()


@pytest.mark.parametrize("status", [401, 403, 429, 451])
async def test_a_homepage_that_says_no_ends_the_lead_without_any_call(
    status: int,
) -> None:
    case = Case(probe=homepage(status=status))

    failure = await case.failure()

    assert (failure.error_type, str(status) in failure.message) == ("SiteRefused", True)
    assert case.untouched()


@pytest.mark.parametrize("status", [404, 500, 503])
async def test_other_error_pages_are_no_refusal(status: int) -> None:
    case = Case(
        [turn()],
        scoring=[verdict(QUOTE)],
        probe=homepage(status=status),
        web=FakeWeb(mapped=["https://acme.com/quote"], pages=[RFQ]),
    )

    assert isinstance(await case.assess(), AssessmentDone)


async def test_robots_txt_without_an_answer_means_nothing_may_be_read() -> None:
    case = Case()
    case.robots.hosts["acme.com"] = HostRules("no_answer", parse_robots(""))

    assert (await case.failure()).error_type == "SiteUnreachable"
    assert case.probe.asked == []
    assert case.untouched()


async def test_the_host_the_homepage_moved_to_has_rules_of_its_own() -> None:
    refused = Case(
        probe=homepage(url="https://www.acme.com/"),
        robots=FakeRobots(www_acme_com="disallowed"),
    )
    silent = Case(
        probe=homepage(url="https://www.acme.com/"),
        robots=FakeRobots(www_acme_com="no_answer"),
    )

    assert (await refused.failure()).error_type == "SiteRefused"
    assert (await silent.failure()).error_type == "SiteUnreachable"
    assert refused.untouched()
    assert silent.untouched()


@pytest.mark.parametrize(
    ("kind", "error_type"),
    [("unresolvable", "DomainUnresolvable"), ("unsafe", "UnsafeAddress")],
)
async def test_identity_errors_stay_what_they_are(
    kind: ProbeKind, error_type: str
) -> None:
    case = Case(
        probe=ProbeResult(
            kind=kind, final_domain=None, status_code=None, body="", hops=0
        )
    )
    case.robots.hosts["acme.com"] = HostRules(cast("Any", kind), parse_robots(""))

    assert (await case.failure()).error_type == error_type
    assert case.untouched()


# --- the first pass ----------------------------------------------------------------


async def test_the_first_pass_reads_only_what_robots_may_read() -> None:
    links = OWN_PAGES | {"https://jobs.example.net/acme/careers": "Careers"}
    case = Case(
        [turn()],
        scoring=[verdict(QUOTE, 1)],
        probe=homepage(links),
        robots=FakeRobots(acme_com__about="disallowed", jobs_example_net="no_answer"),
    )

    done = await case.assess()

    assert isinstance(done, AssessmentDone)
    [asked] = case.web.asked("extract")
    assert "https://acme.com/quote" in asked
    assert "https://acme.com/about" not in asked
    assert not any("jobs.example.net" in url for url in asked)


async def test_the_first_pass_never_searches_and_its_credits_count() -> None:
    case = Case(
        [turn()],
        scoring=[verdict(QUOTE, 1)],
        web=FakeWeb(mapped=["https://acme.com/quote"], pages=[RFQ]),
        probe=homepage({}, "Acme Supply"),
    )

    done = await case.assess()

    assert isinstance(done, AssessmentDone)
    assert case.web.asked("search") == []
    assert done.record is not None
    # Map with one result and Extract with one page.
    assert done.record.credits_used == case.trace.credits == 2


async def test_without_a_page_of_its_own_there_is_nothing_to_research() -> None:
    unreachable = ProbeResult(
        kind="unreachable", final_domain=None, status_code=None, body="", hops=0
    )
    case = Case(probe=unreachable, web=FakeWeb())

    failure = await case.failure()

    assert failure.error_type == "SiteUnreachable"
    assert (case.agent.prompts, case.scorer.prompts) == ([], [])


async def test_an_excluded_company_is_never_researched() -> None:
    settings = agent_settings(pipeline={"disqualifier_tokens": ["founded in toledo"]})
    case = Case(settings=settings)

    assert (await case.failure()).error_type == "ComplianceExcluded"
    assert case.agent.prompts == []


async def test_a_page_the_agent_opened_can_exclude_the_company_too() -> None:
    settings = agent_settings(pipeline={"disqualifier_tokens": ["franchise fee"]})
    history = page("https://acme.com/history", "Pay the franchise fee and join us.")
    case = Case(
        [turn(open_links(1)), turn()],
        settings=settings,
        web=FakeWeb(pages=[RFQ, ABOUT, history]),
    )

    assert (await case.failure()).error_type == "ComplianceExcluded"
    assert case.scorer.prompts == []


async def test_a_long_page_the_agent_opened_is_checked_to_its_end() -> None:
    settings = agent_settings(pipeline={"disqualifier_tokens": ["franchise fee"]})
    text = "We sell belts. " * 6_000 + "Pay the franchise fee and join us."
    assert 30_000 < len(text) < MAX_PAGE_CHARS
    case = Case(
        [turn(open_links(1)), turn()],
        settings=settings,
        web=FakeWeb(pages=[RFQ, ABOUT, page("https://acme.com/history", text)]),
    )

    assert (await case.failure()).error_type == "ComplianceExcluded"
    assert case.scorer.prompts == []


# --- what the scoring model reads --------------------------------------------------


def _research_with_a_story() -> list[Script]:
    note = {"document_index": 3, "name": "Acme Supply", "business": "same"}
    return [
        turn(search('"Acme Supply" ERP'), card=CARD),
        turn(open_links(2)),
        turn(
            FINISH,
            facts=[fact("software", P21, 3)],
            page_notes=[note],
        ),
    ]


async def test_excerpts_come_after_the_core_pages_and_before_the_rest() -> None:
    case = Case(
        _research_with_a_story(),
        scoring=[verdict(QUOTE, 1)],
        web=FakeWeb(pages=[RFQ, ABOUT], results=[[STORY]]),
    )

    done = await case.assess()

    assert isinstance(done, AssessmentDone)
    [seen] = case.seen
    assert [str(d.url) for d in seen.documents] == [
        "https://acme.com/",
        "https://acme.com/quote",
        "https://www.epicor.com/acme",
        "https://acme.com/about",
    ]
    assert done.record is not None
    assert done.record.pieces["software"].state == "found_outside"
    # The website contacts read the company's own pages only.
    assert {str(d.url) for d in done.site_documents} == {
        "https://acme.com/",
        "https://acme.com/quote",
        "https://acme.com/about",
    }


async def test_outside_facts_alone_never_qualify_a_lead() -> None:
    """A verdict that quotes only the story is sent back until the tries are gone."""
    only_outside = verdict("runs Prophet 21", 2, ai_readiness_score=10)
    case = Case(
        _research_with_a_story(),
        scoring=[only_outside] * 3,
        web=FakeWeb(pages=[RFQ, ABOUT], results=[[STORY]]),
    )

    with pytest.raises(UpstreamError):
        await case.assess()

    assert case.scorer.script == []
    [seen] = case.seen
    assert not seen.documents[2].is_first_party


def _record(*facts: tuple[str, str]) -> ResearchRecord:
    """A finished research whose accepted own-site facts are (url, quote)."""
    tokens = TokenCount(model="openai:test", input=0, output=0)
    pieces = {piece: ResearchedPiece(state="not_found") for piece in RESEARCH_PIECES}
    if facts:
        pieces["quoting_ordering"] = ResearchedPiece(
            state="found_own_site",
            facts=tuple(
                ResearchFact(
                    claim="a claim",
                    quote=quote,
                    url=url,
                    own_site=True,
                    date=None,
                    estimate=False,
                    old=False,
                )
                for url, quote in facts
            ),
        )
    return ResearchRecord(
        pieces=pieces,
        credits_used=1,
        credits_at_last_fact=None,
        stop_reason="finished",
        model="openai:test",
        prompt_version="v1",
        tokens=ResearchTokens(research=tokens, checks=tokens),
    )


def _choose(
    own: Sequence[SourceDocument],
    *facts: tuple[str, str],
    excerpts: Sequence[SourceDocument] = (),
) -> dict[str, SourceDocument]:
    """What the scoring model reads, by address and in order."""
    chosen = evidence_mod._for_scoring(
        own, excerpts, _record(*facts), "acme.com", agent_settings()
    )
    assert len(chosen) <= MAX_EVIDENCE_DOCUMENTS
    assert len(render_context(chosen)) <= MAX_CONTEXT_CHARS
    return {str(d.url): d for d in chosen}


def _reads(chosen: dict[str, SourceDocument], url: str, quote: str) -> bool:
    """Whether the scorer finds the quote on that very page."""
    if url not in chosen:
        return False
    [seen] = evidence_documents("acme.com", [chosen[url]])
    return quote_in_context(quote, seen.normalized_text)


HOME = page("https://acme.com/", "Acme Supply of Toledo.")


def _plain(count: int, text: str = "") -> list[SourceDocument]:
    """Own pages of no special type."""
    return [
        page(f"https://acme.com/p{n}", f"Page number {n} says this. {text}")
        for n in range(count)
    ]


def test_pages_that_back_a_fact_are_read_before_pages_without_one() -> None:
    plain = _plain(20)
    proven = [str(d.url) for d in plain[10:20]]
    facts = [(url, f"Page number {n} says this") for n, url in enumerate(proven, 10)]

    chosen = _choose([HOME, *plain], *facts)

    # Ten proven pages are more than enrichment_max_documents, so nothing fills up.
    assert list(chosen) == [str(HOME.url), *proven]


def test_pages_without_a_fact_only_fill_up_to_the_setting() -> None:
    plain = _plain(20)
    story = page("https://site.example.org/a", "Acme runs Prophet 21.")

    chosen = _choose(
        [HOME, *plain],
        (str(plain[15].url), "Page number 15 says this"),
        excerpts=[story],
    )

    limit = agent_settings().pipeline.enrichment_max_documents
    assert list(chosen) == [
        str(d.url) for d in [HOME, plain[15], story, *plain[: limit - 3]]
    ]


def test_a_proven_page_keeps_the_text_it_shares_with_an_unproven_one() -> None:
    shared = "Our counter staff take every order by telephone."
    unproven = page("https://acme.com/p1", f"{shared}\nFirst.")
    proven = page("https://acme.com/p2", f"{shared}\nSecond.")

    chosen = _choose(
        [HOME, unproven, proven], (str(proven.url), "take every order by telephone")
    )

    assert list(chosen) == [str(d.url) for d in (HOME, proven, unproven)]
    assert chosen[str(proven.url)].text == proven.text
    assert shared not in chosen[str(unproven.url)].text


def _long_page(name: str, quote: str) -> SourceDocument:
    """Far longer than a page may be, with the quote where nothing points to it."""
    filler = "\n".join(f"{name} filler line {n} about bearings" for n in range(600))
    return page(
        f"https://acme.com/{name}",
        f"{filler}\nWords before it. {quote}. Words after it.\n{filler} end",
    )


def test_a_quote_cut_away_from_a_long_page_comes_back_with_its_context() -> None:
    quote = "Two people at the counter key in each sheet"
    long = _long_page("p1", quote)
    url = str(long.url)
    before = _choose([HOME, long])[url].text
    assert quote not in before

    chosen = _choose([HOME, long], (url, quote), (url, quote.upper()))

    text = chosen[url].text
    head, _, passage = text.rpartition(f"\n{GAP_MARKER}\n")
    assert head == before.removesuffix(GAP_MARKER).rstrip()
    assert f"Words before it. {quote}. Words after it." in passage
    # Twice the same quote is one passage.
    assert text.count(quote) == 1


def test_a_quote_also_on_an_earlier_page_stays_on_the_page_of_its_fact() -> None:
    quote = "Two people at the counter key in each sheet"
    home = page("https://acme.com/", f"Acme Supply.\n{quote}")
    copy = page("https://acme.com/p1", quote)

    chosen = _choose([home, copy], (str(copy.url), quote))

    assert _reads(chosen, str(copy.url), quote)


def test_every_accepted_quote_is_read_when_the_long_pages_do_not_all_fit() -> None:
    """Twelve pages of 8,000 characters would be far over the limit."""
    facts = {f"p{n}": f"Clerk {n} keys in each sheet twice" for n in range(12)}
    own = [HOME, *(_long_page(name, quote) for name, quote in facts.items())]
    backed = [(f"https://acme.com/{name}", quote) for name, quote in facts.items()]

    chosen = _choose(own, *backed)

    assert [quote for url, quote in backed if not _reads(chosen, url, quote)] == []


def test_there_is_always_room_for_the_company_s_own_core_pages() -> None:
    long = "We quote by hand. " * 2_000
    own = [page("https://acme.com/", f"Home. {long}")] + [
        page(f"https://acme.com/{name}", f"{title}. {long}", title=title)
        for name, title in (("quote", "Request a Quote"), ("orders", "How to order"))
    ]
    excerpts = [
        page(f"https://site{n}.example.org/a", f"{n} " + "x" * 8_000) for n in range(20)
    ]

    chosen = _choose(own, excerpts=excerpts)

    assert list(chosen)[:3] == [str(d.url) for d in own]
    # Short excerpts may use every place that is left, but no more.
    short = [page(f"https://site{n}.example.org/a", f"Story {n}") for n in range(20)]
    chosen = _choose(own, excerpts=short)
    assert list(chosen) == [
        str(d.url) for d in [*own, *short[: MAX_EVIDENCE_DOCUMENTS - 3]]
    ]


# --- what a retry keeps ------------------------------------------------------------


async def test_a_scoring_retry_makes_no_research_call() -> None:
    first = Case([turn()], scoring=[busy(), busy(), busy()])
    with pytest.raises(UpstreamError):
        await first.assess(await first.memory())
    used = first.web.calls

    again = Case(scoring=[verdict(QUOTE, 1)], redis=first.redis)
    memory = await again.memory()
    done = await again.assess(memory)

    assert used
    assert isinstance(done, AssessmentDone)
    assert (again.web.calls, again.probe.asked, again.agent.prompts) == ([], [], [])
    assert again.seen[0].context_sha256 == first.seen[0].context_sha256
    assert done.record is not None
    assert done.record.credits_used == memory.credits_used == 1


async def test_a_research_cut_off_midway_is_scored_with_what_it_had() -> None:
    """The process dies in turn 2; the next attempt starts no new research."""

    class Died(BaseException):
        pass

    def die(prompt: str) -> dict[str, Any]:
        raise Died

    first = Case(
        [turn(search("acme supply erp"), card=CARD, facts=[]), die],
        web=FakeWeb(pages=[RFQ, ABOUT]),
    )
    with pytest.raises(BaseException):  # noqa: B017, PT011 - wrapped by the agent run
        await first.assess(await first.memory())

    again = Case(scoring=[verdict(QUOTE, 1)], redis=first.redis)
    done = await again.assess(await again.memory())

    assert isinstance(done, AssessmentDone)
    assert done.record is not None
    assert (done.record.stop_reason, done.record.cut_short) == ("interrupted", True)
    assert (again.web.calls, again.agent.prompts) == ([], [])


async def test_a_model_that_never_answered_starts_again_from_the_first_pass() -> None:
    first = Case([busy()] * 3)
    first_pauses = pytest.MonkeyPatch()
    first_pauses.setattr("leadgen.services.research_loop.RETRY_PAUSES_S", (0.0, 0.0))
    with first_pauses.context(), pytest.raises(UpstreamError):
        await first.assess(await first.memory())
    first_pauses.undo()

    again = Case([turn()], scoring=[verdict(QUOTE, 1)], redis=first.redis)
    memory = await again.memory()
    assert (memory.credits_used, memory.finished) == (1, False)
    done = await again.assess(memory)

    assert isinstance(done, AssessmentDone)
    # The pages are still there, so nothing was read again; the credit stays spent.
    assert (again.web.calls, again.probe.asked) == ([], [])
    assert len(again.agent.prompts) == 1
    assert done.record is not None
    assert done.record.credits_used == 1


async def test_credits_are_written_down_before_the_call_is_made() -> None:
    class Dying(FakeWeb):
        async def extract(self, urls: Sequence[str], **kwargs: Any) -> Any:
            raise SystemError("the process died")

    case = Case(web=Dying())
    with pytest.raises(SystemError):
        await case.assess(await case.memory())

    assert (await case.memory()).credits_used == 1


async def test_the_memory_holds_no_card_and_forgets_after_a_day() -> None:
    expiry: list[int | None] = []

    class Watching(MemoryRedis):
        async def set(
            self, key: str, value: str, *, nx: bool = False, ex: int | None = None
        ) -> bool | None:
            expiry.append(ex)
            return await super().set(key, value, nx=nx, ex=ex)

    case = Case(
        [turn(card=CARD | {"people": ["Jane Roe"]})],
        scoring=[verdict(QUOTE, 1)],
        redis=Watching(),
    )
    memory = await case.memory()
    await case.assess(memory)

    assert expiry
    assert set(expiry) == {MEMORY_TTL_S}
    assert memory.stored is not None
    assert "Jane Roe" not in memory.stored.model_dump_json()
    await memory.clear()
    assert case.redis.data == {}


async def test_a_redis_that_fails_loses_the_memory_but_not_the_lead(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken(MemoryRedis):
        async def set(self, *args: Any, **kwargs: Any) -> bool | None:
            raise RedisConnectionError("secret-host")

        async def delete(self, *keys: str) -> int:
            raise RedisConnectionError("secret-host")

    case = Case([turn()], scoring=[verdict(QUOTE, 1)], redis=Broken())
    memory = await case.memory()

    assert isinstance(await case.assess(memory), AssessmentDone)
    await memory.clear()
    assert "secret-host" not in caplog.text


async def test_a_memory_of_another_version_is_ignored() -> None:
    redis = MemoryRedis()
    memory = ResearchMemory(cast("Redis", redis), _LEAD)
    await memory.save(StoredResearch(pages=(StoredPage.of(RFQ),)))
    [key] = redis.data
    for damaged in ("not base85 \x00", "VPRomZ"):
        redis.data[key] = damaged
        fresh = ResearchMemory(cast("Redis", redis), _LEAD)
        await fresh.load()
        assert fresh.stored is None


def test_a_stored_page_comes_back_as_it_was() -> None:
    long = page("https://acme.com/quote", "word " * 20_000)

    stored = StoredPage.of(long).document()

    assert stored.text == long.text
    assert StoredPage.of(STORY).document().linked_domains == STORY.linked_domains
    assert isinstance(stored, SourceDocument)


# --- the check before the claim ----------------------------------------------------


class _Budget(UnlimitedBudget):
    def __init__(self, left: int, *, llm: bool = True) -> None:
        super().__init__()
        self.left = left
        self.llm = llm
        self.needs: list[int] = []

    async def is_exhausted(self, meter: Any, need: int = 1) -> bool:
        if meter == "llm":
            return not self.llm
        self.needs.append(need)
        return self.left < need


async def _waits(budget: _Budget, *, used: int = 0, finished: bool = False) -> bool:
    redis = MemoryRedis()
    memory = ResearchMemory(cast("Redis", redis), _LEAD)
    if used:
        await memory.note_credits(used)
    if finished:
        case = Case([turn()], scoring=[busy()] * 3, redis=redis)
        with pytest.raises(UpstreamError):
            await case.assess(await case.memory())
    settings = agent_settings()
    deps = make_deps(settings, cast("SessionFactory", None), budget=budget)
    return await must_wait_for_budget(deps, ResearchMemory(cast("Redis", redis), _LEAD))


async def test_a_lead_starts_only_with_all_its_credits_left() -> None:
    assert await _waits(_Budget(11))
    assert not await _waits(_Budget(12))
    # A retry needs only what is left of its own.
    assert not await _waits(_Budget(5), used=7)
    assert await _waits(_Budget(4), used=7)
    assert not await _waits(_Budget(0), used=12)


async def test_finished_evidence_needs_no_credits_but_still_a_model() -> None:
    assert not await _waits(_Budget(0), finished=True)
    assert await _waits(_Budget(100, llm=False), finished=True)


async def test_pages_mode_still_asks_for_one_credit() -> None:
    budget = _Budget(1)
    settings = agent_settings(research={"mode": "pages"})
    deps = make_deps(settings, cast("SessionFactory", None), budget=budget)

    assert not await must_wait_for_budget(deps, None)
    assert budget.needs == [1]
