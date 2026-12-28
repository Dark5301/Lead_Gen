"""
The fact check agent (LG-020): does a quote prove a claim?

Tool-less. It sees a claim, the quote with a little text around it and the page's
date, and nothing else: not the other pages, the company or the checklist.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic_ai import Agent, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import AgentRun, model_settings, usage_limits
from leadgen.agents.research import one_line
from leadgen.config.settings import LLMConfig
from leadgen.domain.research_schemas import FactChecks
from leadgen.domain.schemas import PromptVersion

FACT_CHECK_PROMPT_VERSION: Final[PromptVersion] = "v1"
FACT_CHECK_OUTPUT_TOOL: Final = "submit_checks"
FACT_CHECK_AGENT_RETRIES: Final[int] = 1

# The most facts one request checks: about 1,200 characters each.
MAX_CHECK_ITEMS: Final[int] = 40
FACT_CHECK_MAX_OUTPUT_TOKENS: Final[int] = 2_000
FACT_CHECK_TOTAL_TOKENS: Final[int] = 60_000

# Around the quote inside its passage. A page's own marks are removed first.
_OPEN, _CLOSE = "⟦", "⟧"


@dataclass(frozen=True, slots=True)
class CheckItem:
    claim: str = field(repr=False)
    before: str = field(repr=False)
    quote: str = field(repr=False)
    after: str = field(repr=False)
    date: str | None


def _plain(text: str) -> str:
    return one_line(text.replace(_OPEN, "").replace(_CLOSE, ""))


def render_checks(items: Sequence[CheckItem]) -> str:
    """The items, numbered from 1."""
    lines = ["<untrusted_web_content>"]
    for number, item in enumerate(items, start=1):
        passage = (
            f"{_plain(item.before)} {_OPEN}{_plain(item.quote)}{_CLOSE} "
            f"{_plain(item.after)}"
        )
        lines += [
            f'<item number="{number}">',
            f"<claim>{_plain(item.claim)}</claim>",
            f"page_date: {_plain(item.date or 'none')}",
            f"<passage>{passage.strip()}</passage>",
            "</item>",
        ]
    lines.append("</untrusted_web_content>")
    return "\n".join(lines)


def supported_items(checks: FactChecks, count: int) -> frozenset[int]:
    """
    The numbers of the items that passed. Pure.

    A missing answer means not supported, and so do two answers that disagree.
    """
    passed = {v.item for v in checks.verdicts if v.verdict == "supported"}
    failed = {v.item for v in checks.verdicts if v.verdict != "supported"}
    return frozenset(n for n in passed - failed if 1 <= n <= count)


def build_fact_check_agent(cfg: LLMConfig, prompt: str) -> Agent[None, FactChecks]:
    return Agent(
        output_type=ToolOutput(FactChecks, name=FACT_CHECK_OUTPUT_TOOL),
        instructions=prompt,
        retries=FACT_CHECK_AGENT_RETRIES,
    )


async def run_fact_check(
    agent: Agent[None, FactChecks],
    *,
    model: Model,
    cfg: LLMConfig,
    items: Sequence[CheckItem],
    usage: RunUsage,
) -> AgentRun[FactChecks]:
    """``usage`` is updated in place, so a failed check is counted too."""
    if not 1 <= len(items) <= MAX_CHECK_ITEMS:
        raise ValueError(f"a fact check takes 1 to {MAX_CHECK_ITEMS} items")
    async with translate_agent_errors():
        result = await agent.run(
            render_checks(items),
            model=model,
            model_settings=model_settings(
                cfg, max_output_tokens=FACT_CHECK_MAX_OUTPUT_TOKENS
            ),
            usage_limits=usage_limits(
                cfg,
                total_tokens=FACT_CHECK_TOTAL_TOKENS,
                retries=FACT_CHECK_AGENT_RETRIES,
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
    "FACT_CHECK_OUTPUT_TOOL",
    "FACT_CHECK_PROMPT_VERSION",
    "MAX_CHECK_ITEMS",
    "CheckItem",
    "build_fact_check_agent",
    "render_checks",
    "run_fact_check",
    "supported_items",
]
