"""
Gather what is known about one company, before anything judges it (LG-020).

``pages`` mode: the homepage, the picked pages and maybe one search (LG-016).
``agent`` mode: the same first pass, but only where the site lets us read, and then
the research agent. Either way the result is one ``Evidence``, which the evaluation
suite can record and judge again without any of this.
"""

from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Final

from leadgen.agents.deps import MAX_CONTEXT_CHARS, render_context
from leadgen.agents.research import defang
from leadgen.clients.probe import ProbeResult
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import ResearchConfig, Settings
from leadgen.domain.research import PageType, extract_credits, map_credits
from leadgen.domain.research_schemas import ResearchRecord
from leadgen.domain.schemas import (
    MAX_ERROR_MESSAGE_CHARS,
    MAX_EVIDENCE_DOCUMENTS,
    MAX_SOURCE_URL_CHARS,
    NormalizedDomain,
)
from leadgen.services.compliance import match_disqualifiers
from leadgen.services.credits import ChargedTavily, Credits
from leadgen.services.deps import PipelineDeps, Researcher
from leadgen.services.enrichment import select_documents
from leadgen.services.evidence_store import (
    ResearchMemory,
    StoredLink,
    StoredPage,
    StoredResearch,
)
from leadgen.services.identity import judge_identity
from leadgen.services.research import (
    Homepage,
    ResearchTrace,
    distinct,
    extract_pages,
    map_pages,
    read_homepage,
    research_company,
)
from leadgen.services.research_loop import (
    EXCERPT_SIDE_CHARS,
    LoopResult,
    LoopStart,
    run_research_loop,
)
from leadgen.utils.domains import domains_of_urls, normalize_domain
from leadgen.utils.html_text import Link
from leadgen.utils.page_picker import PickedPage, page_type, pick_pages
from leadgen.utils.passages import find_passage
from leadgen.utils.text import (
    GAP_MARKER,
    normalize_for_quote,
    quote_in_context,
    truncate,
)
from leadgen.utils.trim import strip_gap_markers, trim_pages
from leadgen.utils.urls import url_key

SITE_REFUSED: Final = "SiteRefused"
SITE_UNREACHABLE: Final = "SiteUnreachable"

# The site answers, and the answer is no. Then nothing else may read it for us.
REFUSAL_STATUS: Final[frozenset[int]] = frozenset({401, 403, 429, 451})
# These pages show how orders are handled. Excerpts of outside pages come after them,
# so they can never push them out of what the scoring model reads.
_CORE_PAGES: Final[frozenset[PageType]] = frozenset({"quote", "ordering", "credit"})


@dataclass(frozen=True, slots=True)
class AssessmentFailed:
    error_type: str
    message: str


@dataclass(frozen=True, slots=True)
class Evidence:
    """Everything the judgement of a company needs."""

    # What the scoring model reads, in this order.
    documents: tuple[SourceDocument, ...] = field(repr=False)
    # The fetched pages on the lead's own domain, for its website contacts
    # (LG-015 B4). Nothing in the qualification reads them.
    site_documents: tuple[SourceDocument, ...] = field(default=(), repr=False)
    # Domains the homepage links to, for the duplicate check only (LG-017).
    linked_domains: frozenset[NormalizedDomain] = field(
        default_factory=frozenset, repr=False
    )
    # What the research agent did; None in pages mode.
    record: ResearchRecord | None = field(default=None, repr=False)


type Gather = Callable[
    [NormalizedDomain, ResearchTrace], Awaitable[Evidence | AssessmentFailed]
]


def _trimmed(
    documents: Sequence[SourceDocument], domain: NormalizedDomain, cfg: ResearchConfig
) -> list[SourceDocument]:
    """The documents as the model reads them; a page with nothing left is gone."""
    texts = trim_pages(
        [d.text for d in documents],
        [normalize_domain(str(d.url)) == domain for d in documents],
        head_chars=cfg.trim_head_chars,
        window_chars=cfg.trim_window_chars,
        max_chars=cfg.trim_max_chars_per_page,
    )
    return [
        d.revised(title=strip_gap_markers(d.title), text=text)
        for d, text in zip(documents, texts, strict=True)
        if text
    ]


