"""
The loop of the research agent (LG-020).

The agent says what it found and what to do next; everything that counts is decided
here: which facts are accepted, when a piece is settled, which moves are carried out,
what they may cost and when to stop. Page text, quotes, queries and names never reach
a log line, a span or an exception.
"""

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Final

from pydantic_ai.usage import RunUsage

from leadgen.agents.fact_check import MAX_CHECK_ITEMS, run_fact_check, supported_items
from leadgen.agents.research import (
    RESEARCH_PROMPT_VERSION,
    DroppedFact,
    ResearchView,
    ShownDocument,
    ShownFact,
    ShownLink,
    ShownSearch,
    defang,
    render_turn,
    run_research_turn,
)
from leadgen.clients.probe import ProbeResult
from leadgen.clients.tavily import TITLE_MAX_CHARS, SourceDocument
from leadgen.config.settings import research_llm
from leadgen.domain.company_research import (
    RESEARCH_PIECES,
    DomainResult,
    PieceVerdict,
    ResearchPiece,
    StopReason,
    TrustFact,
    is_estimate,
    is_old,
    settle_piece,
)
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research import extract_credits, map_credits, search_credits
from leadgen.domain.research_schemas import (
    MAX_QUERY_CHARS,
    CompanyCard,
    Move,
    OpenedDomain,
    ResearchedPiece,
    ResearchFact,
    ResearchRecord,
    ResearchSearch,
    ResearchTokens,
    ResearchTurn,
    TokenCount,
)
from leadgen.domain.schemas import MAX_SOURCE_URL_CHARS, NormalizedDomain
from leadgen.services.company_match import words_of
from leadgen.services.credits import ChargedTavily, Credits
from leadgen.services.deps import PipelineDeps, Researcher
from leadgen.services.fact_checks import (
    NOT_ON_PAGE,
    NOT_SUPPORTED,
    CheckedFact,
    ReadPage,
    grow_card,
    is_other_company,
    screen_fact,
)
from leadgen.services.research import ACCOUNT_ERRORS
from leadgen.utils.domains import (
    has_known_suffix,
    hosts_in_text,
    is_platform_domain,
    normalize_domain,
)
from leadgen.utils.html_text import Link
from leadgen.utils.page_picker import MAP_EXCLUDE_PATHS, own_site_links
from leadgen.utils.passages import find_passage
from leadgen.utils.person_names import KnownNames
from leadgen.utils.source_list import SourceRank, source_rank
from leadgen.utils.text import GAP_MARKER, truncate
from leadgen.utils.trim import trim_pages
from leadgen.utils.urls import url_key

MAX_TURNS: Final[int] = 10
# Every request of the loop counts, failed ones and the last fact check included.
MAX_LOOP_REQUESTS: Final[int] = 40
# A turn or a check makes at most two: one answer and one retry.
REQUESTS_PER_RUN: Final[int] = 2

LOOP_TIMEOUT_S: Final[float] = 1_200.0
TURN_TIMEOUT_S: Final[float] = 300.0
CHECK_TIMEOUT_S: Final[float] = 150.0
MOVE_TIMEOUT_S: Final[float] = 70.0

# The next turn after a busy moment at the model waits this long, by failures in a row.
RETRY_PAUSES_S: Final[tuple[float, ...]] = (20.0, 60.0)
MAX_FAILED_TURNS: Final[int] = 3
MAX_REFUSED_MOVES: Final[int] = 2
MAX_TAVILY_ERRORS: Final[int] = 2
MAX_EMPTY_SEARCHES: Final[int] = 2

MAX_SHOWN_LINKS: Final[int] = 40
MAX_LINKS: Final[int] = 999
# Text kept on each side of a quote in what the scoring model reads.
EXCERPT_SIDE_CHARS: Final[int] = 400

UNUSABLE_ANSWER: Final = "UnexpectedModelBehavior"
SITE_NOT_LISTED: Final = (
    "failed: this site cannot be listed; search or open links instead"
)

