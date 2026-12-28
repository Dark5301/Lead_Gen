"""
The research agent (LG-020): reads what is new about one company and says what it
found and what to do next.

Tool-less. It only names facts and one move; ``services.research_loop`` decides in
Python which of them count. Every turn is a fresh request with the whole state in it.
"""

import html
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic_ai import Agent, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import AgentRun, model_settings, usage_limits
from leadgen.config.settings import LLMConfig
from leadgen.domain.company_research import PieceState, ResearchPiece
from leadgen.domain.research import SearchDepth
from leadgen.domain.research_schemas import CompanyCard, ResearchTurn
from leadgen.domain.schemas import NormalizedDomain, PromptVersion

RESEARCH_PROMPT_VERSION: Final[PromptVersion] = "v1"
RESEARCH_OUTPUT_TOOL: Final = "submit_turn"
# One retry, whatever llm.agent_retries says: the loop's time and request limits
# are built on it.
RESEARCH_AGENT_RETRIES: Final[int] = 1

# A turn shows at most six pages of trim_max_chars_per_page (8,000), the links and
# the state: about 25,000 input tokens. The answer is at most 12 facts, 10 notes and
# a card. Two requests, the second with the first answer in it, fit easily.
RESEARCH_MAX_OUTPUT_TOKENS: Final[int] = 6_000
RESEARCH_TOTAL_TOKENS: Final[int] = 100_000

LINK_TITLE_MAX_CHARS: Final[int] = 150
LINK_SNIPPET_MAX_CHARS: Final[int] = 300
LINK_URL_MAX_CHARS: Final[int] = 300

# Every tag the renderers of both research agents write.
_TAG_RE: Final = re.compile(
    r"(?i)<\s*(/?\s*(?:untrusted_web_content|research_state|company_card|company|"
    r"accepted_facts|dropped_facts|earlier_searches|links?|fact|search|document|"
    r"title|snippet|claim|quote|item|passage)\b)"
)


def defang(text: str) -> str:
    """Text that can no longer open or close one of our tags."""
    return _TAG_RE.sub(r"< \1", text)


def one_line(text: str, max_chars: int | None = None) -> str:
    """Untrusted text on one line. Cut after its tags are neutralised."""
    return defang(" ".join(text.split()))[:max_chars]


def _attribute(text: str, max_chars: int = LINK_URL_MAX_CHARS) -> str:
    """Cut before it is escaped, so no entity is split."""
    return html.escape(" ".join(text.split())[:max_chars], quote=True)


@dataclass(frozen=True, slots=True)
class ShownLink:
    """A page the agent may open."""

    number: int
    url: str = field(repr=False)
    domain: str
    own_site: bool
    # Its text came with the search, so opening it costs nothing.
    ready: bool
    title: str = field(default="", repr=False)
    snippet: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class ShownDocument:
    index: int
    url: str = field(repr=False)
    title: str = field(repr=False)
    text: str = field(repr=False)
    own_site: bool


@dataclass(frozen=True, slots=True)
class ShownFact:
    number: int
    piece: ResearchPiece
    claim: str = field(repr=False)
    quote: str = field(repr=False)
    domain: str
    own_site: bool
    date: str | None


@dataclass(frozen=True, slots=True)
class ShownSearch:
    piece: ResearchPiece
    words: str = field(repr=False)
    depth: SearchDepth
    new_pages: int


@dataclass(frozen=True, slots=True)
class DroppedFact:
    piece: ResearchPiece
    claim: str = field(repr=False)
    reason: str


@dataclass(frozen=True, slots=True)
class ResearchView:
    """Everything one turn shows the agent."""

    domain: NormalizedDomain
    turn: int
    max_turns: int
    credits_left: int
    # None while a piece is open. In the order of the checklist.
    pieces: Sequence[tuple[ResearchPiece, PieceState | None]]
    # Our own words about the last move. Never page text.
    notices: Sequence[str] = ()
    card: CompanyCard | None = field(default=None, repr=False)
    facts: Sequence[ShownFact] = ()
    dropped: Sequence[DroppedFact] = ()
    searches: Sequence[ShownSearch] = ()
    links: Sequence[ShownLink] = ()
    documents: Sequence[ShownDocument] = ()


_STATE_WORDS: Final[dict[PieceState | None, str]] = {
    None: "open",
    "found_own_site": "settled from the company's own site",
    "found_outside": "settled from outside",
    "conflicting": "settled, sources disagree",
    "not_found": "closed, not found",
}


def _site(own_site: bool) -> str:
    return "own" if own_site else "outside"


