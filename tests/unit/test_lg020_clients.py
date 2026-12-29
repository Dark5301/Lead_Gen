"""LG-020 B2: robots.txt, the source list and what Tavily tells the research agent."""

import asyncio
import gzip
import socket
from collections.abc import Awaitable, Callable
from typing import Any, cast

import httpx
import pytest
from pydantic import SecretStr

from leadgen.clients.probe import HostProbe, RobotsAnswer
from leadgen.clients.tavily import (
    ExtractResult,
    MappedUrls,
    SearchResult,
    SourceDocument,
    TavilySearchClient,
    build_tavily_client,
)
from leadgen.config.settings import TavilyConfig
from leadgen.domain.errors import UpstreamError
from leadgen.services.budget import BudgetGuard
from leadgen.services.deps import MeteredTavilyClient
from leadgen.services.robots import NO_ANSWER_TTL_S, RULES_TTL_S, RobotsGate
from leadgen.utils.domains import PLATFORM_DOMAINS
from leadgen.utils.robots import parse_robots
from leadgen.utils.source_list import GOOD_SOURCES, WEAK_SOURCES, source_rank
from tests.support.http import on_the_wire

_PUBLIC = "93.184.216.34"

# --- the parser --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "path", "allowed"),
    [
        ("", "/", True),
        ("<!doctype html><p>Not a robots file</p>", "/", True),
        ("User-agent: *\nDisallow: /", "/", False),
        ("User-agent: *\nDisallow:", "/", True),
        ("User-agent: *\nDisallow: /quotes", "/quotes/new", False),
        ("User-agent: *\nDisallow: /quotes", "/", True),
        # Our name, Tavily's name, and either of them is enough to refuse.
        ("User-agent: leadgen-probe\nDisallow: /", "/", False),
        ("User-agent: TAVILYBOT\nDisallow: /", "/", False),
        ("User-agent: TavilyBot/1.0\nDisallow: /", "/", False),
        ("User-agent: Googlebot\nDisallow: /", "/", True),
        # A shorter name is another robot.
        ("User-agent: bot\nDisallow: /", "/", True),
        # A group of its own replaces "*" for that robot only.
        ("User-agent: *\nDisallow: /\n\nUser-agent: TavilyBot\nDisallow:", "/", False),
        (
            "User-agent: *\nDisallow: /\n"
            "User-agent: TavilyBot\nUser-agent: leadgen-probe\nAllow: /",
            "/",
            True,
        ),
        # Two groups for one robot are one group.
        ("User-agent: *\nDisallow: /a\nUser-agent: *\nDisallow: /b", "/b", False),
        ("User-agent: *\nDisallow: /a\nUser-agent: *\nDisallow: /b", "/a", False),
        # The longest pattern wins, whatever the order; allow wins a tie.
        ("User-agent: *\nDisallow: /\nAllow: /quote", "/quote", True),
        ("User-agent: *\nAllow: /quote\nDisallow: /*", "/quote", True),
        ("User-agent: *\nAllow: /q\nDisallow: /quote", "/quote", False),
        ("User-agent: *\nDisallow: /quote\nAllow: /quote", "/quote", True),
        # Wildcards.
        ("User-agent: *\nDisallow: /*.pdf$", "/a/b.pdf", False),
        ("User-agent: *\nDisallow: /*.pdf$", "/a/b.pdf?x=1", True),
        ("User-agent: *\nDisallow: /*.pdf$", "/a.pdf/b.pdf", False),
        ("User-agent: *\nDisallow: /*?", "/shop?page=2", False),
        ("User-agent: *\nDisallow: /*?", "/shop", True),
        ("User-agent: *\nDisallow: /a*b*c", "/a-x-b-y-c-z", False),
        ("User-agent: *\nDisallow: /a*b*c", "/a-x-c-y-b", True),
        ("User-agent: *\nDisallow: /exact$", "/exact", False),
        ("User-agent: *\nDisallow: /exact$", "/exactly", True),
        # Spelling: escapes, comments, a byte order mark, old line ends.
        ("User-agent: *\nDisallow: /caf%c3%a9", "/café", False),
        ("User-agent: *\nDisallow: /%71uote", "/quote", False),
        ("User-agent: * # all\r\nDisallow: /x # why\r\n", "/x", False),
        ("\ufeffUser-agent: *\nDisallow: /", "/", False),
        ("Disallow: /\nUser-agent: *\nCrawl-delay: 5", "/", True),
        ("User-agent: *\nCrawl-delay: 5\nDisallow: /", "/", False),
        ("User-agent: *\nDisallow: /", "/robots.txt", True),
    ],
)
def test_the_parser_follows_rfc_9309(text: str, path: str, allowed: bool) -> None:
    assert parse_robots(text).allows(f"https://acme.com{path}") is allowed


def test_many_wildcards_are_matched_quickly() -> None:
    rules = parse_robots("User-agent: *\nDisallow: /" + "*a" * 500 + "$")

    assert rules.allows("https://acme.com/" + "a" * 5_000 + "b")


# --- fetching it -------------------------------------------------------------------

Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


class _Net:
    def __init__(
        self, handler: Handler, dns: dict[str, list[str] | OSError] | None = None
    ) -> None:
        self.urls: list[str] = []
        self._handler = handler
        self._dns = dns or {}

    async def resolve(self, host: str) -> list[str]:
        answer = self._dns.get(host, [_PUBLIC])
        if isinstance(answer, OSError):
            raise answer
        return answer

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        response = self._handler(request)
        if not isinstance(response, httpx.Response):
            response = await response
        return on_the_wire(response)

    async def robots(self, host: str) -> RobotsAnswer:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), follow_redirects=False
        )
        probe = HostProbe(client, timeout_s=5.0, resolver=self.resolve)
        try:
            return await probe.robots(host)
        finally:
            await probe.aclose()


def _boom(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no", request=request)


async def test_the_first_address_that_answers_counts() -> None:
    net = _Net(lambda _: httpx.Response(200, text="User-agent: *\nDisallow: /"))

    answer = await net.robots("acme.com")

    assert answer == RobotsAnswer("rules", "User-agent: *\nDisallow: /")
    assert net.urls == ["https://acme.com/robots.txt"]


async def test_a_domain_is_tried_at_the_same_three_addresses_as_its_homepage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            return _boom(request)
        return httpx.Response(404)

    net = _Net(handler)

    assert (await net.robots("acme.com")).kind == "no_rules"
    assert net.urls == [
        "https://acme.com/robots.txt",
        "https://www.acme.com/robots.txt",
        "http://acme.com/robots.txt",
    ]


async def test_another_host_is_asked_for_its_own_file() -> None:
    net = _Net(_boom)

    assert (await net.robots("jobs.acme.com")).kind == "no_answer"
    assert net.urls == [
        "https://jobs.acme.com/robots.txt",
        "http://jobs.acme.com/robots.txt",
    ]


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (204, "rules"),
        (400, "no_rules"),
        (403, "no_rules"),
        (404, "no_rules"),
        (429, "no_rules"),
        (500, "no_answer"),
        (503, "no_answer"),
    ],
)
async def test_what_a_status_means(status: int, kind: str) -> None:
    assert (await _Net(lambda _: httpx.Response(status)).robots("acme.com")).kind == (
        kind
    )


async def test_a_slow_host_does_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HostProbe, "ROBOTS_TIMEOUT_S", 0.05)

    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    net = _Net(slow)

    assert (await net.robots("acme.com")).kind == "no_answer"
    # One limit for all three addresses.
    assert len(net.urls) == 1


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254"])
async def test_a_private_address_is_never_asked(address: str) -> None:
    net = _Net(_boom, {"acme.com": [address]})

    assert (await net.robots("acme.com")).kind == "unsafe"
    assert net.urls == []


async def test_a_redirect_to_a_private_address_is_not_followed() -> None:
    net = _Net(
        lambda _: httpx.Response(301, headers={"Location": "http://inside.example/"}),
        {"inside.example": ["10.0.0.5"]},
    )

    assert (await net.robots("acme.com")).kind == "unsafe"
    assert net.urls == ["https://acme.com/robots.txt"]


async def test_a_name_that_does_not_exist_is_told_apart() -> None:
    gone = socket.gaierror(socket.EAI_NONAME, "no such name")
    net = _Net(_boom, {"acme.com": gone, "www.acme.com": gone})

    assert (await net.robots("acme.com")).kind == "unresolvable"