def _site_documents(
    documents: Sequence[SourceDocument], domain: NormalizedDomain, settings: Settings
) -> tuple[SourceDocument, ...]:
    # Website contacts read the pages themselves, not the trimmed evidence.
    return tuple(
        d.revised(text=truncate(d.text, settings.tavily.max_chars_per_source))
        for d in documents
        if normalize_domain(str(d.url)) == domain
    )


def _excluded(
    documents: Sequence[SourceDocument], domain: NormalizedDomain, settings: Settings
) -> AssessmentFailed | None:
    # Whole pages: a phrase that rules a company out must not be cut away first.
    matched = match_disqualifiers(
        documents,
        lead_domain=domain,
        tokens=settings.pipeline.disqualifier_tokens,
        min_matches=settings.pipeline.disqualifier_min_matches,
    )
    if not matched:
        return None
    message = "disqualifier tokens: " + ", ".join(matched)
    # Many long tokens could exceed what an error entry holds.
    return AssessmentFailed("ComplianceExcluded", message[:MAX_ERROR_MESSAGE_CHARS])


def _nothing_found(probe: ProbeResult | None) -> AssessmentFailed:
    if probe is not None and probe.kind == "unreachable":
        return AssessmentFailed(
            SITE_UNREACHABLE, "site could not be reached and no pages were found"
        )
    return AssessmentFailed("NoEvidence", "no usable documents")


# --- pages mode ----------------------------------------------------------------------


async def gather_pages(
    deps: PipelineDeps, domain: NormalizedDomain, trace: ResearchTrace
) -> Evidence | AssessmentFailed:
    """The same fixed pages for every company."""
    settings = deps.settings

    probe: ProbeResult | None = None
    if deps.host_probe is not None:
        probe = await deps.host_probe.probe(domain)
        failure = judge_identity(domain, probe)
        if failure is not None:
            return AssessmentFailed(failure.error_type, failure.message)

    documents = await research_company(
        deps.search_client, domain, probe, settings.research, trace
    )
    excluded = _excluded(documents, domain, settings)
    if excluded is not None:
        return excluded

    # A URL the stored form cannot hold would fail validation after the LLM call.
    documents = [d for d in documents if len(str(d.url)) <= MAX_SOURCE_URL_CHARS]
    selected = select_documents(
        _trimmed(documents, domain, settings.research),
        max_documents=settings.pipeline.enrichment_max_documents,
    )
    if not selected:
        return _nothing_found(probe)
    trace.used(str(d.url) for d in selected)
    return Evidence(
        documents=tuple(selected),
        site_documents=_site_documents(documents, domain, settings),
        linked_domains=trace.linked_domains,
    )


# --- agent mode ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _FirstPass:
    documents: tuple[SourceDocument, ...] = field(repr=False)
    links: tuple[Link, ...] = field(repr=False)
    site_listed: bool
    linked_domains: frozenset[NormalizedDomain] = field(repr=False)


