"""
``leadgen preflight``: check every dependency without starting the service.

Deliberately builds each client on its own instead of ``build_pipeline_deps``,
so one broken dependency does not hide the others, and writes nothing.
"""

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from typing import Final
from urllib.parse import urlsplit

import openai
from openai.types.chat import ChatCompletionFunctionToolParam

from leadgen.agents.models import REASONING_TOKEN_HEADROOM, build_openai_client
from leadgen.cli.commands import (
    EXIT_FAILED,
    EXIT_OK,
    Subparsers,
    database,
    out,
    redis_client,
    vector_store,
)
from leadgen.clients.embeddings import build_embedder
from leadgen.config.settings import (
    OPENAI_DEFAULT_BASE_URL,
    Settings,
    embedding_host,
    is_reasoning_model,
)
from leadgen.domain.errors import DomainError, UpstreamError
from leadgen.services.vector_admin import check_provenance, expected_provenance

CHECK_TIMEOUT_S: Final[float] = 60.0
_PROBE_TOKENS: Final[int] = 64
# Every agent answers through a tool call, so the probe must make one.
_PROBE_TOOL: Final[ChatCompletionFunctionToolParam] = {
    "type": "function",
    "function": {
        "name": "submit_probe",
        "description": "Report that the model is ready.",
        "parameters": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
    },
}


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


async def _embeddings(settings: Settings) -> str:
    embedder = build_embedder(settings.embedding)
    try:
        vectors = await embedder.embed(["preflight"])
    finally:
        await embedder.aclose()
    return (
        f"model={settings.embedding.model} dimension={len(vectors[0])} "
        f"embedding_host={embedding_host(settings.embedding)}"
    )


async def _chat(settings: Settings) -> str:
    cfg = settings.llm
    provider, _, name = cfg.model.partition(":")
    if provider != "openai":
        raise ValueError("unsupported LLM provider")
    max_tokens = _PROBE_TOKENS
    if is_reasoning_model(cfg.model):
        max_tokens += REASONING_TOKEN_HEADROOM
    client = build_openai_client(cfg)
    try:
        response = await client.chat.completions.create(
            model=name,
            messages=[{"role": "user", "content": "Call submit_probe with ok=true."}],
            tools=[_PROBE_TOOL],
            tool_choice="required",
            max_completion_tokens=max_tokens,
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
    effort = cfg.reasoning_effort or "default"
    return f"model={cfg.model} effort={effort} tool_call=ok"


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


async def run(args: argparse.Namespace, settings: Settings) -> int:
    checks: list[tuple[str, Callable[[Settings], Awaitable[str]]]] = [
        ("postgres", _postgres),
        ("redis", _redis),
        ("embeddings", _embeddings),
        ("chat", _chat),
        ("qdrant", _qdrant),
    ]
    out(f"host  llm: {_host(settings.llm.base_url)}")
    out(f"host  embedding: {_host(settings.embedding.base_url)}")
    passed = True
    for name, check in checks:
        if name == "chat" and args.skip_chat:
            out("skip  chat: --skip-chat")
            continue
        passed = await _run_check(name, check, settings) and passed
    return EXIT_OK if passed else EXIT_FAILED


def register(commands: Subparsers) -> None:
    parser = commands.add_parser(
        "preflight", help="check Postgres, Redis, OpenAI and Qdrant"
    )
    parser.add_argument(
        "--skip-chat", action="store_true", help="do not call the chat model"
    )
    parser.set_defaults(handler=run)