_ADDRESS_RE: Final = re.compile(r"://|\bwww\.", re.IGNORECASE)
_OPERATOR_RE: Final = re.compile(r"(?<!\w)[a-z]+:\S|(?:^|\s)-\w", re.IGNORECASE)
_RANK_ORDER: Final[dict[SourceRank, int]] = {"good": 0, "neutral": 1, "weak": 2}

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LoopStart:
    """What the first pass found."""

    documents: Sequence[SourceDocument] = field(repr=False)
    links: Sequence[Link] = field(repr=False)
    # Tavily Map already listed the site.
    site_listed: bool


@dataclass(frozen=True, slots=True)
class LoopResult:
    record: ResearchRecord = field(repr=False)
    # Every page of the company's own site that was read, whole.
    own_documents: tuple[SourceDocument, ...] = field(repr=False)
    # One per outside page behind an accepted fact: the quotes and their surroundings.
    excerpts: tuple[SourceDocument, ...] = field(repr=False)
    # Model requests of both agents so far.
    requests: int = 0


type SaveProgress = Callable[[LoopResult], Awaitable[None]]


@dataclass(slots=True)
class _Link:
    number: int
    url: str = field(repr=False)
    domain: NormalizedDomain
    own_site: bool
    rank: SourceRank
    title: str = field(default="", repr=False)
    snippet: str = field(default="", repr=False)
    # The page, when the search already brought its text.
    document: SourceDocument | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Accepted:
    number: int
    fact: CheckedFact = field(repr=False)


class _RefusedError(Exception):
    """A move our rules do not allow. The text is ours and shown to the agent."""


def _titled(link: _Link, document: SourceDocument | None) -> SourceDocument | None:
    """The page, named by the link that led there when it has no title itself."""
    if document is None or document.title:
        return document
    return document.revised(title=truncate(link.title, TITLE_MAX_CHARS))


def _not_served(url: str, answer: ProbeResult) -> str | None:
    """Why a page of the company's own site may be an old copy, or None."""
    if answer.kind == "redirected":
        return "its site sends visitors to another page"
    if answer.kind != "ok" or answer.final_url is None or answer.status_code is None:
        return "its site did not answer"
    if url_key(answer.final_url) != url_key(url):
        return "its site sends visitors to another page"
    if not 200 <= answer.status_code < 300:
        return f"its site answered {answer.status_code}"
    return None


def refused_words(words: str) -> str | None:
    """Why a query may not go out, or None. The words themselves never change."""
    if len(words) > MAX_QUERY_CHARS:
        return f"the search is longer than {MAX_QUERY_CHARS} characters"
    if _ADDRESS_RE.search(words) or any(
        has_known_suffix(host) for host in hosts_in_text(words)
    ):
        return "the search holds a web address"
    if _OPERATOR_RE.search(words):
        return "the search holds a search operator"
    return None


def _query_key(words: str) -> str:
    return " ".join(words.casefold().split())


