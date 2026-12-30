"""Scripted stand-ins for the research agent, the fact check and the web (LG-020)."""

from collections.abc import Callable, Sequence
from typing import Any, cast

from pydantic import HttpUrl
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen.agents.fact_check import build_fact_check_agent
from leadgen.agents.qualification import build_qualification_agent_v5
from leadgen.agents.research import build_research_agent
from leadgen.clients.probe import ProbeResult
from leadgen.clients.tavily import ExtractResult, SearchResult, SourceDocument
from leadgen.config.settings import Settings
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research import ExtractDepth, SearchDepth
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.services.deps import (
    PageVisitor,
    PipelineDeps,
    QualifierV5,
    Researcher,
)
from leadgen.services.robots import HostRules, RobotsGate, RobotsVerdict
from leadgen.utils.domains import domains_in_text
from leadgen.utils.robots import parse_robots
from tests.support.pipeline import StubSearch, make_deps

type Json = dict[str, Any]
# What one request gets: an answer, an error, or a function of the prompt.
type Script = Json | Exception | Callable[[str], Json]

FINISH: Json = {"kind": "finish"}


def page(url: str, text: str, *, title: str = "", raw: bool = True) -> SourceDocument:
    """A page as the Tavily client hands it over, with the sites it names."""
    return SourceDocument(
        url=HttpUrl(url),
        title=title,
        text=text,
        used_raw=raw,
        snippet=text[:60],
        linked_domains=domains_in_text(text),
    )


def turn(move: Json | None = None, **parts: Any) -> Json:
    return {"card": {}, "move": move or FINISH} | parts


def fact(piece: str, quote: str, index: int, **more: Any) -> Json:
    return {
        "piece": piece,
        "claim": f"claim about {piece}",
        "quote": quote,
        "document_index": index,
    } | more


def search(words: str, piece: str = "software", depth: str = "basic") -> Json:
    return {"kind": "search", "piece": piece, "words": words, "depth": depth}


def open_links(*numbers: int) -> Json:
    return {"kind": "open", "links": list(numbers)}


def busy() -> ModelHTTPError:
    return ModelHTTPError(503, "test")


def _prompt(messages: list[ModelMessage]) -> str:
    first = messages[0]
    assert isinstance(first, ModelRequest)
    [part] = [p for p in first.parts if isinstance(p, UserPromptPart)]
    return str(part.content)


class ScriptedAgent:
    """Answers each request with the next entry; keeps the prompts it was sent."""

    def __init__(self, script: Sequence[Script] = ()) -> None:
        self.script = list(script)
        self.prompts: list[str] = []

    def model(self) -> Model:
        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            self.prompts.append(_prompt(messages))
            assert self.script, "one request too many"
            answer = self.script.pop(0)
            if isinstance(answer, Exception):
                raise answer
            args = answer(self.prompts[-1]) if callable(answer) else answer
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

        return FunctionModel(respond)


class Checker(ScriptedAgent):
    """The fact check: supports everything unless the script says otherwise."""

    def model(self) -> Model:
        scripted = super().model()
        assert isinstance(scripted, FunctionModel)
        function = scripted.function
        assert function is not None

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if not self.script:
                count = _prompt(messages).count("<item ")
                self.script.append(verdicts(*["supported"] * count))
            return cast(ModelResponse, function(messages, info))

        return FunctionModel(respond)


def verdicts(*answers: str) -> Json:
    return {
        "verdicts": [
            {"item": number, "verdict": answer}
            for number, answer in enumerate(answers, start=1)
        ]
    }


class FakeWeb(StubSearch):
    """
    ``results`` are the answers to the searches, in order; ``pages`` what Extract
    finds. ``calls`` keeps (call, what was asked).
    """

    def __init__(
        self,
        *,
        results: Sequence[Sequence[SourceDocument] | Exception] = (),
        pages: Sequence[SourceDocument] = (),
        mapped: Sequence[str] | Exception = (),
        credits: int | None = None,
        extract_error: Exception | None = None,
    ) -> None:
        self.results = list(results)
        self.pages = {str(p.url): p for p in pages}
        self.mapped = mapped
        self.credits = credits
        self.extract_error = extract_error
        self.calls: list[tuple[str, Any]] = []

    def asked(self, name: str) -> list[Any]:
        return [asked for call, asked in self.calls if call == name]

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        assert raw
        self.calls.append(("search", (str(query), depth)))
        found = self.results.pop(0) if self.results else []
        if isinstance(found, Exception):
            raise found
        return SearchResult(
            query=str(query),
            documents=list(found),
            response_time_s=0.0,
            credits=self.credits,
        )

    async def map(self, url: str, **kwargs: Any) -> list[str]:
        self.calls.append(("map", url))
        if isinstance(self.mapped, Exception):
            raise self.mapped
        return list(self.mapped)

    async def extract(
        self, urls: Sequence[str], *, timeout_s: float, depth: ExtractDepth = "basic"
    ) -> ExtractResult:
        self.calls.append(("extract", list(urls)))
        if self.extract_error is not None:
            raise self.extract_error
        found = [self.pages[url] for url in urls if url in self.pages]
        return ExtractResult(
            documents=found, succeeded=len(found), failed=len(urls) - len(found)
        )