async def _refusal(
    deps: PipelineDeps, researcher: Researcher, domain: NormalizedDomain
) -> ProbeResult | AssessmentFailed:
    """
    The homepage, or why nothing of this site may be read.

    ``robots.txt`` comes before everything else. A name that does not exist and a
    private address say who the site is not, so the probe still tells that; it asks
    such a host for nothing.
    """
    homepage = f"https://{domain}/"
    rules = await researcher.robots.host(domain)
    if rules.kind not in ("unresolvable", "unsafe"):
        verdict = rules.verdict(homepage)
        if verdict == "disallowed":
            return AssessmentFailed(
                SITE_REFUSED, "robots.txt does not allow the homepage"
            )
        if verdict == "no_answer":
            return AssessmentFailed(SITE_UNREACHABLE, "robots.txt did not answer")

    if deps.host_probe is None:
        raise RuntimeError("research.mode=agent needs pipeline.host_probe")
    probe = await deps.host_probe.probe(domain)
    failure = judge_identity(domain, probe)
    if failure is not None:
        return AssessmentFailed(failure.error_type, failure.message)
    if probe.status_code in REFUSAL_STATUS:
        return AssessmentFailed(
            SITE_REFUSED, f"the homepage answered {probe.status_code}"
        )
    if probe.final_url is not None:
        # Another host, such as www, has rules of its own (R9).
        verdict = (await researcher.robots.check([probe.final_url]))[probe.final_url]
        if verdict == "disallowed":
            return AssessmentFailed(
                SITE_REFUSED, "robots.txt does not allow the homepage"
            )
        if verdict == "no_answer":
            return AssessmentFailed(SITE_UNREACHABLE, "robots.txt did not answer")
    return probe


async def _allowed_links(
    researcher: Researcher, links: Sequence[Link], hosts: Collection[str]
) -> list[Link]:
    """
    Without the pages the site does not want robots to read. Links to hosts we know
    no rules of stay: those are checked once one of them is picked.
    """
    known = [link for link in links if _host_of(link.url) in hosts]
    verdicts = await researcher.robots.check(link.url for link in known)
    return [link for link in links if verdicts.get(link.url, "allowed") == "allowed"]


def _host_of(url: str) -> str:
    return url.partition("://")[2].partition("/")[0].lower()


async def _allowed_pages(
    researcher: Researcher, picked: Sequence[PickedPage]
) -> tuple[PickedPage, ...]:
    verdicts = await researcher.robots.check(page.url for page in picked)
    return tuple(page for page in picked if verdicts[page.url] == "allowed")


async def _first_pass(
    researcher: Researcher,
    tavily: ChargedTavily,
    domain: NormalizedDomain,
    probe: ProbeResult,
    cfg: ResearchConfig,
    trace: ResearchTrace,
) -> _FirstPass:
    """
    Homepage, picked pages, Map when too few were picked and one basic Extract.

    As in pages mode, but every page needs the permission of its host, every call
    must fit the credits, and there is no fallback search: the agent does that.
    """
    homepage: Homepage | None = await read_homepage(probe)
    hosts = {domain, f"www.{domain}"}
    links: list[Link] = []
    homepage_url: str | None = None
    picked: tuple[PickedPage, ...] = ()
    if homepage is not None:
        homepage_url = str(homepage.document.url)
        links = await _allowed_links(researcher, homepage.links, hosts)
        picked = await _allowed_pages(
            researcher,
            pick_pages(
                links,
                domain=domain,
                max_pages=cfg.max_pages,
                homepage_url=homepage_url,
            ),
        )
    site_listed = False
    credits = tavily.credits
    if (
        homepage is None or len(picked) < cfg.map_threshold
    ) and credits.left >= map_credits(cfg.map_limit):
        site_listed = True
        mapped = await _allowed_links(
            researcher, await map_pages(tavily, domain, cfg, trace), hosts
        )
        links += mapped
        picked = await _allowed_pages(
            researcher,
            pick_pages(
                mapped,
                domain=domain,
                max_pages=cfg.max_pages,
                homepage_url=homepage_url,
                already=picked,
            ),
        )
    trace.found(homepage, picked)

    documents = [] if homepage is None else [homepage.document]
    if picked and credits.left >= extract_credits(len(picked)):
        documents += await extract_pages(tavily, picked, cfg, trace)
    return _FirstPass(
        documents=tuple(
            d for d in distinct(documents) if len(str(d.url)) <= MAX_SOURCE_URL_CHARS
        ),
        links=tuple(links),
        site_listed=site_listed,
        linked_domains=(
            frozenset()
            if homepage is None
            else domains_of_urls(link.url for link in homepage.links)
        ),
    )