class _Loop:
    def __init__(
        self,
        deps: PipelineDeps,
        researcher: Researcher,
        domain: NormalizedDomain,
        start: LoopStart,
        credits: Credits,
        *,
        today: date,
        save: SaveProgress | None,
    ) -> None:
        self._deps = deps
        self._researcher = researcher
        self._llm = deps.settings.llm
        self._research_llm = research_llm(deps.settings)
        self._cfg = deps.settings.research
        self._domain = domain
        self._credits = credits
        self._tavily = ChargedTavily(deps.search_client, credits)
        self._today = today
        self._save = save

        self._card = CompanyCard()
        self._names = KnownNames()
        self._own_words: list[str] = []
        self._pages: dict[int, ReadPage] = {}
        self._unread: list[ReadPage] = []
        self._links: dict[int, _Link] = {}
        self._seen: set[str] = set()
        self._next_link = 1
        self._site_listed = start.site_listed

        self._accepted: list[_Accepted] = []
        self._waiting: list[CheckedFact] = []
        self._dropped: list[DroppedFact] = []
        self._notices: list[str] = []
        self._closed: set[ResearchPiece] = set()

        self._queries: set[str] = set()
        self._searches: list[tuple[Move, int]] = []
        self._empty: Counter[ResearchPiece] = Counter()
        self._unreadable: set[NormalizedDomain] = set()

        self._requests = 0
        self._finished_turns = 0
        self._refused_in_a_row = 0
        self._tavily_errors_in_a_row = 0
        self._credits_at_last_fact: int | None = None
        self._tokens = {"research": [0, 0], "checks": [0, 0]}

        self._read(start.documents)
        self._list_own(start.links)

    # --- pages and links ---------------------------------------------------------

    def _read(self, documents: Sequence[SourceDocument]) -> None:
        """Take in pages that the next turn shows for the first time."""
        cfg = self._cfg
        own = [normalize_domain(str(d.url)) == self._domain for d in documents]
        texts = trim_pages(
            [d.text for d in documents],
            own,
            head_chars=cfg.trim_head_chars,
            window_chars=cfg.trim_window_chars,
            max_chars=cfg.trim_max_chars_per_page,
        )
        for document, own_site, text in zip(documents, own, texts, strict=True):
            url = str(document.url)
            self._seen.add(url_key(url))
            domain = normalize_domain(url)
            if domain is None:
                continue
            if own_site:
                self._own_words.append(words_of(document.text))
            page = ReadPage(
                index=len(self._pages),
                document=document,
                shown=defang(text),
                own_site=own_site,
                domain=domain,
                weak_source=not own_site and source_rank(url) == "weak",
            )
            self._pages[page.index] = page
            if text:
                self._unread.append(page)

    def _add_link(
        self,
        url: str,
        *,
        title: str = "",
        snippet: str = "",
        document: SourceDocument | None = None,
    ) -> bool:
        """List a page we have not seen. False when there is nothing new in it."""
        key = url_key(url)
        domain = normalize_domain(url)
        if (
            key in self._seen
            or domain is None
            or len(url) > MAX_SOURCE_URL_CHARS
            or self._next_link > MAX_LINKS
            or (domain != self._domain and is_platform_domain(domain))
        ):
            return False
        self._seen.add(key)
        self._links[self._next_link] = _Link(
            number=self._next_link,
            url=url,
            domain=domain,
            own_site=domain == self._domain,
            rank=source_rank(url),
            title=title,
            snippet=snippet,
            document=document,
        )
        self._next_link += 1
        return True

    def _list_own(self, links: Sequence[Link]) -> int:
        chosen = own_site_links(links, domain=self._domain, max_links=MAX_SHOWN_LINKS)
        return sum(self._add_link(link.url, title=link.label) for link in chosen)

    def _shown_links(self) -> list[_Link]:
        """The unread pages: the company's own first, then the better sources."""
        own = [link for link in self._links.values() if link.own_site]
        others = [link for link in self._links.values() if not link.own_site]
        # The newest search last would hide what was just found below the limit.
        others.sort(key=lambda link: (_RANK_ORDER[link.rank], -link.number))
        kept = sorted(
            others[:MAX_SHOWN_LINKS],
            key=lambda link: (_RANK_ORDER[link.rank], link.number),
        )
        return [*own[:MAX_SHOWN_LINKS], *kept]

    # --- facts ---------------------------------------------------------------------

    def _verdict(self, piece: ResearchPiece, *, ended: bool = False) -> PieceVerdict:
        facts = [
            TrustFact(
                number=a.number,
                own_site=a.fact.page.own_site,
                date=a.fact.date,
                weak=a.fact.page.weak_source,
                contradicts=a.fact.contradicts,
            )
            for a in self._accepted
            if a.fact.piece == piece and not a.fact.names_a_person(self._names)
        ]
        return settle_piece(
            piece, facts, today=self._today, closed=ended or piece in self._closed
        )

    def _settled(self) -> bool:
        return all(self._verdict(p).state is not None for p in RESEARCH_PIECES)

    def _drop(self, piece: ResearchPiece, claim: str, reason: str) -> None:
        self._dropped.append(DroppedFact(piece, claim, reason))

    def _take_in(self, turn: ResearchTurn, shown: Sequence[ReadPage]) -> None:
        """What one turn says about the pages, checked as far as code can."""
        self._names.add_people(turn.card.people)
        for note in turn.page_notes:
            self._names.add_people(note.people)
            page = self._pages.get(note.document_index)
            if page is not None and not page.own_site:
                page.add_note(note)
        self._card = grow_card(self._card, turn.card, self._own_words)
        self._names.add_companies(self._card.names)

        known = {(a.fact.piece, a.fact.quote.casefold()) for a in self._accepted}
        known |= {(f.piece, f.quote.casefold()) for f in self._waiting}
        for fact in turn.facts:
            key = (fact.piece, fact.quote.casefold())
            if key in known:
                continue
            checked = screen_fact(
                fact,
                self._pages,
                self._card,
                self._names,
                domain=self._domain,
                today=self._today,
            )
            if isinstance(checked, str):
                self._drop(fact.piece, fact.claim, checked)
                continue
            known.add(key)
            self._waiting.append(checked)
        self._closed.update(turn.not_found)

    async def _check_waiting(self) -> StopReason | None:
        """
        Ask the second agent about every fact that waits.

        When it cannot answer now, they wait for the next check. Any other error
        ends the research with what was accepted so far.
        """
        # A name may have become known after its fact was screened.
        for fact in [f for f in self._waiting if f.names_a_person(self._names)]:
            self._waiting.remove(fact)
        batch = self._waiting[:MAX_CHECK_ITEMS]
        items = [(fact, item) for fact in batch if (item := fact.item()) is not None]
        for fact in batch:
            if all(fact is not found for found, _ in items):
                self._waiting.remove(fact)
                self._drop(fact.piece, fact.claim, NOT_ON_PAGE)
        if not items or self._requests + REQUESTS_PER_RUN > MAX_LOOP_REQUESTS:
            return None

        usage = RunUsage()
        try:
            async with self._deps.llm_semaphore, asyncio.timeout(CHECK_TIMEOUT_S):
                run = await run_fact_check(
                    self._researcher.checker,
                    model=self._deps.model,
                    cfg=self._llm,
                    domain=self._domain,
                    names=self._card.names,
                    items=[item for _, item in items],
                    usage=usage,
                )
        except (UpstreamError, TimeoutError) as exc:
            error_type = await self._failed_run("checks", usage, exc)
            _logger.warning(
                "research fact check failed error_type=%s status=%s",
                error_type,
                _status_of(exc),
            )
            if _may_pass(exc):
                return None
            return "model_error"
        await self._count("checks", usage)

        passed = supported_items(run.output, len(items))
        for number, (fact, _) in enumerate(items, start=1):
            self._waiting.remove(fact)
            if number not in passed:
                self._drop(fact.piece, fact.claim, NOT_SUPPORTED)
                continue
            self._accepted.append(_Accepted(len(self._accepted) + 1, fact))
            fact.page.useful = True
            self._credits_at_last_fact = self._credits.used
        return None

    # --- requests and tokens ---------------------------------------------------------

    async def _count(self, kind: str, usage: RunUsage) -> None:
        self._requests += usage.requests
        self._tokens[kind][0] += usage.input_tokens
        self._tokens[kind][1] += usage.output_tokens
        cfg = self._research_llm if kind == "research" else self._llm
        await self._deps.budget.record_llm(cfg.model, usage)

    async def _failed_run(
        self, kind: str, usage: RunUsage, exc: UpstreamError | TimeoutError
    ) -> str:
        await self._count(kind, usage)
        if isinstance(exc, TimeoutError):
            self._requests += 1
            return type(exc).__name__
        if exc.error_type != UNUSABLE_ANSWER:
            # The usage holds answered requests only; this one was made as well.
            self._requests += 1
        return exc.error_type

    # --- turns -----------------------------------------------------------------------

    def _view(self, turn: int, shown: Sequence[ReadPage]) -> ResearchView:
        facts = [a for a in self._accepted if not a.fact.names_a_person(self._names)]
        return ResearchView(
            domain=self._domain,
            turn=turn,
            max_turns=MAX_TURNS,
            credits_left=self._credits.left,
            pieces=[(p, self._verdict(p).state) for p in RESEARCH_PIECES],
            notices=tuple(self._notices),
            card=self._card,
            facts=[
                ShownFact(
                    number=a.number,
                    piece=a.fact.piece,
                    claim=a.fact.claim,
                    quote=a.fact.quote,
                    domain=a.fact.page.domain,
                    own_site=a.fact.page.own_site,
                    date=None if a.fact.date is None else a.fact.date.iso(),
                )
                for a in facts
            ],
            dropped=tuple(self._dropped),
            searches=[
                ShownSearch(m.piece, m.words, m.depth, new)
                for m, new in self._searches
                if m.piece is not None and m.words is not None and m.depth is not None
            ],
            links=[
                ShownLink(
                    number=link.number,
                    url=link.url,
                    domain=link.domain,
                    own_site=link.own_site,
                    ready=link.document is not None,
                    title=link.title,
                    snippet=link.snippet,
                )
                for link in self._shown_links()
            ],
            documents=[
                ShownDocument(
                    index=page.index,
                    url=str(page.document.url),
                    title=page.document.title,
                    text=page.shown,
                    own_site=page.own_site,
                )
                for page in shown
            ],
        )

    async def _ask(self, turn: int, shown: Sequence[ReadPage]) -> ResearchTurn:
        usage = RunUsage()
        prompt = render_turn(self._view(turn, shown))
        try:
            async with self._deps.llm_semaphore, asyncio.timeout(TURN_TIMEOUT_S):
                run = await run_research_turn(
                    self._researcher.agent,
                    model=self._researcher.model,
                    cfg=self._research_llm,
                    prompt=prompt,
                    usage=usage,
                )
        except (UpstreamError, TimeoutError) as exc:
            error_type = await self._failed_run("research", usage, exc)
            _logger.warning(
                "research turn failed domain=%s turn=%d error_type=%s status=%s",
                self._domain,
                turn,
                error_type,
                _status_of(exc),
            )
            raise
        await self._count("research", usage)
        return run.output

    def _nothing_left_to_do(self) -> bool:
        """No page to show and no credit to get one."""
        return (
            not self._unread
            and self._credits.left < 1
            and all(link.document is None for link in self._links.values())
        )

    async def _turns(self) -> StopReason:
        failed = 0
        for turn in range(1, MAX_TURNS + 1):
            if self._nothing_left_to_do():
                return "no_credits"
            if self._requests + REQUESTS_PER_RUN > MAX_LOOP_REQUESTS:
                return "turn_limit"
            shown = list(self._unread)
            try:
                answer = await self._ask(turn, shown)
            except (UpstreamError, TimeoutError) as exc:
                if not _may_pass(exc):
                    if self._finished_turns:
                        return "model_error"
                    raise
                failed += 1
                if failed >= MAX_FAILED_TURNS or turn == MAX_TURNS:
                    if self._finished_turns:
                        return "model_error"
                    raise _as_upstream(exc) from None
                # A busy model needs a moment; a bad answer does not.
                if not _is_unusable(exc):
                    await asyncio.sleep(RETRY_PAUSES_S[failed - 1])
                continue
            failed = 0
            self._unread = []
            self._dropped, self._notices = [], []

            self._take_in(answer, shown)
            stopped = await self._check_waiting()
            self._finished_turns += 1
            await self._save_progress()
            if stopped is not None:
                return stopped
            if self._settled():
                return "settled"
            if answer.move.kind == "finish":
                return "finished"
            if turn == MAX_TURNS:
                # Nobody would read what the move brings.
                return "turn_limit"
            stopped = await self._carry_out(answer.move)
            if stopped is not None:
                return stopped
        return "turn_limit"

    # --- moves -----------------------------------------------------------------------

    async def _carry_out(self, move: Move) -> StopReason | None:
        try:
            async with asyncio.timeout(MOVE_TIMEOUT_S):
                match move.kind:
                    case "open":
                        await self._open(move)
                    case "search":
                        await self._search(move)
                    case "list_site":
                        await self._list_site()
                    case "finish":
                        return "finished"
        except _RefusedError as refused:
            self._notices.append(f"refused: {refused}")
            self._refused_in_a_row += 1
            if self._refused_in_a_row >= MAX_REFUSED_MOVES:
                return "refused_moves"
            return None
        except (UpstreamError, TimeoutError) as exc:
            error_type = (
                exc.error_type if isinstance(exc, UpstreamError) else "TimeoutError"
            )
            # The account itself is refused: every later lead would fail as well.
            if error_type in ACCOUNT_ERRORS:
                raise
            _logger.warning(
                "research move failed domain=%s kind=%s error_type=%s status=%s",
                self._domain,
                move.kind,
                error_type,
                _status_of(exc),
            )
            self._refused_in_a_row = 0
            if move.kind == "list_site":
                # Says something about this site, not about Tavily.
                self._notices.append(SITE_NOT_LISTED)
                return None
            self._notices.append("failed: the search service had an error")
            self._tavily_errors_in_a_row += 1
            if self._tavily_errors_in_a_row >= MAX_TAVILY_ERRORS:
                return "tavily_errors"
            return None
        self._refused_in_a_row = 0
        return None

    def _must_afford(self, cost: int) -> None:
        if cost > self._credits.left:
            raise _RefusedError(
                f"it could cost {cost} credits and {self._credits.left} are left"
            )

    async def _open(self, move: Move) -> None:
        listed = {link.number for link in self._shown_links()}
        numbers = list(dict.fromkeys(move.links))
        unknown = [number for number in numbers if number not in listed]
        if unknown:
            raise _RefusedError(
                "these link numbers are not on the list: "
                + ", ".join(map(str, unknown))
            )
        chosen = [self._links[number] for number in numbers]
        self._must_afford(
            extract_credits(sum(link.document is None for link in chosen))
        )
        verdicts = await self._researcher.robots.check(link.url for link in chosen)
        allowed: list[_Link] = []
        for link in chosen:
            verdict = verdicts[link.url]
            del self._links[link.number]
            if verdict == "allowed":
                allowed.append(link)
                continue
            reason = (
                "its site does not want robots to read it"
                if verdict == "disallowed"
                else "its site did not say whether robots may read it"
            )
            self._notices.append(f"link {link.number} was not opened: {reason}")
        await self._fetch(await self._still_served(allowed))

    async def _still_served(self, links: Sequence[_Link]) -> list[_Link]:
        """
        Without the company's own pages that its site no longer serves.

        Tavily can hold an old copy of those. All are visited at the same time.
        """
        own = [link for link in links if link.own_site]
        answers = await asyncio.gather(
            *(self._researcher.pages.visit(link.url, self._domain) for link in own)
        )
        gone: set[int] = set()
        for link, answer in zip(own, answers, strict=True):
            reason = _not_served(link.url, answer)
            if reason is not None:
                gone.add(link.number)
                self._notices.append(f"link {link.number} was not opened: {reason}")
        return [link for link in links if link.number not in gone]

    async def _fetch(self, links: Sequence[_Link]) -> None:
        """Read the pages the search brought already, and extract the others."""
        self._read([d for link in links if (d := _titled(link, link.document))])
        missing = [link for link in links if link.document is None]
        if not missing:
            return
        result = await self._tavily.extract(
            [link.url for link in missing], timeout_s=self._cfg.extract_timeout_s
        )
        self._tavily_errors_in_a_row = 0
        by_key = {url_key(str(d.url)): d for d in result.documents}
        found: list[SourceDocument] = []
        for link in missing:
            document = _titled(link, by_key.get(url_key(link.url)))
            if document is None:
                self._unreadable.add(link.domain)
                self._notices.append(f"link {link.number} could not be read")
            else:
                found.append(document)
        self._read(found)

    async def _search(self, move: Move) -> None:
        if move.piece is None or move.words is None or move.depth is None:
            raise _RefusedError("a search needs a piece, words and a depth")
        reason = refused_words(move.words)
        if reason is not None:
            raise _RefusedError(reason)
        key = _query_key(move.words)
        if key in self._queries:
            raise _RefusedError("this search was already made")
        self._must_afford(search_credits(move.depth))
        result = await self._tavily.search(move.words, depth=move.depth, raw=True)
        self._tavily_errors_in_a_row = 0
        self._queries.add(key)
        new = sum(
            self._add_link(
                str(document.url),
                title=document.title,
                snippet=document.snippet or document.text,
                document=document if document.used_raw else None,
            )
            for document in result.documents
        )
        self._searches.append((move, new))
        if new:
            return
        self._empty[move.piece] += 1
        if self._empty[move.piece] >= MAX_EMPTY_SEARCHES:
            self._closed.add(move.piece)
            self._notices.append(
                f"{move.piece} is closed after {MAX_EMPTY_SEARCHES} searches "
                "without a new page"
            )

    async def _list_site(self) -> None:
        if self._site_listed:
            raise _RefusedError("this site was already listed, or cannot be listed")
        self._must_afford(map_credits(self._cfg.map_limit))
        # Tried once, whatever comes of it.
        self._site_listed = True
        urls = await self._tavily.map(
            f"https://{self._domain}/",
            max_depth=self._cfg.map_depth,
            limit=self._cfg.map_limit,
            select_domains=(rf"^(.+\.)?{re.escape(self._domain)}$",),
            exclude_paths=MAP_EXCLUDE_PATHS,
            timeout_s=self._cfg.map_timeout_s,
        )
        if not urls:
            self._notices.append(SITE_NOT_LISTED)
            return
        verdicts = await self._researcher.robots.check(urls)
        self._tavily_errors_in_a_row = 0
        new = self._list_own(
            [Link(url, "") for url in urls if verdicts[url] == "allowed"]
        )
        self._notices.append(f"list_site brought {new} new pages")

    # --- the result ------------------------------------------------------------------

    def _domain_results(self) -> tuple[OpenedDomain, ...]:
        """What each opened site was good for. Code decides it, not the agent."""
        found: dict[NormalizedDomain, DomainResult] = {}
        by_domain: dict[NormalizedDomain, list[ReadPage]] = {}
        for page in self._pages.values():
            by_domain.setdefault(page.domain, []).append(page)
        for domain, pages in by_domain.items():
            if any(page.useful for page in pages):
                found[domain] = "useful"
            elif any(is_other_company(p, self._card, self._domain) for p in pages):
                found[domain] = "wrong_company"
            elif all(not page.shown for page in pages):
                found[domain] = "unreadable"
            else:
                found[domain] = "nothing_useful"
        for domain in sorted(self._unreadable):
            found.setdefault(domain, "unreadable")
        return tuple(OpenedDomain(domain=d, result=r) for d, r in found.items())

    def _stored_fact(self, fact: CheckedFact) -> ResearchFact:
        own = fact.page.own_site
        return ResearchFact(
            claim=fact.claim,
            quote=fact.quote,
            url=str(fact.page.document.url),
            own_site=own,
            date=None if fact.date is None else fact.date.iso(),
            estimate=is_estimate(fact.piece, own_site=own),
            old=is_old(fact.piece, fact.date, self._today),
        )

    def _excerpt(self, page: ReadPage, quotes: Iterable[str]) -> SourceDocument:
        passages: list[str] = []
        length = 0
        for quote in dict.fromkeys(quotes):
            passage = find_passage(page.shown, quote, side_chars=EXCERPT_SIDE_CHARS)
            if passage is None:
                continue
            text = passage.text()
            length += len(text)
            # No page may take more room than a page of the company's own.
            if passages and length > self._cfg.trim_max_chars_per_page:
                break
            passages.append(text)
        return page.document.revised(
            title=self._names.mask(page.document.title),
            text=self._names.mask(f"\n{GAP_MARKER}\n".join(passages)),
        )

    def result(self, stop_reason: StopReason) -> LoopResult:
        by_number = {a.number: a.fact for a in self._accepted}
        pieces: dict[ResearchPiece, ResearchedPiece] = {}
        quotes: dict[int, list[str]] = {}
        for piece in RESEARCH_PIECES:
            verdict = self._verdict(piece, ended=True)
            facts = [by_number[number] for number in verdict.kept]
            pieces[piece] = ResearchedPiece(
                state=verdict.state or "not_found",
                facts=tuple(self._stored_fact(fact) for fact in facts),
            )
            for fact in facts:
                if not fact.page.own_site:
                    quotes.setdefault(fact.page.index, []).append(fact.quote)
        record = ResearchRecord(
            pieces=pieces,
            searches=tuple(
                ResearchSearch(
                    piece=move.piece,
                    words=truncate(self._names.mask(move.words), MAX_QUERY_CHARS),
                    depth=move.depth,
                    new_pages=new,
                )
                for move, new in self._searches
                if move.piece and move.words and move.depth
            ),
            domains=self._domain_results(),
            credits_used=self._credits.used,
            credits_at_last_fact=self._credits_at_last_fact,
            stop_reason=stop_reason,
            model=self._research_llm.model,
            prompt_version=RESEARCH_PROMPT_VERSION,
            tokens=ResearchTokens(
                research=self._token_count("research", self._research_llm.model),
                checks=self._token_count("checks", self._llm.model),
            ),
        )
        return LoopResult(
            record=record,
            own_documents=tuple(p.document for p in self._pages.values() if p.own_site),
            excerpts=tuple(
                self._excerpt(self._pages[index], found)
                for index, found in sorted(quotes.items())
            ),
            requests=self._requests,
        )

    def _token_count(self, kind: str, model: str) -> TokenCount:
        spent = self._tokens[kind]
        return TokenCount(model=model, input=spent[0], output=spent[1])

    async def _save_progress(self) -> None:
        if self._save is not None:
            await self._save(self.result("interrupted"))

    async def run(self) -> LoopResult:
        try:
            async with asyncio.timeout(LOOP_TIMEOUT_S):
                stop_reason = await self._turns()
                if self._waiting:
                    # Facts whose check failed get one more try.
                    await self._check_waiting()
        except TimeoutError:
            if not self._finished_turns:
                raise _as_upstream(TimeoutError()) from None
            stop_reason = "time"
        result = self.result(stop_reason)
        _logger.info(
            "research agent domain=%s stop=%s turns=%d requests=%d credits=%d "
            "facts=%d settled=%d searches=%d pages=%d",
            self._domain,
            stop_reason,
            self._finished_turns,
            self._requests,
            self._credits.used,
            sum(len(piece.facts) for piece in result.record.pieces.values()),
            sum(p.state != "not_found" for p in result.record.pieces.values()),
            len(self._searches),
            len(self._pages),
        )
        return result


