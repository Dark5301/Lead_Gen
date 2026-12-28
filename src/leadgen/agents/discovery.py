import re
from typing import Final

from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from leadgen.agents.deps import (
    DISCOVERY_MAX_OUTPUT_TOKENS,
    DISCOVERY_TOTAL_TOKENS,
    DiscoveryDeps,
)
from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import AgentRun, model_settings, usage_limits
from leadgen.config.settings import LLMConfig
from leadgen.domain.schemas import DiscoveryPlan

# v2 is v1 plus a section for follow-up rounds (LG-015); a first round reads the
# same rules as v1 and gets the same run parameters. v3 aims at small independent
# distributors (LG-017).
DISCOVERY_PROMPT_VERSION: Final = "v3"

_RUN_TAG_RE: Final = re.compile(r"(?i)<\s*(/?run_parameters)")


def _defang(text: str) -> str:
    return _RUN_TAG_RE.sub(r"< \1", text)


def _one_line(text: str) -> str:
    return _defang(" ".join(text.split()))


def _render_run_parameters(deps: DiscoveryDeps) -> str:
    keywords = ", ".join(_defang(k) for k in deps.request.keywords)
    lines = [
        "<run_parameters>",
        f"sector: {_defang(deps.request.sector)}",
        f"region: {_defang(deps.request.region)}",
        f"keywords: {keywords}",
        # Fixed (LG-017-F1): the prompt defines "any" as our one target size.
        "company_size: any",
        f"max_queries: {deps.max_queries}",
    ]
    if deps.round_number > 1:
        # Earlier queries are model output, so they are data like the rest.
        lines.append(f"round: {deps.round_number}")
        lines.append("previous_queries:")
        lines.extend(f"- {_one_line(q)}" for q in deps.previous_queries)
        lines.append(f"known_domains: {', '.join(deps.known_domains)}")
    lines.append("</run_parameters>")
    return "\n".join(lines)


def build_discovery_agent(
    cfg: LLMConfig,
    prompt: str,
) -> Agent[DiscoveryDeps, DiscoveryPlan]:
    agent = Agent(
        output_type=ToolOutput(DiscoveryPlan, name="submit_plan"),
        deps_type=DiscoveryDeps,
        instructions=prompt,
        retries=cfg.agent_retries,
    )

    @agent.output_validator
    def _check_budget(
        ctx: RunContext[DiscoveryDeps],
        out: DiscoveryPlan,
    ) -> DiscoveryPlan:
        if len(out.queries) > ctx.deps.max_queries:
            raise ModelRetry(f"return at most {ctx.deps.max_queries} queries")
        return out

    return agent


async def run_discovery(
    agent: Agent[DiscoveryDeps, DiscoveryPlan],
    *,
    model: Model,
    cfg: LLMConfig,
    deps: DiscoveryDeps,
    usage: RunUsage | None = None,
) -> AgentRun[DiscoveryPlan]:
    """``usage`` is updated in place, so the caller can count a failed run too."""
    usage = RunUsage() if usage is None else usage
    async with translate_agent_errors():
        result = await agent.run(
            _render_run_parameters(deps),
            model=model,
            deps=deps,
            model_settings=model_settings(
                cfg, max_output_tokens=DISCOVERY_MAX_OUTPUT_TOKENS
            ),
            usage_limits=usage_limits(cfg, total_tokens=DISCOVERY_TOTAL_TOKENS),
            usage=usage,
        )
    return AgentRun(
        output=result.output,
        model_name=cfg.model,
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )
