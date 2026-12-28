"""Find the pages that show how a company works (LG-016)."""

import asyncio
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urldefrag

from pydantic import HttpUrl, ValidationError

from leadgen.clients.probe import ProbeResult
from leadgen.clients.tavily import MAX_PAGE_CHARS, TITLE_MAX_CHARS, SourceDocument
from leadgen.config.settings import ResearchConfig
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research import (
    PAGE_TYPES,
    ExtractDepth,
    PageType,
    SearchDepth,
    extract_credits,
    map_credits,
    search_credits,
)
from leadgen.domain.research_schemas import ResearchRecord
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.deps import SearchClient
from leadgen.utils.domains import domains_of_urls
from leadgen.utils.html_text import Link, read_html
from leadgen.utils.page_picker import MAP_EXCLUDE_PATHS, PickedPage, pick_pages
from leadgen.utils.text import truncate
from leadgen.utils.urls import url_key

EXTRACT_DEPTH: Final[ExtractDepth] = "basic"
FALLBACK_SEARCH_DEPTH: Final[SearchDepth] = "basic"

# The Tavily account itself is refused: a bad key, or the plan's credits are
# spent. Research must stop then, even with a homepage in hand, or leads would be
# scored and stored on far less evidence than the others.
ACCOUNT_ERRORS: Final[frozenset[str]] = frozenset(
    {"ForbiddenError", "InvalidAPIKeyError", "MissingAPIKeyError"}
)

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Homepage:
    document: SourceDocument = field(repr=False)
    links: tuple[Link, ...] = field(repr=False)


@dataclass(slots=True)
class ResearchTrace:
    """
    What research did for one company, filled in while it runs.

    The caller owns it, so it still tells the story when research raises. Holds
    no page text and no link labels. Of the links it keeps only the domains, and
    those are for the duplicate check alone: never report, log or trace them.
    """

    map_ran: bool = False
    map_error: str | None = None
    extract_failed: int = 0
    extract_error: str | None = None
    fallback_ran: bool = False
    fallback_error: str | None = None
    # What the calls cost; during a replay, what they would have cost.
    credits: int = 0
    # Set once the documents for the model are chosen.
    homepage_used: bool = False
    page_types: tuple[PageType, ...] = ()
    # In agent mode: what the research agent did, and its model requests (LG-020).
    record: ResearchRecord | None = field(default=None, repr=False)
    agent_requests: int = 0
    # Registrable domains the homepage links to, the company's own included.
    linked_domains: frozenset[NormalizedDomain] = field(
        default_factory=frozenset, repr=False
    )
    _homepage_key: str | None = field(default=None, repr=False)
    _types: dict[str, PageType] = field(default_factory=dict, repr=False)

    def found(self, homepage: Homepage | None, picked: Sequence[PickedPage]) -> None:
        if homepage is not None:
            self._homepage_key = url_key(str(homepage.document.url))
            self.linked_domains = domains_of_urls(link.url for link in homepage.links)
        self._types = {url_key(page.url): page.type for page in picked}

    def used(self, urls: Iterable[str]) -> None:
        """Record which of the found pages the model receives."""
        keys = {url_key(url) for url in urls}
        self.homepage_used = self._homepage_key in keys
        types = {kind for key, kind in self._types.items() if key in keys}
        self.page_types = tuple(kind for kind in PAGE_TYPES if kind in types)


async def read_homepage(probe: ProbeResult | None) -> Homepage | None:
    """
    The homepage the probe already fetched, as evidence, or None.

    Only a 2xx answer counts: the text of a block page or a "not found" page
    says nothing about the company.
    """
    if (
        probe is None
        or probe.kind != "ok"
        or probe.final_url is None
        or probe.status_code is None
        or not 200 <= probe.status_code < 300
    ):
        return None
    # A megabyte of HTML takes a while to parse; keep the event loop free.
    page = await asyncio.to_thread(read_html, probe.body, probe.final_url)
    if not page.text:
        return None
    try:
        url = HttpUrl(urldefrag(probe.final_url).url)
    except ValidationError:
        return None
    return Homepage(
        document=SourceDocument(
            url=url,
            title=truncate(page.title, TITLE_MAX_CHARS),
            text=truncate(page.text, MAX_PAGE_CHARS),
            used_raw=True,
        ),
        links=page.links,
    )


def _must_stop(exc: UpstreamError) -> bool:
    return exc.error_type in ACCOUNT_ERRORS


async def map_pages(
    client: SearchClient,
    domain: NormalizedDomain,
    cfg: ResearchConfig,
    trace: ResearchTrace,
) -> list[Link]:
    """The site's URLs as Tavily Map finds them. Only a help: it may fail."""
    trace.map_ran = True
    try:
        urls = await client.map(
            f"https://{domain}/",
            max_depth=cfg.map_depth,
            limit=cfg.map_limit,
            select_domains=(rf"^(.+\.)?{re.escape(domain)}$",),
            exclude_paths=MAP_EXCLUDE_PATHS,
            timeout_s=cfg.map_timeout_s,
            allow_external=False,
        )
    except UpstreamError as exc:
        trace.map_error = exc.error_type
        if _must_stop(exc):
            raise
        _logger.warning("research map failed error_type=%s", exc.error_type)
        return []
    trace.credits += map_credits(len(urls))
    return [Link(url, "") for url in urls]


async def extract_pages(
    client: SearchClient,
    picked: Sequence[PickedPage],
    cfg: ResearchConfig,
    trace: ResearchTrace,
) -> list[SourceDocument]:
    """The picked pages in their order, titled with the links that led there."""
    try:
        result = await client.extract(
            [page.url for page in picked],
            timeout_s=cfg.extract_timeout_s,
            depth=EXTRACT_DEPTH,
        )
    except UpstreamError as exc:
        trace.extract_error = exc.error_type
        if exc.retryable or _must_stop(exc):
            raise
        _logger.warning("research extract failed error_type=%s", exc.error_type)
        return []
    trace.credits += extract_credits(result.succeeded)
    trace.extract_failed = result.failed
    labels = {url_key(page.url): page.label for page in picked}
    return [
        doc.revised(
            title=truncate(labels.get(url_key(str(doc.url)), ""), TITLE_MAX_CHARS)
        )
        for doc in result.documents
    ]


async def _fallback_search(
    client: SearchClient,
    domain: NormalizedDomain,
    trace: ResearchTrace,
    *,
    have_documents: bool,
) -> list[SourceDocument]:
    trace.fallback_ran = True
    trace.credits += search_credits(FALLBACK_SEARCH_DEPTH)
    try:
        result = await client.search(domain, depth=FALLBACK_SEARCH_DEPTH, raw=True)
    except UpstreamError as exc:
        trace.fallback_error = exc.error_type
        # With nothing in hand the lead fails with this error, which is the
        # reason, not with "no usable documents".
        if exc.retryable or _must_stop(exc) or not have_documents:
            raise
        _logger.warning("research search failed error_type=%s", exc.error_type)
        return []
    return result.documents


def distinct(documents: Iterable[SourceDocument]) -> list[SourceDocument]:
    """The documents in order, without a second copy of a page."""
    found: dict[str, SourceDocument] = {}
    for document in documents:
        found.setdefault(url_key(str(document.url)), document)
    return list(found.values())


def max_credits_per_company(cfg: ResearchConfig) -> int:
    """The most Tavily credits ``research_company`` can cost."""
    return (
        map_credits(cfg.map_limit)
        + extract_credits(cfg.max_pages)
        + search_credits(FALLBACK_SEARCH_DEPTH)
    )


async def research_company(
    client: SearchClient,
    domain: NormalizedDomain,
    probe: ProbeResult | None,
    cfg: ResearchConfig,
    trace: ResearchTrace,
) -> list[SourceDocument]:
    """
    Whole pages about one company: the homepage, the picked pages in order of
    priority, then the results of the fallback search.

    Raises the UpstreamError when the Tavily account is refused, or when Extract
    or the fallback search should be retried.
    """
    homepage = await read_homepage(probe)
    picked: tuple[PickedPage, ...] = ()
    homepage_url: str | None = None
    if homepage is not None:
        homepage_url = str(homepage.document.url)
        picked = pick_pages(
            homepage.links,
            domain=domain,
            max_pages=cfg.max_pages,
            homepage_url=homepage_url,
        )
    if homepage is None or len(picked) < cfg.map_threshold:
        picked = pick_pages(
            await map_pages(client, domain, cfg, trace),
            domain=domain,
            max_pages=cfg.max_pages,
            homepage_url=homepage_url,
            already=picked,
        )
    trace.found(homepage, picked)

    documents = [] if homepage is None else [homepage.document]
    if picked:
        documents += await extract_pages(client, picked, cfg, trace)
        documents = distinct(documents)
    if len(documents) < cfg.fallback_min_documents:
        found = await _fallback_search(
            client, domain, trace, have_documents=bool(documents)
        )
        documents = distinct([*documents, *found])

    _logger.info(
        "company research homepage=%s picked=%s documents=%d map=%s "
        "extract_failed=%d fallback=%s credits=%d",
        homepage is not None,
        ",".join(page.type for page in picked) or "none",
        len(documents),
        trace.map_ran,
        trace.extract_failed,
        trace.fallback_ran,
        trace.credits,
    )
    return documents


__all__ = [
    "ACCOUNT_ERRORS",
    "EXTRACT_DEPTH",
    "FALLBACK_SEARCH_DEPTH",
    "Homepage",
    "ResearchTrace",
    "distinct",
    "extract_pages",
    "map_pages",
    "max_credits_per_company",
    "read_homepage",
    "research_company",
]
