"""
``leadgen preflight``: check every dependency without starting the service.

Deliberately builds each client on its own instead of ``build_pipeline_deps``,
so one broken dependency does not hide the others, and writes nothing.
"""

import argparse
import asyncio
import math
from collections.abc import Awaitable, Callable
from typing import Final
from urllib.parse import urlsplit

import openai
from openai.types.chat import ChatCompletionFunctionToolParam
from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.usage import RunUsage, UsageLimits

from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import (
    build_chat_model,
    build_openai_client,
    model_settings,
    reasoning_headroom,
)
from leadgen.cli.commands import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_USAGE,
    Subparsers,
    database,
    err,
    out,
    redis_client,
    vector_store,
)
from leadgen.clients.embeddings import build_embedder
from leadgen.config.settings import (
    OPENAI_DEFAULT_BASE_URL,
    LLMConfig,
    Settings,
    embedding_host,
    research_llm,
)
from leadgen.domain.errors import DomainError, UpstreamError
from leadgen.services.vector_admin import check_provenance, expected_provenance

CHECK_TIMEOUT_S: Final[float] = 120.0
_PROBE_TOKENS: Final[int] = 64
_PROBE_TOOL_NAME: Final[str] = "submit_probe"
# Unlike each other on purpose: an API that merges them returns one vector, or the
# same one twice, and reindexing would then store wrong vectors.
_EMBEDDING_PROBES: Final[tuple[str, str]] = (
    "industrial fastener distributor in Ohio",
    "dental clinic software",
)
# Every agent answers through a tool call, so the probe must make one.
_PROBE_TOOL: Final[ChatCompletionFunctionToolParam] = {
    "type": "function",
    "function": {
        "name": _PROBE_TOOL_NAME,
        "description": "Report that the model is ready.",
        "parameters": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
    },
}


class _Probe(BaseModel):
    ok: bool


def _host(base_url: object | None) -> str:
    """Only the host: a base URL's path or user info may hold a secret."""
    url = str(base_url) if base_url else OPENAI_DEFAULT_BASE_URL
    return urlsplit(url).hostname or "unknown"


async def _postgres(settings: Settings) -> str:
    async with database(settings) as session_factory, session_factory() as session:
        connection = await session.connection()
        await connection.exec_driver_sql("SELECT 1")
    return "reachable"


async def _redis(settings: Settings) -> str:
    async with redis_client(settings) as client:
        await client.ping()
    return "reachable"


def _embeddings_error(error_type: str) -> UpstreamError:
    return UpstreamError(
        service="embeddings",
        retryable=False,
        status_code=None,
        error_type=error_type,
    )


async def _embeddings(settings: Settings) -> str:
    embedder = build_embedder(settings.embedding)
    try:
        # The embedder itself checks how many vectors come back, and their size.
        first, second = await embedder.embed(_EMBEDDING_PROBES)
        if first == second:
            raise _embeddings_error("IdenticalVectors")
        # Alone it cannot be mixed up, so it shows which of the two is really its.
        [alone] = await embedder.embed(_EMBEDDING_PROBES[1:])
    finally:
        await embedder.aclose()
    if not math.dist(alone, second) < math.dist(alone, first):
        raise _embeddings_error("OrderMismatch")
    return (
        f"model={settings.embedding.model} dimension={len(first)} "
        f"embedding_host={embedding_host(settings.embedding)}"
    )


async def _check_retry(cfg: LLMConfig) -> None:
    """
    Make the model redo an answer, as every agent may have to.

    Some providers want something back from the first answer (Gemini its thought
    signature) and refuse the second request without it. At most two requests.
    """
    agent = Agent(
        output_type=ToolOutput(_Probe, name=_PROBE_TOOL_NAME),
        instructions="Call submit_probe with ok=true. Call it again if asked to.",
        retries=1,
    )

    @agent.output_validator
    def _reject_the_first(ctx: RunContext[object], out: _Probe) -> _Probe:
        if ctx.retry == 0:
            raise ModelRetry("Call submit_probe with ok=true once more.")
        return out

    model = build_chat_model(cfg)
    usage = RunUsage()
    try:
        async with translate_agent_errors():
            await agent.run(
                "Report that you are ready.",
                model=model,
                model_settings=model_settings(cfg, max_output_tokens=_PROBE_TOKENS),
                usage_limits=UsageLimits(request_limit=2),
                usage=usage,
            )
    except UpstreamError as exc:
        # "from None": the provider's message may echo request content.
        refused = exc.status_code == 400 and usage.requests > 0
        raise UpstreamError(
            service=exc.service,
            retryable=exc.retryable,
            status_code=exc.status_code,
            error_type="RetryRejected" if refused else exc.error_type,
        ) from None
    finally:
        if isinstance(model, OpenAIChatModel):
            await model.client.close()