def tavily_error(error_type: str = "Boom", *, retryable: bool = True) -> UpstreamError:
    return UpstreamError(
        service="tavily", retryable=retryable, status_code=None, error_type=error_type
    )


class FakeRobots:
    """Allows everything but the hosts and pages named in ``refused``."""

    def __init__(self, **refused: RobotsVerdict) -> None:
        self.refused: dict[str, RobotsVerdict] = {
            key.replace("__", "/").replace("_", "."): v for key, v in refused.items()
        }
        self.checked: list[str] = []
        self.hosts: dict[str, HostRules] = {}

    async def host(self, host: str) -> HostRules:
        """No rules for anybody, unless ``hosts`` says otherwise."""
        return self.hosts.get(host, HostRules("no_rules", parse_robots("")))

    async def check(self, urls: Any) -> dict[str, RobotsVerdict]:
        found: dict[str, RobotsVerdict] = {}
        for url in urls:
            self.checked.append(url)
            verdict = [v for key, v in self.refused.items() if key in url]
            found[url] = verdict[0] if verdict else "allowed"
        return found


class FakePages:
    """The company's site, which still serves every page."""

    def __init__(self) -> None:
        self.visited: list[str] = []

    async def visit(self, url: str, domain: NormalizedDomain) -> ProbeResult:
        self.visited.append(url)
        return homepage(url=url)


def agent_settings(**overrides: Any) -> Settings:
    """Settings of a server in agent mode; nothing in them can be reached."""
    values: dict[str, Any] = {
        "postgres": {"dsn": "postgresql+asyncpg://u:p@localhost:1/x"},
        "redis": {"url": "redis://localhost:1/0"},
        "tavily": {"api_key": "tvly-test"},
        "llm": {"api_key": "sk-test", "agent_retries": 2},
        "embedding": {"api_key": "sk-test", "dimension": 64},
        "qdrant": {"url": "http://localhost:1", "api_key": "q-test"},
        "qualification": {"prompt_version": "v5"},
        "research": {"mode": "agent"},
    }
    return Settings(_env_file=None, **(values | overrides))


def _scoring_model(checker: Checker, scorer: ScriptedAgent) -> Model:
    models = {"submit_checks": checker.model()}
    scoring = scorer.model()

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        chosen = models.get(info.output_tools[0].name, scoring)
        assert isinstance(chosen, FunctionModel)
        assert chosen.function is not None
        return cast(ModelResponse, chosen.function(messages, info))

    return FunctionModel(respond)


def verdict(quote: str, index: int = 0, **changes: Any) -> Json:
    """What the scoring model submits: a distributor that qualifies."""
    return {
        "company_name": "Acme Supply",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [{"document_index": index, "text": quote}],
        "business_type": "distributor",
        "stated_employees": None,
        "stated_locations": None,
        "pain_points_detected": ["Quotes are emailed"],
        "needs_automation": True,
        "ai_readiness_score": 8,
        "personalized_pitch_angle": "Automate quoting.",
        "reasoning": "Quotes are handled by hand.",
    } | changes


class FakeProbe:
    """The homepage of every lead."""

    def __init__(self, result: ProbeResult) -> None:
        self.result = result
        self.asked: list[str] = []

    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        self.asked.append(domain)
        return self.result

    async def aclose(self) -> None:
        return None


def homepage(
    links: dict[str, str] | None = None,
    text: str = "",
    *,
    url: str = "https://acme.com/",
    status: int = 200,
) -> ProbeResult:
    anchors = "".join(
        f'<a href="{h}">{label}</a>' for h, label in (links or {}).items()
    )
    return ProbeResult(
        kind="ok",
        final_domain=None,
        status_code=status,
        body=f"<title>Acme</title><p>{text}</p>{anchors}",
        hops=0,
        final_url=url,
    )


def agent_deps(
    settings: Settings,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    agent: ScriptedAgent | None = None,
    checker: Checker | None = None,
    web: StubSearch | None = None,
    robots: Any | None = None,
    pages: PageVisitor | None = None,
    scorer: ScriptedAgent | None = None,
    **more: Any,
) -> PipelineDeps:
    """``checker`` and ``scorer`` share the scoring model, as in production."""
    researcher = Researcher(
        agent=build_research_agent(settings.llm, "research prompt"),
        model=(agent or ScriptedAgent()).model(),
        checker=build_fact_check_agent(settings.llm, "fact check prompt"),
        robots=cast(RobotsGate, robots or FakeRobots()),
        pages=pages or FakePages(),
    )
    return make_deps(
        settings,
        cast("async_sessionmaker[AsyncSession]", session_factory),
        search=web or FakeWeb(),
        model=_scoring_model(checker or Checker(), scorer or ScriptedAgent()),
        qualifier=QualifierV5(
            build_qualification_agent_v5(settings.llm, "qualification prompt")
        ),
        researcher=researcher,
        **more,
    )
