from typing import Final

from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from leadgen.agents.deps import (
    QUALIFICATION_MAX_OUTPUT_TOKENS,
    QUALIFICATION_TOTAL_TOKENS,
    QualificationDeps,
)
from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import AgentRun, model_settings, usage_limits
from leadgen.config.settings import LLMConfig
from leadgen.domain.schemas import (
    CompanyQualification,
    CompanyQualificationV2Output,
    CompanyQualificationV3Output,
    CompanyQualificationV5Output,
)
from leadgen.utils.text import GAP_MARKER, has_gap_marker, quote_in_context

# The one output tool of every qualification agent; the evaluation suite reads it
# back from the message history to tell a rejected answer from other failures.
QUALIFICATION_OUTPUT_TOOL: Final[str] = "submit_qualification"

# Every output whose quotes cite document_index.
type CitedOutput = CompanyQualificationV2Output | CompanyQualificationV5Output


def build_qualification_agent(
    cfg: LLMConfig, prompt: str
) -> Agent[QualificationDeps, CompanyQualification]:
    agent = Agent(
        output_type=ToolOutput(CompanyQualification, name=QUALIFICATION_OUTPUT_TOOL),
        deps_type=QualificationDeps,
        instructions=prompt,
        retries=cfg.agent_retries,
    )

    @agent.output_validator
    def check_quotes(
        ctx: RunContext[QualificationDeps], out: CompanyQualification
    ) -> CompanyQualification:
        ungrounded = [
            i
            for i, quote in enumerate(out.source_quotes)
            if not quote_in_context(quote, ctx.deps.normalized_context)
        ]
        if ungrounded:
            raise ModelRetry(
                f"source_quotes at indices {ungrounded} are not verbatim from "
                "the provided content; copy exact text or remove them"
            )
        if len(out.source_quotes) < ctx.deps.min_source_quotes:
            raise ModelRetry(
                f"need at least {ctx.deps.min_source_quotes} verbatim "
                "source_quotes from the provided content"
            )
        return out

    return agent


async def run_qualification(
    agent: Agent[QualificationDeps, CompanyQualification],
    *,
    model: Model,
    cfg: LLMConfig,
    deps: QualificationDeps,
    usage: RunUsage | None = None,
) -> AgentRun[CompanyQualification]:
    """``usage`` is updated in place, so the caller can count a failed run too."""
    usage = RunUsage() if usage is None else usage
    async with translate_agent_errors():
        result = await agent.run(
            f"Company domain: {deps.domain}\n\n{deps.context}",
            model=model,
            deps=deps,
            model_settings=model_settings(
                cfg, max_output_tokens=QUALIFICATION_MAX_OUTPUT_TOKENS
            ),
            usage_limits=usage_limits(cfg, total_tokens=QUALIFICATION_TOTAL_TOKENS),
            usage=usage,
        )
    return AgentRun(
        output=result.output,
        model_name=cfg.model,
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )


def _build_cited_agent[O: CitedOutput](
    cfg: LLMConfig, prompt: str, output_type: type[O]
) -> Agent[QualificationDeps, O]:
    """The agent behind every prompt version that cites document_index."""
    agent: Agent[QualificationDeps, O] = Agent(
        output_type=ToolOutput(output_type, name=QUALIFICATION_OUTPUT_TOOL),
        deps_type=QualificationDeps,
        instructions=prompt,
        retries=cfg.agent_retries,
    )

    @agent.output_validator
    def check_citations(ctx: RunContext[QualificationDeps], out: O) -> O:
        documents = ctx.deps.documents

        bad = [
            i
            for i, c in enumerate(out.source_quotes)
            if c.document_index >= len(documents)
        ]
        if bad:
            raise ModelRetry(
                f"source_quotes at indices {bad} cite a document_index that "
                "does not exist"
            )

        joined = [i for i, c in enumerate(out.source_quotes) if has_gap_marker(c.text)]
        if joined:
            raise ModelRetry(
                f"source_quotes at indices {joined} contain {GAP_MARKER}, which marks "
                "text left out of the document; quote one unbroken span instead"
            )

        ungrounded = [
            i
            for i, c in enumerate(out.source_quotes)
            if not quote_in_context(c.text, documents[c.document_index].normalized_text)
        ]
        if ungrounded:
            raise ModelRetry(
                f"source_quotes at indices {ungrounded} are not verbatim from "
                "the cited document; copy exact text or remove them"
            )

        first_party_docs = [i for i, d in enumerate(documents) if d.is_first_party]
        cited_first_party = sum(
            documents[c.document_index].is_first_party for c in out.source_quotes
        )
        # With no first-party document there is nothing to ask the model for:
        # the policy decides.
        if first_party_docs and cited_first_party < ctx.deps.min_source_quotes:
            raise ModelRetry(
                f"need at least {ctx.deps.min_source_quotes} verbatim "
                "source_quotes from first-party documents "
                f"(document_index in {first_party_docs})"
            )
        return out

    return agent


def build_qualification_agent_v2(
    cfg: LLMConfig, prompt: str
) -> Agent[QualificationDeps, CompanyQualificationV2Output]:
    return _build_cited_agent(cfg, prompt, CompanyQualificationV2Output)


def build_qualification_agent_v3(
    cfg: LLMConfig, prompt: str
) -> Agent[QualificationDeps, CompanyQualificationV3Output]:
    return _build_cited_agent(cfg, prompt, CompanyQualificationV3Output)


def build_qualification_agent_v5(
    cfg: LLMConfig, prompt: str
) -> Agent[QualificationDeps, CompanyQualificationV5Output]:
    # The stated sizes are not checked here: they must never cost a retry.
    return _build_cited_agent(cfg, prompt, CompanyQualificationV5Output)


async def run_cited_qualification[O: CitedOutput](
    agent: Agent[QualificationDeps, O],
    *,
    model: Model,
    cfg: LLMConfig,
    deps: QualificationDeps,
    usage: RunUsage | None = None,
) -> AgentRun[O]:
    """``usage`` is updated in place, so the caller can count a failed run too."""
    usage = RunUsage() if usage is None else usage
    async with translate_agent_errors():
        result = await agent.run(
            f"Company domain: {deps.domain}\n\n{deps.context}",
            model=model,
            deps=deps,
            model_settings=model_settings(
                cfg, max_output_tokens=QUALIFICATION_MAX_OUTPUT_TOKENS
            ),
            usage_limits=usage_limits(cfg, total_tokens=QUALIFICATION_TOTAL_TOKENS),
            usage=usage,
        )
    return AgentRun(
        output=result.output,
        model_name=cfg.model,
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )


async def run_qualification_v2(
    agent: Agent[QualificationDeps, CompanyQualificationV2Output],
    *,
    model: Model,
    cfg: LLMConfig,
    deps: QualificationDeps,
) -> AgentRun[CompanyQualificationV2Output]:
    return await run_cited_qualification(agent, model=model, cfg=cfg, deps=deps)