def _is_unusable(exc: UpstreamError | TimeoutError) -> bool:
    return isinstance(exc, UpstreamError) and exc.error_type == UNUSABLE_ANSWER


def _may_pass(exc: UpstreamError | TimeoutError) -> bool:
    """Whether a new request may work where this one failed."""
    return isinstance(exc, TimeoutError) or exc.retryable or _is_unusable(exc)


def _status_of(exc: UpstreamError | TimeoutError) -> int | None:
    """The HTTP status code of the answer, if there was one."""
    return exc.status_code if isinstance(exc, UpstreamError) else None


def _as_upstream(exc: UpstreamError | TimeoutError) -> UpstreamError:
    if isinstance(exc, UpstreamError):
        return exc
    return UpstreamError(
        service="llm", retryable=True, status_code=None, error_type="TimeoutError"
    )


def _utc_today() -> date:
    return datetime.now(UTC).date()


async def run_research_loop(
    deps: PipelineDeps,
    domain: NormalizedDomain,
    start: LoopStart,
    credits: Credits,
    *,
    today: date | None = None,
    save: SaveProgress | None = None,
) -> LoopResult:
    """
    Research one company until the checklist is settled or a limit is reached.

    ``save`` gets everything found so far after each finished turn. Raises
    UpstreamError when the Tavily account is refused, or when the model never
    answered: then there is nothing to keep and the task is retried.
    """
    if deps.researcher is None:
        raise RuntimeError("research.mode=agent needs the research agent")
    loop = _Loop(
        deps,
        deps.researcher,
        domain,
        start,
        credits,
        today=today or _utc_today(),
        save=save,
    )
    return await loop.run()


__all__ = [
    "LOOP_TIMEOUT_S",
    "MAX_LOOP_REQUESTS",
    "MAX_TURNS",
    "LoopResult",
    "LoopStart",
    "SaveProgress",
    "refused_words",
    "run_research_loop",
]
