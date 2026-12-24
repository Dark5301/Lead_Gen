"""LG-011 I12 and I19: the operator command line against real Postgres and Redis."""

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from openai import AsyncOpenAI
from pydantic_ai import models
from qdrant_client import AsyncQdrantClient
from redis.asyncio import Redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from leadgen import cli
from leadgen.agents import models as agent_models
from leadgen.cli import commands
from leadgen.cli.commands import index as index_command
from leadgen.clients import qdrant as qdrant_module
from leadgen.config.settings import get_settings
from leadgen.db.engine import session_scope
from leadgen.db.models import ContactAccessEvent, Lead, VectorCollection
from leadgen.domain.contacts import ContactSearchStatus
from leadgen.domain.enums import LeadStatus
from tests.integration.contacts_suite.support import seed_lead
from tests.support.pipeline import FakeEmbedder, MemoryQdrant, MemoryStore

pytestmark = pytest.mark.asyncio(loop_scope="session")

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
def cli_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    postgres_url: str,
    redis_url: str,
    engine: object,
) -> pytest.MonkeyPatch:
    """Environment for ``leadgen``, pointing at the test services."""
    monkeypatch.chdir(tmp_path)
    values = {
        "LEADGEN_POSTGRES__DSN": postgres_url,
        "LEADGEN_REDIS__URL": redis_url,
        "LEADGEN_TAVILY__API_KEY": "tvly-test",
        "LEADGEN_LLM__API_KEY": "sk-llm-secret",
        "LEADGEN_EMBEDDING__API_KEY": "sk-embed-secret",
        "LEADGEN_QDRANT__URL": "https://qdrant.invalid:6333",
        "LEADGEN_QDRANT__API_KEY": "qdrant-secret",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    monkeypatch.setattr(commands, "instrument_engine", lambda _engine: None)
    get_settings.cache_clear()
    return monkeypatch


def _enable_contacts(env: pytest.MonkeyPatch) -> None:
    env.setenv("LEADGEN_CONTACTS__ENABLED", "true")
    env.setenv("LEADGEN_CONTACTS__HUNTER_API_KEY", "hunter-secret")
    get_settings.cache_clear()


async def _leadgen(*argv: str) -> int:
    """Run the CLI in its own thread: it starts its own event loop."""
    try:
        return await asyncio.to_thread(cli.main, list(argv))
    finally:
        get_settings.cache_clear()


async def _states(factory: Factory) -> dict[uuid.UUID, ContactSearchStatus]:
    async with session_scope(factory) as session:
        rows = await session.execute(select(Lead.id, Lead.contacts_status))
        return {lead_id: state for lead_id, state in rows.all()}


# --- I12: contacts backfill -------------------------------------------------


@pytest.fixture
async def eligible(
    session_factory: Factory, run_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    low = await seed_lead(session_factory, run_id, domain="low.com")
    high = await seed_lead(
        session_factory, run_id, domain="high.com", status=LeadStatus.INDEXED
    )
    await seed_lead(
        session_factory, run_id, domain="new.com", status=LeadStatus.DISCOVERED
    )
    await seed_lead(
        session_factory,
        run_id,
        domain="done.com",
        contacts_status=ContactSearchStatus.FOUND,
    )
    async with session_scope(session_factory) as session:
        await session.execute(
            text("UPDATE leads SET ai_readiness_score = 10 WHERE id = :id"),
            {"id": high},
        )
    return high, low


async def test_backfill_dry_run_lists_ids_and_changes_nothing(
    cli_env: pytest.MonkeyPatch,
    session_factory: Factory,
    eligible: tuple[uuid.UUID, uuid.UUID],
    redis_client: Redis,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = await _states(session_factory)

    assert await _leadgen("contacts", "backfill", "--dry-run") == 0
    everything = capsys.readouterr().out.splitlines()
    assert await _leadgen("contacts", "backfill", "--dry-run", "--min-score", "9") == 0
    strong = capsys.readouterr().out.splitlines()
    other_run = str(uuid.uuid4())
    assert (
        await _leadgen("contacts", "backfill", "--dry-run", "--run-id", other_run) == 0
    )
    nothing = capsys.readouterr().out.splitlines()

    high, low = eligible
    assert everything == ["eligible leads: 2", str(high), str(low)]
    assert strong == ["eligible leads: 1", str(high)]
    assert nothing == ["eligible leads: 0"]
    assert await _states(session_factory) == before
    assert await redis_client.exists("leadgen") == 0


@pytest.mark.parametrize(
    ("enabled", "argv", "stdout", "stderr"),
    [
        (False, ("--yes",), "", "contacts are disabled"),
        (False, (), "", "contacts are disabled"),
        (True, (), "eligible leads: 2", "pass --yes"),
        (True, ("--run-id", str(uuid.UUID(int=1))), "eligible leads: 0", "pass --yes"),
    ],
)
async def test_backfill_refusals_exit_2_and_change_nothing(
    cli_env: pytest.MonkeyPatch,
    session_factory: Factory,
    eligible: tuple[uuid.UUID, uuid.UUID],
    redis_client: Redis,
    capsys: pytest.CaptureFixture[str],
    enabled: bool,
    argv: tuple[str, ...],
    stdout: str,
    stderr: str,
) -> None:
    if enabled:
        _enable_contacts(cli_env)

    def never(_prompt: str = "") -> str:
        raise AssertionError("the command must not prompt")

    cli_env.setattr("builtins.input", never)
    before = await _states(session_factory)

    assert await _leadgen("contacts", "backfill", *argv) == 2

    output = capsys.readouterr()
    assert output.out.strip() == stdout
    assert stderr in output.err
    assert await _states(session_factory) == before
    assert await redis_client.exists("leadgen") == 0


async def test_backfill_requests_and_enqueues(
    cli_env: pytest.MonkeyPatch,
    session_factory: Factory,
    eligible: tuple[uuid.UUID, uuid.UUID],
    redis_client: Redis,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _enable_contacts(cli_env)
    high, low = eligible

    assert await _leadgen("contacts", "backfill", "--limit", "1", "--yes") == 0

    output = capsys.readouterr()
    assert "requested: 1 enqueued: 1" in output.out
    assert "hunter-secret" not in output.out + output.err
    states = await _states(session_factory)
    assert states[high] is ContactSearchStatus.PENDING
    assert states[low] is ContactSearchStatus.NOT_REQUESTED
    assert await redis_client.xlen("leadgen") == 1
    async with session_scope(session_factory) as session:
        [event] = (await session.scalars(select(ContactAccessEvent))).all()
        assert (event.lead_id, event.action.value, event.actor.value) == (
            high,
            "BACKFILL",
            "cli",
        )


async def test_purge_command(
    cli_env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await _leadgen("contacts", "purge", "--dry-run") == 0
    assert "would delete 0 contacts from 0 leads" in capsys.readouterr().out
    assert await _leadgen("contacts", "purge") == 0
    assert "deleted 0 contacts from 0 leads" in capsys.readouterr().out

    cli_env.setenv("LEADGEN_CONTACTS__RETENTION_DAYS", "null")
    get_settings.cache_clear()
    assert await _leadgen("contacts", "purge") == 0
    assert "retention is disabled" in capsys.readouterr().out


# --- budget and index commands ----------------------------------------------


async def test_budget_commands(
    cli_env: pytest.MonkeyPatch,
    redis_client: Redis,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await _leadgen("budget", "halt", "--meter", "tavily") == 0
    assert await _leadgen("budget", "show") == 0
    shown = capsys.readouterr().out
    assert "tavily used=0 cap=unlimited halted=yes" in shown
    assert "hunter_search used=0 cap=100 halted=no" in shown

    assert await _leadgen("budget", "resume", "--meter", "tavily") == 0
    assert await _leadgen("budget", "show") == 0
    assert "tavily used=0 cap=unlimited halted=no" in capsys.readouterr().out


def _use_memory_qdrant(env: pytest.MonkeyPatch) -> MemoryQdrant:
    server = MemoryQdrant()

    def build(
        config: Any, dimension: int, *, collection_name: str | None = None
    ) -> MemoryStore:
        return server.store(collection_name or config.collection_name)

    env.setattr(commands, "build_vector_store", build)
    env.setattr(index_command, "build_embedder", lambda _cfg: FakeEmbedder())
    return server


async def test_index_adopt_reindex_status_and_drop(
    cli_env: pytest.MonkeyPatch,
    session_factory: Factory,
    run_id: uuid.UUID,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = _use_memory_qdrant(cli_env)
    await seed_lead(
        session_factory, run_id, domain="acme.com", status=LeadStatus.INDEXED
    )
    await server.store("qualified_leads").ensure_collection()

    adopted = ("index", "adopt", "--collection", "qualified_leads", "--yes")
    assert await _leadgen(*adopted) == 0
    assert await _leadgen("index", "reindex", "--target", "next_one", "--yes") == 0
    assert "reindexed 1 leads into next_one" in capsys.readouterr().out
    assert len(server.collections["next_one"]) == 1

    assert await _leadgen("index", "status") == 0
    status = capsys.readouterr().out
    assert "qualified_leads active=yes exists=yes points=0" in status
    assert "next_one active=no exists=yes points=1" in status
    assert "host=api.openai.com" in status
    assert "matches_settings=yes" in status

    active = ("--collection", "qualified_leads", "--confirm", "qualified_leads")
    assert await _leadgen("index", "drop", *active) == 2
    assert "active collection" in capsys.readouterr().err
    retired = ("--collection", "next_one", "--confirm", "next_one")
    assert await _leadgen("index", "drop", *retired) == 0
    assert set(server.collections) == {"qualified_leads"}


async def _indexed(factory: Factory, run_id: uuid.UUID, *domains: str) -> None:
    for domain in domains:
        await seed_lead(factory, run_id, domain=domain, status=LeadStatus.INDEXED)


async def test_reindex_without_yes_exits_2_and_writes_nothing(
    cli_env: pytest.MonkeyPatch,
    session_factory: Factory,
    run_id: uuid.UUID,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = _use_memory_qdrant(cli_env)
    await _indexed(session_factory, run_id, "a.com", "b.com")

    def never(_prompt: str = "") -> str:
        raise AssertionError("the command must not prompt")

    cli_env.setattr("builtins.input", never)

    assert await _leadgen("index", "reindex", "--target", "next_one") == 2

    output = capsys.readouterr()
    assert output.out.strip() == "indexed leads: 2"
    assert "pass --yes" in output.err
    assert server.collections == {}


async def test_reindex_with_matching_counts_exits_0(
    cli_env: pytest.MonkeyPatch,
    session_factory: Factory,
    run_id: uuid.UUID,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _use_memory_qdrant(cli_env)
    await _indexed(session_factory, run_id, "a.com", "b.com")

    assert await _leadgen("index", "reindex", "--target", "next_one", "--yes") == 0

    output = capsys.readouterr()
    assert "reindexed 2 leads into next_one" in output.out
    assert "mismatch" not in output.err


async def test_reindex_with_a_count_mismatch_exits_1(
    cli_env: pytest.MonkeyPatch,
    session_factory: Factory,
    run_id: uuid.UUID,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = _use_memory_qdrant(cli_env)
    await _indexed(session_factory, run_id, "a.com", "b.com")
    # A leftover point that no lead accounts for, in an adopted collection.
    await server.store("next_one").ensure_collection()
    server.collections["next_one"][uuid.uuid4()] = None  # type: ignore[assignment]
    assert await _leadgen("index", "adopt", "--collection", "next_one", "--yes") == 0
    capsys.readouterr()

    assert await _leadgen("index", "reindex", "--target", "next_one", "--yes") == 1

    assert "count mismatch: points=3 indexed leads=2" in capsys.readouterr().err


async def test_index_errors_exit_1(
    cli_env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_memory_qdrant(cli_env)

    missing = ("index", "adopt", "--collection", "not_there", "--yes")
    assert await _leadgen(*missing) == 1

    assert "does not exist" in capsys.readouterr().err


# --- I19: preflight ---------------------------------------------------------


class _Upstreams:
    """OpenAI and Qdrant served from memory, over their real SDKs."""

    def __init__(self) -> None:
        self.openai: list[httpx2.Request] = []
        self.qdrant: list[httpx.Request] = []
        self.embedding_status = 200
        self.collection_points: int | None = None

    def serve_openai(self, request: httpx2.Request) -> httpx2.Response:
        self.openai.append(request)
        if request.url.path.endswith("/embeddings"):
            if self.embedding_status != 200:
                return httpx2.Response(
                    self.embedding_status,
                    json={"error": {"message": "bad key sk-embed-secret"}},
                )
            return httpx2.Response(
                200,
                json={
                    "object": "list",
                    "model": "text-embedding-3-small",
                    "data": [
                        {
                            "object": "embedding",
                            "index": index,
                            # The same text gives the same vector in every call.
                            "embedding": [float(len(text))] * 1536,
                        }
                        for index, text in enumerate(
                            json.loads(request.content)["input"]
                        )
                    ],
                    "usage": {"prompt_tokens": 1, "total_tokens": 1},
                },
            )
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_probe",
                                        "arguments": '{"ok": true}',
                                    },
                                }
                            ],
                        },
                    }
                ],
            },
        )

    def serve_qdrant(self, request: httpx.Request) -> httpx.Response:
        self.qdrant.append(request)
        if request.url.path.endswith("/exists"):
            result: dict[str, Any] = {"exists": self.collection_points is not None}
        elif request.url.path.endswith("/points/count"):
            result = {"count": self.collection_points}
        else:
            return httpx.Response(500)
        return httpx.Response(200, json={"result": result, "status": "ok", "time": 0})


@pytest.fixture
def upstreams(cli_env: pytest.MonkeyPatch) -> _Upstreams:
    fake = _Upstreams()
    real_openai = AsyncOpenAI
    real_qdrant = AsyncQdrantClient

    def openai_client(**kwargs: Any) -> AsyncOpenAI:
        transport = httpx2.MockTransport(fake.serve_openai)
        return real_openai(
            **kwargs, http_client=httpx2.AsyncClient(transport=transport)
        )

    def qdrant_client(**kwargs: Any) -> AsyncQdrantClient:
        return real_qdrant(
            **kwargs,
            check_compatibility=False,
            transport=httpx.MockTransport(fake.serve_qdrant),
        )

    # The chat check runs a real agent, against the mock transport below.
    cli_env.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    cli_env.setattr(agent_models, "AsyncOpenAI", openai_client)
    cli_env.setattr("openai.AsyncOpenAI", openai_client)
    cli_env.setattr(qdrant_module, "AsyncQdrantClient", qdrant_client)
    return fake


async def _records(factory: Factory) -> int:
    async with session_scope(factory) as session:
        return len((await session.scalars(select(VectorCollection))).all())


async def test_preflight_passes_and_writes_nothing(
    upstreams: _Upstreams,
    session_factory: Factory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    upstreams.collection_points = 0

    assert await _leadgen("preflight") == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [
        "host  llm: api.openai.com",
        "host  embedding: api.openai.com",
    ]
    assert [line.split()[:2] for line in lines[2:]] == [
        ["ok", "postgres:"],
        ["ok", "redis:"],
        ["ok", "embeddings:"],
        ["ok", "chat:"],
        ["ok", "qdrant:"],
    ]
    assert "provenance=unrecorded_empty" in lines[-1]
    assert "embedding_host=api.openai.com" in lines[4]
    assert {r.url.host for r in upstreams.openai} == {"api.openai.com"}
    embedding, alone, chat, *retry = (json.loads(r.content) for r in upstreams.openai)
    assert len(set(embedding["input"])) == 2
    assert alone["input"] == embedding["input"][1:]
    assert [r["max_completion_tokens"] for r in retry] == [64, 64]
    assert chat["max_completion_tokens"] == 64
    assert chat["tool_choice"] == "required"
    assert [t["function"]["name"] for t in chat["tools"]] == ["submit_probe"]
    assert chat["temperature"] == 0.0
    assert "reasoning_effort" not in chat
    assert all(r.method in {"GET", "POST"} for r in upstreams.qdrant)
    assert await _records(session_factory) == 0


async def test_preflight_with_a_reasoning_model(
    upstreams: _Upstreams,
    cli_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_env.setenv("LEADGEN_LLM__MODEL", "openai:o3-mini")
    cli_env.setenv("LEADGEN_LLM__TEMPERATURE", "null")
    cli_env.setenv("LEADGEN_LLM__REASONING_EFFORT", "low")
    get_settings.cache_clear()

    assert await _leadgen("preflight") == 0

    assert "not created yet" in capsys.readouterr().out
    chat = json.loads(upstreams.openai[-1].content)
    assert chat["max_completion_tokens"] == 6064
    assert chat["reasoning_effort"] == "low"
    assert "temperature" not in chat


async def test_preflight_reports_every_failure_without_secrets(
    upstreams: _Upstreams,
    session_factory: Factory,
    capsys: pytest.CaptureFixture[str],
) -> None:
    upstreams.embedding_status = 401
    upstreams.collection_points = 7

    assert await _leadgen("preflight", "--skip-chat") == 1

    output = capsys.readouterr()
    assert "FAIL  embeddings: " in output.out
    assert "skip  chat" in output.out
    assert "FAIL  qdrant: vector collection provenance mismatch" in output.out
    assert "(unadopted)" in output.out
    assert "ok    postgres" in output.out
    for secret in ("sk-embed-secret", "sk-llm-secret", "qdrant-secret"):
        assert secret not in output.out + output.err
    assert len(upstreams.openai) == 1
    assert await _records(session_factory) == 0


async def test_preflight_prints_only_the_host_of_custom_base_urls(
    upstreams: _Upstreams,
    cli_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_env.setenv(
        "LEADGEN_LLM__BASE_URL",
        "https://llm-user:llm-pass@llm.example.test:8443/private-llm/v1",
    )
    cli_env.setenv(
        "LEADGEN_EMBEDDING__BASE_URL",
        "https://emb-user:emb-pass@embed.example.test/private-embed/v1",
    )
    get_settings.cache_clear()

    assert await _leadgen("preflight") == 0

    output = capsys.readouterr()
    assert output.out.splitlines()[:2] == [
        "host  llm: llm.example.test",
        "host  embedding: embed.example.test",
    ]
    assert "embedding_host=embed.example.test" in output.out
    everything = output.out + output.err
    for hidden in ("-user", "-pass", "private-", "8443", "https://", "/v1"):
        assert hidden not in everything