async def _chat(settings: Settings) -> str:
    return await _check_model(settings.llm)


async def _research_chat(settings: Settings) -> str:
    return await _check_model(research_llm(settings))


async def _check_model(cfg: LLMConfig) -> str:
    provider, _, name = cfg.model.partition(":")
    if provider != "openai":
        raise ValueError("unsupported LLM provider")
    client = build_openai_client(cfg)
    try:
        response = await client.chat.completions.create(
            model=name,
            messages=[{"role": "user", "content": "Call submit_probe with ok=true."}],
            tools=[_PROBE_TOOL],
            tool_choice="required",
            max_completion_tokens=_PROBE_TOKENS + reasoning_headroom(cfg.model),
            temperature=openai.omit if cfg.temperature is None else cfg.temperature,
            reasoning_effort=(
                openai.omit if cfg.reasoning_effort is None else cfg.reasoning_effort
            ),
        )
    except openai.BadRequestError:
        # e.g. gpt-6-* on Chat Completions with reasoning_effort other than none.
        # "from None": the provider's message may echo request content.
        raise UpstreamError(
            service="llm",
            retryable=False,
            status_code=400,
            error_type="ToolCallRejected",
        ) from None
    finally:
        await client.close()
    message = response.choices[0].message if response.choices else None
    if message is None or not message.tool_calls:
        raise UpstreamError(
            service="llm", retryable=False, status_code=None, error_type="NoToolCall"
        )
    await _check_retry(cfg)
    effort = cfg.reasoning_effort or "default"
    return f"model={cfg.model} effort={effort} tool_call=ok retry=ok"


async def _qdrant(settings: Settings) -> str:
    name = settings.qdrant.collection_name
    async with vector_store(settings) as store:
        if not await store.collection_exists():
            return f"collection={name} not created yet"
        async with database(settings) as session_factory:
            state = await check_provenance(
                session_factory, store, expected_provenance(settings)
            )
    return f"collection={name} provenance={state}"


async def _run_check(
    name: str,
    check: Callable[[Settings], Awaitable[str]],
    settings: Settings,
) -> bool:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_S):
            detail = await check(settings)
    except DomainError as exc:
        reason = getattr(exc, "reason", None)
        suffix = f" ({reason})" if reason else ""
        out(f"FAIL  {name}: {exc}{suffix}")
        return False
    except Exception as exc:
        out(f"FAIL  {name}: {type(exc).__name__}")
        return False
    out(f"ok    {name}: {detail}")
    return True


# In the order they run and print.
_CHECKS: Final[dict[str, Callable[[Settings], Awaitable[str]]]] = {
    "postgres": _postgres,
    "redis": _redis,
    "embeddings": _embeddings,
    "chat": _chat,
    "qdrant": _qdrant,
}


async def run(args: argparse.Namespace, settings: Settings) -> int:
    only: list[str] = args.only or list(_CHECKS)
    if args.only and "chat" in only and args.skip_chat:
        err("--only chat cannot be combined with --skip-chat")
        return EXIT_USAGE
    out(f"host  llm: {_host(settings.llm.base_url)}")
    out(f"host  embedding: {_host(settings.embedding.base_url)}")
    passed = True
    for name, check in _CHECKS.items():
        if name not in only:
            continue
        if name == "chat" and args.skip_chat:
            out("skip  chat: --skip-chat")
            continue
        passed = await _run_check(name, check, settings) and passed
        # Another model on the same key: it may be missing from the plan, or answer
        # differently, so it is proven the same way (LG-020).
        if name == "chat" and research_llm(settings) != settings.llm:
            passed = (
                await _run_check("chat (research)", _research_chat, settings) and passed
            )
    return EXIT_OK if passed else EXIT_FAILED


def register(commands: Subparsers) -> None:
    parser = commands.add_parser(
        "preflight", help="check Postgres, Redis, OpenAI and Qdrant"
    )
    parser.add_argument(
        "--skip-chat", action="store_true", help="do not call the chat model"
    )
    parser.add_argument(
        "--only",
        metavar="NAME",
        choices=tuple(_CHECKS),
        action="append",
        default=None,
        help=f"run only this check (repeatable): {', '.join(_CHECKS)}",
    )
    parser.set_defaults(handler=run)