def _stored_first_pass(found: _FirstPass, domain: NormalizedDomain) -> StoredResearch:
    return StoredResearch(
        pages=tuple(StoredPage.of(d) for d in found.documents),
        links=tuple(
            StoredLink(url=link.url, label=link.label)
            for link in found.links
            if normalize_domain(link.url) == domain
        ),
        site_listed=found.site_listed,
        linked_domains=tuple(sorted(found.linked_domains)),
    )


def _loaded_first_pass(stored: StoredResearch) -> _FirstPass:
    return _FirstPass(
        documents=tuple(page.document() for page in stored.pages),
        links=tuple(Link(link.url, link.label) for link in stored.links),
        site_listed=stored.site_listed,
        linked_domains=frozenset(stored.linked_domains),
    )


def _own_quotes(record: ResearchRecord | None) -> dict[str, list[str]]:
    """The quotes of the accepted facts on the company's own pages, by page."""
    quotes: dict[str, list[str]] = {}
    if record is not None:
        for piece in record.pieces.values():
            for fact in piece.facts:
                if fact.own_site:
                    quotes.setdefault(url_key(fact.url), []).append(fact.quote)
    return quotes


def _with_quotes(page: SourceDocument, text: str, quotes: Sequence[str]) -> str:
    """``text``, and each quote of the page it lacks with the words around it."""
    # The agent quoted from the page as it saw it.
    source = defang(strip_gap_markers(page.text))
    for quote in quotes:
        if quote_in_context(quote, normalize_for_quote(text)):
            continue
        passage = find_passage(source, quote, side_chars=EXCERPT_SIDE_CHARS)
        if passage is None:
            continue
        before = text.removesuffix(GAP_MARKER).rstrip()
        text = f"{before}\n{GAP_MARKER}\n{passage.text()}" if before else passage.text()
    return text


def _fits(documents: Sequence[SourceDocument]) -> bool:
    return (
        len(documents) <= MAX_EVIDENCE_DOCUMENTS
        and len(render_context(documents)) <= MAX_CONTEXT_CHARS
    )


def _for_scoring(
    own: Sequence[SourceDocument],
    excerpts: Sequence[SourceDocument],
    record: ResearchRecord | None,
    domain: NormalizedDomain,
    settings: Settings,
) -> list[SourceDocument]:
    """
    The company's homepage, quote, ordering and credit pages, then its pages that
    back a fact, then what outside pages say, as far as they fit. The rest of its own
    pages only fill up to ``enrichment_max_documents``.
    """
    quotes = _own_quotes(record)
    first = url_key(str(own[0].url)) if own else None
    core: list[SourceDocument] = []
    proven: list[SourceDocument] = []
    rest: list[SourceDocument] = []
    for page in own:
        key = url_key(str(page.url))
        if key == first or page_type(str(page.url), page.title, domain=domain) in (
            _CORE_PAGES
        ):
            core.append(page)
        elif key in quotes:
            proven.append(page)
        else:
            rest.append(page)

    # A line that several pages share stays on the first of them, so the pages that
    # matter most come first here too.
    trimmed = {
        url_key(str(page.url)): page
        for page in _trimmed([*core, *proven, *rest], domain, settings.research)
    }
    chosen: list[SourceDocument] = []
    for page in [*core, *proven]:
        key = url_key(str(page.url))
        text = trimmed[key].text if key in trimmed else ""
        # A page too long for the room that is left still gives its quotes.
        for start in (text, ""):
            read = page.revised(
                title=strip_gap_markers(page.title),
                text=_with_quotes(page, start, quotes.get(key, ())),
            )
            if read.text and _fits([*chosen, read]):
                chosen.append(read)
                break
    chosen = select_documents(
        [*chosen, *excerpts], max_documents=MAX_EVIDENCE_DOCUMENTS
    )
    fillers = [trimmed[key] for p in rest if (key := url_key(str(p.url))) in trimmed]
    return select_documents(
        [*chosen, *fillers],
        max_documents=max(len(chosen), settings.pipeline.enrichment_max_documents),
    )


