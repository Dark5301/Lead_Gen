"""
The discovery filter agent (LG-017-F1): names search results not worth research.

Tool-less. It only names candidates to drop; ``accepted_drops`` decides in Python
which of those count, and everything else is kept. Built once per process.
"""

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Self

from pydantic_ai import Agent, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import AgentRun, model_settings, usage_limits
from leadgen.config.settings import LLMConfig
from leadgen.domain.schemas import (
    DiscoveryDrop,
    DiscoveryFilterOutput,
    NormalizedDomain,
)
from leadgen.utils.text import normalize_for_quote, quote_in_context

DISCOVERY_FILTER_PROMPT_VERSION: Final = "v1"
DISCOVERY_FILTER_OUTPUT_TOOL: Final = "submit_drops"

# What one result may take of the prompt. A round has at most 25 results.
FILTER_TITLE_MAX_CHARS: Final[int] = 200
FILTER_SNIPPET_MAX_CHARS: Final[int] = 500
FILTER_URL_MAX_CHARS: Final[int] = 200

# 25 full results are about 10,000 input tokens and 25 drops about 2,500 output
# tokens; three requests that resend earlier output come to about 45,000.
DISCOVERY_FILTER_MAX_OUTPUT_TOKENS: Final[int] = 2_500
DISCOVERY_FILTER_TOTAL_TOKENS: Final[int] = 60_000

# Shorter evidence is found almost anywhere, so it proves nothing.
MIN_EVIDENCE_CHARS: Final[int] = 4

# Every tag the renderer below writes.
_TAG_RE: Final = re.compile(
    r"(?i)<\s*(/?\s*(?:candidate|result|title|run_parameters|untrusted_web_content))"
)


@dataclass(frozen=True, slots=True)
class CandidateResult:
    """One search result of a candidate."""

    url: str
    title: str
    snippet: str


@dataclass(frozen=True, slots=True)
class DiscoveryCandidate:
    """One domain a round found, with every result that named it."""

    domain: NormalizedDomain
    results: tuple[CandidateResult, ...]


def _line(text: str) -> str:
    """Untrusted text on one line, unable to open or close one of our tags."""
    return _TAG_RE.sub(r"< \1", " ".join(text.split()))


def _shown(result: CandidateResult) -> CandidateResult:
    """
    The result as the model sees it.

    Text is cut after its tags are neutralised. A URL is cut before it is
    escaped, so no entity is split.
    """
    return CandidateResult(
        url=html.escape(result.url[:FILTER_URL_MAX_CHARS], quote=True),
        title=_line(result.title)[:FILTER_TITLE_MAX_CHARS],
        snippet=_line(result.snippet)[:FILTER_SNIPPET_MAX_CHARS],
    )


def _render_candidate(
    index: int, domain: NormalizedDomain, results: Sequence[CandidateResult]
) -> str:
    lines = [f'<candidate index="{index}" domain="{html.escape(domain, quote=True)}">']
    for result in results:
        lines.append(f'<result url="{result.url}">')
        lines.append(f"<title>{result.title}</title>")
        lines.append(result.snippet)
        lines.append("</result>")
    lines.append("</candidate>")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class DiscoveryFilterDeps:
    """
    The candidates of one round, as the filter agent sees them.

    ``evidence`` holds, per candidate, each shown field on its own and normalised:
    our markup is not in it, and no quote can span two fields.
    """

    prompt: str
    evidence: tuple[tuple[str, ...], ...]

    @classmethod
    def from_candidates(
        cls,
        *,
        sector: str,
        region: str,
        candidates: Sequence[DiscoveryCandidate],
    ) -> Self:
        if not candidates:
            raise ValueError("Cannot build discovery filter deps without candidates")

        rendered: list[str] = []
        evidence: list[tuple[str, ...]] = []
        for index, candidate in enumerate(candidates):
            results = [_shown(result) for result in candidate.results]
            rendered.append(_render_candidate(index, candidate.domain, results))
            fields = [candidate.domain]
            for result in results:
                fields.extend((result.url, result.title, result.snippet))
            evidence.append(tuple(normalize_for_quote(field) for field in fields))

        prompt = "\n".join(
            [
                "<run_parameters>",
                f"sector: {_line(sector)}",
                f"region: {_line(region)}",
                "</run_parameters>",
                "",
                "<untrusted_web_content>",
                *rendered,
                "</untrusted_web_content>",
            ]
        )
        return cls(prompt=prompt, evidence=tuple(evidence))


def accepted_drops(
    drops: Sequence[DiscoveryDrop], evidence: Sequence[Sequence[str]]
) -> dict[int, DiscoveryDrop]:
    """
    The drops that count, by candidate index. Pure.

    A drop is ignored when its index is unknown or already covered, or when its
    evidence is too short or not found in one field of that very candidate.
    """
    accepted: dict[int, DiscoveryDrop] = {}
    for drop in drops:
        index = drop.candidate_index
        if not 0 <= index < len(evidence) or index in accepted:
            continue
        if len(normalize_for_quote(drop.evidence)) < MIN_EVIDENCE_CHARS:
            continue
        if any(quote_in_context(drop.evidence, field) for field in evidence[index]):
            accepted[index] = drop
    return accepted


def build_discovery_filter_agent(
    cfg: LLMConfig, prompt: str
) -> Agent[DiscoveryFilterDeps, DiscoveryFilterOutput]:
    """
    Names the candidates of a round that are clearly not worth research.

    No output validator: ``accepted_drops`` ignores a bad drop, and a retry
    would only cost more.
    """
    return Agent(
        output_type=ToolOutput(
            DiscoveryFilterOutput, name=DISCOVERY_FILTER_OUTPUT_TOOL
        ),
        deps_type=DiscoveryFilterDeps,
        instructions=prompt,
        retries=cfg.agent_retries,
    )


async def run_discovery_filter(
    agent: Agent[DiscoveryFilterDeps, DiscoveryFilterOutput],
    *,
    model: Model,
    cfg: LLMConfig,
    deps: DiscoveryFilterDeps,
    usage: RunUsage,
) -> AgentRun[DiscoveryFilterOutput]:
    """
    ``usage`` is updated in place, so the caller can count a failed run too.

    It counts answered requests only: one that failed or timed out is missing.
    """
    async with translate_agent_errors():
        result = await agent.run(
            deps.prompt,
            model=model,
            deps=deps,
            model_settings=model_settings(
                cfg, max_output_tokens=DISCOVERY_FILTER_MAX_OUTPUT_TOKENS
            ),
            usage_limits=usage_limits(cfg, total_tokens=DISCOVERY_FILTER_TOTAL_TOKENS),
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
    "DISCOVERY_FILTER_OUTPUT_TOOL",
    "DISCOVERY_FILTER_PROMPT_VERSION",
    "CandidateResult",
    "DiscoveryCandidate",
    "DiscoveryFilterDeps",
    "accepted_drops",
    "build_discovery_filter_agent",
    "run_discovery_filter",
]