async def test_five_redirects_are_followed_also_to_another_site() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        step = int(request.url.params.get("n", 0))
        if step == 5:
            return httpx.Response(200, text="User-agent: *\nDisallow: /")
        return httpx.Response(
            302, headers={"Location": f"https://other.example/r?n={step + 1}"}
        )

    assert (await _Net(handler).robots("acme.com")).kind == "rules"


async def test_more_redirects_mean_there_is_no_file() -> None:
    net = _Net(lambda r: httpx.Response(302, headers={"Location": str(r.url)}))

    assert (await net.robots("acme.com")).kind == "no_rules"
    assert len(net.urls) == 6


async def test_the_file_is_read_up_to_its_limit() -> None:
    text = "#" * HostProbe.ROBOTS_MAX_BYTES + "\nUser-agent: *\nDisallow: /"
    answer = await _Net(lambda _: httpx.Response(200, text=text)).robots("acme.com")

    assert len(answer.text) == 500 * 1024


@pytest.mark.parametrize(
    ("encoding", "body", "kind"),
    [
        ("gzip", gzip.compress(b"User-agent: *\nDisallow: /"), "rules"),
        ("gzip", b"not gzip at all", "no_answer"),
        ("br", b"anything", "no_answer"),
    ],
)
async def test_a_compressed_file_is_opened_or_counts_as_no_answer(
    encoding: str, body: bytes, kind: str
) -> None:
    """An unread file must never look like one without rules."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Encoding": encoding},
            stream=httpx.ByteStream(body),
        )

    answer = await _Net(handler).robots("acme.com")

    assert answer.kind == kind
    if kind == "rules":
        assert not parse_robots(answer.text).allows("https://acme.com/")


async def test_a_gzip_bomb_stops_at_the_limit() -> None:
    bomb = gzip.compress(b"#" * 50_000_000)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(bomb)
        )

    answer = await _Net(handler).robots("acme.com")

    assert len(answer.text) == HostProbe.ROBOTS_MAX_BYTES


# --- the gate ----------------------------------------------------------------------


class _Fetcher:
    def __init__(self, **answers: RobotsAnswer) -> None:
        self.asked: list[str] = []
        self.together = 0
        self._running = 0
        self._answers = {k.replace("_", "."): v for k, v in answers.items()}

    async def robots(self, host: str) -> RobotsAnswer:
        self.asked.append(host)
        self._running += 1
        self.together = max(self.together, self._running)
        await asyncio.sleep(0)
        self._running -= 1
        return self._answers.get(host, RobotsAnswer("no_rules"))


async def test_every_page_is_judged_by_its_own_host() -> None:
    fetcher = _Fetcher(
        a_com=RobotsAnswer("rules", "User-agent: *\nDisallow: /private"),
        b_com=RobotsAnswer("no_answer"),
        c_com=RobotsAnswer("unsafe"),
    )
    pages = {
        "https://a.com/private/x": "disallowed",
        "https://a.com/open": "allowed",
        "https://www.a.com/private/x": "allowed",
        "https://b.com/": "no_answer",
        "https://c.com/": "no_answer",
        "nonsense": "no_answer",
    }

    assert await RobotsGate(fetcher).check(pages) == pages
    assert sorted(fetcher.asked) == ["a.com", "b.com", "c.com", "www.a.com"]
    assert fetcher.together == 4


async def test_rules_are_kept_for_a_day_and_silence_for_ten_minutes() -> None:
    now = 0.0
    fetcher = _Fetcher(b_com=RobotsAnswer("no_answer"))
    gate = RobotsGate(fetcher, clock=lambda: now)

    async def ask() -> list[str]:
        fetcher.asked.clear()
        await gate.check(["https://a.com/", "https://b.com/"])
        return list(fetcher.asked)

    assert await ask() == ["a.com", "b.com"]
    now = NO_ANSWER_TTL_S - 1
    assert await ask() == []
    now = NO_ANSWER_TTL_S + 1
    assert await ask() == ["b.com"]
    now = RULES_TTL_S + 1
    assert await ask() == ["a.com", "b.com"]


# --- the source list ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "rank"),
    [
        ("https://www.sage.com/story", "good"),
        ("https://sage.com/", "good"),
        ("https://message.com/", "neutral"),
        ("https://sage.com.example.org/", "neutral"),
        ("https://find-and-update.company-information.service.gov.uk/x", "good"),
        ("https://dynamics.microsoft.com/case", "good"),
        ("https://rocketreach.co/acme", "weak"),
        ("www.yellowpages.com", "weak"),
        ("https://www.tavily.com/company/acme", "weak"),
        ("https://acme.all.biz/", "weak"),
        ("https://small.biz/", "neutral"),
        ("https://acme.com/", "neutral"),
        ("http://[broken", "neutral"),
    ],
)
def test_a_source_is_matched_on_whole_labels(url: str, rank: str) -> None:
    assert source_rank(url) == rank


def test_the_lists_do_not_overlap() -> None:
    assert not GOOD_SOURCES & WEAK_SOURCES
    # Never shown at all, so ranking them would mislead (D2).
    assert not (GOOD_SOURCES | WEAK_SOURCES) & PLATFORM_DOMAINS
    assert {
        "microsoft.com",
        "advantive.com",
        "sana-commerce.com",
        "oroinc.com",
        "tecsys.com",
    } <= GOOD_SOURCES


# --- Tavily ------------------------------------------------------------------------


class _Sdk:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def search(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.response

    async def extract(self, urls: list[str], **kwargs: Any) -> Any:
        return await self.search(**kwargs)

    async def map(self, url: str, **kwargs: Any) -> Any:
        return await self.search(**kwargs)


def _client(response: Any) -> tuple[TavilySearchClient, _Sdk]:
    sdk = _Sdk(response)
    config = TavilyConfig(api_key=SecretStr("tvly-test"))
    return TavilySearchClient(cast(Any, sdk), config), sdk


_PAGE = "Customer: [Acme](https://www.acme.com/about) and info@bolt.co.uk ![x](a.png)"


async def test_linked_domains_are_read_before_the_links_are_removed() -> None:
    client, _ = _client(
        {
            "results": [
                {
                    "url": "https://epicor.com/story",
                    "title": "T",
                    "content": "A [short](https://x.example/) extract",
                    "raw_content": _PAGE,
                    "score": 0.5,
                }
            ]
        }
    )

    [document] = (await client.search("q", depth="basic", raw=True)).documents

    assert "acme.com" not in document.text
    assert {"acme.com", "bolt.co.uk"} <= document.linked_domains
    assert document.snippet == "A short extract"
    assert document.revised(text="y").linked_domains == document.linked_domains


async def test_an_extracted_page_has_them_too() -> None:
    client, _ = _client({"results": [{"url": "https://e.com/a", "raw_content": _PAGE}]})

    [document] = (await client.extract(["https://e.com/a"], timeout_s=5)).documents

    assert "acme.com" in document.linked_domains


def test_nothing_new_is_written_to_a_snapshot() -> None:
    document = SourceDocument.model_validate(
        {
            "url": "https://e.com/a",
            "title": "T",
            "text": "x",
            "used_raw": True,
            "snippet": "s",
            "linked_domains": frozenset({"acme.com"}),
        }
    )
    search = SearchResult(
        query="q", documents=[document], response_time_s=0.0, credits=2
    )
    extract = ExtractResult(documents=[], succeeded=0, failed=0, credits=2)

    assert set(document.model_dump()) == {"url", "title", "text", "used_raw"}
    assert set(search.model_dump()) == {"query", "documents", "response_time_s"}
    assert set(extract.model_dump()) == {"documents", "succeeded", "failed"}


@pytest.mark.parametrize(
    ("usage", "credits"),
    [
        ({"credits": 2}, 2),
        ({"credits": 0}, 0),
        ({"credits": 1.5}, 2),
        ({}, None),
        (None, None),
        ({"credits": "2"}, None),
        ({"credits": True}, None),
        ({"credits": -1}, None),
        ({"credits": float("nan")}, None),
    ],
)
async def test_every_call_asks_for_its_credits(
    usage: object, credits: int | None
) -> None:
    client, sdk = _client({"results": [], "usage": usage})

    search = await client.search("q", depth="basic", raw=True)
    extract = await client.extract(["https://e.com/a"], timeout_s=5)
    urls = await client.map(
        "https://e.com/",
        max_depth=1,
        limit=5,
        select_domains=(),
        exclude_paths=(),
        timeout_s=5,
    )

    assert isinstance(urls, MappedUrls)
    assert [search.credits, extract.credits, urls.credits] == [credits] * 3
    assert [call["include_usage"] for call in sdk.calls] == [True] * 3


class _Meter:
    def __init__(self) -> None:
        self.total = 0

    async def record(self, meter: str, amount: int = 1) -> None:
        self.total += amount


@pytest.mark.parametrize(
    ("reported", "search", "extract", "mapped"),
    # Our own rule: 2 for an advanced search, 1 for one page, 1 for one URL.
    [(None, 2, 1, 1), (0, 2, 1, 1), (1, 2, 1, 1), (5, 5, 5, 5)],
)
async def test_the_larger_of_the_rule_and_the_report_counts(
    reported: int | None, search: int, extract: int, mapped: int
) -> None:
    usage = None if reported is None else {"credits": reported}
    client, sdk = _client(None)
    totals = []
    for call in ("search", "extract", "map"):
        meter = _Meter()
        metered = MeteredTavilyClient(client, cast(BudgetGuard, meter))
        page = {"url": "https://e.com/a", "raw_content": "page"}
        sdk.response = {"results": [page], "usage": usage}
        if call == "search":
            sdk.response["results"] = []
            await metered.search("q", depth="advanced", raw=True)
        elif call == "extract":
            await metered.extract(["https://e.com/a"], timeout_s=5)
        else:
            sdk.response["results"] = ["https://e.com/a"]
            await metered.map(
                "https://e.com/",
                max_depth=1,
                limit=5,
                select_domains=(),
                exclude_paths=(),
                timeout_s=5,
            )
        totals.append(meter.total)

    assert totals == [search, extract, mapped]


def _account(handler: Handler) -> tuple[TavilySearchClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        response = handler(request)
        return response if isinstance(response, httpx.Response) else await response

    account = httpx.AsyncClient(
        transport=httpx.MockTransport(handle), headers={"Authorization": "Bearer K"}
    )
    config = TavilyConfig(api_key=SecretStr("tvly-test"))
    return TavilySearchClient(cast(Any, _Sdk(None)), config, account=account), seen


@pytest.mark.parametrize(
    ("key", "account", "left"),
    [
        ((150, 1000), (500, 15000), 850),
        ((150, None), (500, 1000), 500),
        ((150, None), (500, None), None),
        ((1200, 1000), (1200, 5000), 0),
    ],
)
async def test_the_balance_is_what_the_key_may_still_use(
    key: tuple[int, int | None], account: tuple[int, int | None], left: int | None
) -> None:
    answer = {
        "key": {"usage": key[0], "limit": key[1], "search_usage": 1},
        "account": {"plan_usage": account[0], "plan_limit": account[1]},
    }
    client, seen = _account(lambda _: httpx.Response(200, json=answer))

    assert await client.credits_left() == left
    assert [(r.method, str(r.url)) for r in seen] == [
        ("GET", "https://api.tavily.com/usage")
    ]


@pytest.mark.parametrize(
    ("response", "error_type"),
    [
        (httpx.Response(401), "HTTPStatusError"),
        (
            httpx.Response(302, headers={"Location": "https://evil.example/"}),
            "HTTPStatusError",
        ),
        (httpx.Response(200, text="SECRET-BODY"), "MalformedResponse"),
        (httpx.Response(200, json={"key": {}}), "MalformedResponse"),
        (None, "ConnectError"),
    ],
)
async def test_a_failed_balance_names_only_the_error(
    response: httpx.Response | None, error_type: str
) -> None:
    client, seen = _account(lambda r: _boom(r) if response is None else response)

    with pytest.raises(UpstreamError) as caught:
        await client.credits_left()

    assert caught.value.error_type == error_type
    assert "SECRET" not in str(caught.value)
    assert caught.value.__cause__ is None
    # A redirect is never followed: the key goes to one address only.
    assert len(seen) == 1


async def test_the_real_usage_client_never_follows_redirects_or_shows_the_key() -> None:
    client = build_tavily_client(TavilyConfig(api_key=SecretStr("tvly-hidden")))
    account = client._account
    assert account is not None
    try:
        assert account.follow_redirects is False
        assert "tvly-hidden" not in repr(account.headers)
        assert "tvly-hidden" not in repr(client)
    finally:
        await client.aclose()
    assert account.is_closed