def _finished(
    stored: StoredResearch,
    domain: NormalizedDomain,
    settings: Settings,
    trace: ResearchTrace,
) -> Evidence | AssessmentFailed:
    trace.record = stored.record
    own = [page.document() for page in stored.pages]
    # The agent may have opened a page the first pass did not.
    excluded = _excluded(own, domain, settings)
    if excluded is not None:
        return excluded
    documents = _for_scoring(
        own,
        [page.document() for page in stored.excerpts],
        stored.record,
        domain,
        settings,
    )
    if not documents:
        return AssessmentFailed("NoEvidence", "no usable documents")
    trace.used(str(d.url) for d in documents)
    return Evidence(
        documents=tuple(documents),
        site_documents=_site_documents(own, domain, settings),
        linked_domains=frozenset(stored.linked_domains),
        record=stored.record,
    )


async def gather_with_agent(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    trace: ResearchTrace,
    memory: ResearchMemory | None = None,
) -> Evidence | AssessmentFailed:
    """
    Research one company with the agent.

    With a ``memory`` that was loaded, an earlier attempt goes on where it stopped:
    finished evidence is not researched again, and the credits it used are gone.
    """
    researcher = deps.researcher
    if researcher is None:
        raise RuntimeError("research.mode=agent needs the research agent")
    settings = deps.settings
    stored = None if memory is None else memory.stored
    if stored is not None and stored.record is not None:
        trace.credits = stored.record.credits_used
        return _finished(stored, domain, settings, trace)

    credits = Credits(
        settings.research.max_credits,
        used=0 if memory is None else memory.credits_used,
        on_change=None if memory is None else memory.note_credits,
    )
    if stored is not None:
        found = _loaded_first_pass(stored)
    else:
        probe = await _refusal(deps, researcher, domain)
        if isinstance(probe, AssessmentFailed):
            return probe
        found = await _first_pass(
            researcher,
            ChargedTavily(deps.search_client, credits),
            domain,
            probe,
            settings.research,
            trace,
        )
        excluded = _excluded(found.documents, domain, settings)
        if excluded is not None:
            return excluded
        # Without one page of its own there is no card to compare anything with, and
        # nothing from outside could ever qualify the company.
        if all(normalize_domain(str(d.url)) != domain for d in found.documents):
            return _nothing_found(probe)
        if memory is not None:
            await memory.save(_stored_first_pass(found, domain))

    def to_store(result: LoopResult) -> StoredResearch:
        return StoredResearch(
            pages=tuple(StoredPage.of(d) for d in result.own_documents),
            linked_domains=tuple(sorted(found.linked_domains)),
            excerpts=tuple(StoredPage.of(d) for d in result.excerpts),
            record=result.record,
        )

    async def save(result: LoopResult) -> None:
        if memory is not None:
            await memory.save(to_store(result))

    result = await run_research_loop(
        deps,
        domain,
        LoopStart(
            documents=found.documents, links=found.links, site_listed=found.site_listed
        ),
        credits,
        save=save,
    )
    trace.credits = credits.used
    trace.agent_requests = result.requests
    await save(result)
    return _finished(to_store(result), domain, settings, trace)


async def gather_evidence(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    trace: ResearchTrace,
    memory: ResearchMemory | None = None,
) -> Evidence | AssessmentFailed:
    match deps.settings.research.mode:
        case "pages":
            return await gather_pages(deps, domain, trace)
        case "agent":
            return await gather_with_agent(deps, domain, trace, memory)


__all__ = [
    "REFUSAL_STATUS",
    "SITE_REFUSED",
    "SITE_UNREACHABLE",
    "AssessmentFailed",
    "Evidence",
    "Gather",
    "gather_evidence",
]