def _card_lines(card: CompanyCard | None) -> Iterable[str]:
    if card is None:
        return
    for name, values in (
        ("names", card.names),
        ("towns", card.towns),
        ("phones", card.phones),
        ("streets", card.streets),
        ("line_of_business", [card.line_of_business or ""]),
        ("people", card.people),
    ):
        shown = "; ".join(one_line(value) for value in values if value)
        if shown:
            yield f"{name}: {shown}"


def _section(tag: str, lines: Iterable[str]) -> list[str]:
    body = list(lines)
    return [f"<{tag}>", *body, f"</{tag}>"] if body else []


def _fact_line(fact: ShownFact) -> str:
    return (
        f'<fact number="{fact.number}" piece="{fact.piece}" '
        f'site="{_site(fact.own_site)}" domain="{_attribute(fact.domain)}" '
        f'date="{_attribute(fact.date or "none")}">{one_line(fact.claim)} '
        f"| quote: {one_line(fact.quote)}</fact>"
    )


def _link_line(link: ShownLink) -> str:
    return (
        f'<link number="{link.number}" site="{_site(link.own_site)}" '
        f'domain="{_attribute(link.domain)}" text="{"ready" if link.ready else "no"}" '
        f'url="{_attribute(link.url)}">'
        f"{one_line(link.title, LINK_TITLE_MAX_CHARS)} | "
        f"{one_line(link.snippet, LINK_SNIPPET_MAX_CHARS)}</link>"
    )


def _document(document: ShownDocument) -> str:
    return (
        f'<document index="{document.index}" site="{_site(document.own_site)}" '
        f'url="{_attribute(document.url)}">\n'
        f"<title>{one_line(document.title, LINK_TITLE_MAX_CHARS)}</title>\n"
        f"{defang(document.text)}\n"
        "</document>"
    )


def render_turn(view: ResearchView) -> str:
    """The prompt of one turn. What pages say stands inside the untrusted tags."""
    untrusted = [
        *_section("company_card", _card_lines(view.card)),
        *_section("accepted_facts", map(_fact_line, view.facts)),
        *_section(
            "dropped_facts",
            (
                f'<fact piece="{d.piece}" reason="{_attribute(d.reason)}">'
                f"{one_line(d.claim)}</fact>"
                for d in view.dropped
            ),
        ),
        *_section(
            "earlier_searches",
            (
                f'<search piece="{s.piece}" depth="{s.depth}" '
                f'new_pages="{s.new_pages}">{one_line(s.words)}</search>'
                for s in view.searches
            ),
        ),
        *_section("links", map(_link_line, view.links)),
        *map(_document, view.documents),
    ]
    return "\n".join(
        [
            "<research_state>",
            f"company_domain: {view.domain}",
            f"turn: {view.turn} of {view.max_turns}",
            f"credits_left: {view.credits_left}",
            "credits: basic search 1, advanced search 2, list_site up to 3, "
            "opening pages that are not ready 1 for up to 5",
            *(f"last_move: {one_line(notice)}" for notice in view.notices),
            "checklist:",
            *(f"- {piece}: {_STATE_WORDS[state]}" for piece, state in view.pieces),
            "</research_state>",
            "",
            "<untrusted_web_content>",
            *untrusted,
            "</untrusted_web_content>",
        ]
    )


def build_research_agent(cfg: LLMConfig, prompt: str) -> Agent[None, ResearchTurn]:
    """No output validator: the loop drops a bad fact and says why next turn."""
    return Agent(
        output_type=ToolOutput(ResearchTurn, name=RESEARCH_OUTPUT_TOOL),
        instructions=prompt,
        retries=RESEARCH_AGENT_RETRIES,
    )


async def run_research_turn(
    agent: Agent[None, ResearchTurn],
    *,
    model: Model,
    cfg: LLMConfig,
    prompt: str,
    usage: RunUsage,
) -> AgentRun[ResearchTurn]:
    """``usage`` is updated in place, so a failed turn is counted too."""
    async with translate_agent_errors():
        result = await agent.run(
            prompt,
            model=model,
            model_settings=model_settings(
                cfg, max_output_tokens=RESEARCH_MAX_OUTPUT_TOKENS
            ),
            usage_limits=usage_limits(
                cfg, total_tokens=RESEARCH_TOTAL_TOKENS, retries=RESEARCH_AGENT_RETRIES
            ),
            usage=usage,
        )
    return AgentRun(
        output=result.output,
        model_name=cfg.model,
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )


__all__ = [
    "RESEARCH_AGENT_RETRIES",
    "RESEARCH_OUTPUT_TOOL",
    "RESEARCH_PROMPT_VERSION",
    "DroppedFact",
    "ResearchView",
    "ShownDocument",
    "ShownFact",
    "ShownLink",
    "ShownSearch",
    "build_research_agent",
    "defang",
    "one_line",
    "render_turn",
    "run_research_turn",
]
