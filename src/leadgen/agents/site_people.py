"""
The site people agent (LG-015 B4): lists the people a company's own pages name.

Tool-less. Its output is checked in Python (services.site_contacts.ground_people)
and an entry that fails is dropped, never retried. Built once per process.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Self

from pydantic_ai import Agent, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from leadgen.agents.deps import (
    MAX_CONTEXT_CHARS,
    EvidenceDocument,
    evidence_documents,
    render_context,
)
from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import AgentRun, model_settings, usage_limits
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import LLMConfig
from leadgen.domain.schemas import NormalizedDomain, SitePeopleOutput

SITE_PEOPLE_PROMPT_VERSION: Final = "v1"
SITE_PEOPLE_OUTPUT_TOOL: Final = "submit_people"
SITE_PEOPLE_MAX_OUTPUT_TOKENS: Final[int] = 2_000
SITE_PEOPLE_TOTAL_TOKENS: Final[int] = 80_000


@dataclass(frozen=True, slots=True)
class SitePeopleDeps:
    """First-party pages of one company, as the people agent sees them."""

    domain: NormalizedDomain
    context: str
    documents: tuple[EvidenceDocument, ...]

    @classmethod
    def from_documents(
        cls, *, domain: NormalizedDomain, documents: Sequence[SourceDocument]
    ) -> Self:
        if not documents:
            raise ValueError("Cannot build site people deps with empty documents")
        context = render_context(documents)
        if len(context) > MAX_CONTEXT_CHARS:
            raise ValueError(
                f"Context exceeds maximum of {MAX_CONTEXT_CHARS} characters"
            )
        return cls(
            domain=domain,
            context=context,
            documents=evidence_documents(domain, documents),
        )


def build_site_people_agent(
    cfg: LLMConfig, prompt: str
) -> Agent[SitePeopleDeps, SitePeopleOutput]:
    """
    Lists people a company's own pages name, with their role.

    No output validator: grounding is checked in Python afterwards, and an
    entry that fails it is dropped rather than retried.
    """
    return Agent(
        output_type=ToolOutput(SitePeopleOutput, name=SITE_PEOPLE_OUTPUT_TOOL),
        deps_type=SitePeopleDeps,
        instructions=prompt,
        retries=cfg.agent_retries,
    )


async def run_site_people(
    agent: Agent[SitePeopleDeps, SitePeopleOutput],
    *,
    model: Model,
    cfg: LLMConfig,
    deps: SitePeopleDeps,
    usage: RunUsage,
) -> AgentRun[SitePeopleOutput]:
    """``usage`` is updated in place, so the caller can count a failed run too."""
    async with translate_agent_errors():
        result = await agent.run(
            f"Company domain: {deps.domain}\n\n{deps.context}",
            model=model,
            deps=deps,
            model_settings=model_settings(
                cfg, max_output_tokens=SITE_PEOPLE_MAX_OUTPUT_TOKENS
            ),
            usage_limits=usage_limits(cfg, total_tokens=SITE_PEOPLE_TOTAL_TOKENS),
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
    "SITE_PEOPLE_OUTPUT_TOOL",
    "SITE_PEOPLE_PROMPT_VERSION",
    "SitePeopleDeps",
    "build_site_people_agent",
    "run_site_people",
]
