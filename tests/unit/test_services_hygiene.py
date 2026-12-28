import ast
from pathlib import Path

import pytest
from pydantic import HttpUrl, SecretStr, ValidationError
from pydantic_ai.models.test import TestModel

import leadgen.services as services_pkg
import leadgen.services.deps as deps_module
from leadgen.agents.deps import MAX_CONTEXT_CHARS
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import (
    AppConfig,
    EmbeddingConfig,
    LLMConfig,
    PipelineConfig,
    PostgresConfig,
    QdrantConfig,
    QualificationConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
    TelemetryConfig,
    WorkerConfig,
)
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import MAX_DISCOVERY_QUERIES, CompanyQualification
from leadgen.services.deps import build_pipeline_deps, close_pipeline_deps
from leadgen.services.enrichment import select_documents
from leadgen.services.indexing import build_index_text

assert services_pkg.__file__ is not None
SERVICES_DIR = Path(services_pkg.__file__).parent
SOURCES = {p.name: p.read_text() for p in SERVICES_DIR.rglob("*.py")}
FORBIDDEN_IMPORTS = ("leadgen.workers", "leadgen.api", "fastapi", "taskiq")


def _imported_modules(path: Path) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def _doc(name: str, text: str) -> SourceDocument:
    return SourceDocument(
        url=HttpUrl(f"https://example.com/{name}"),
        title=name,
        text=text,
        used_raw=False,
    )


def _make_settings() -> Settings:
    return Settings.model_construct(
        app=AppConfig(),
        postgres=PostgresConfig(dsn=SecretStr("postgresql+asyncpg://u:p@localhost/db")),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("test-tavily")),
        llm=LLMConfig(api_key=SecretStr("test-llm")),
        embedding=EmbeddingConfig(api_key=SecretStr("test-embed"), dimension=64),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"),
            api_key=SecretStr("test-qdrant"),
        ),
        qualification=QualificationConfig(prompt_version="v1"),
        worker=WorkerConfig(),
        telemetry=TelemetryConfig(),
        pipeline=PipelineConfig(),
    )


class _FakeEngine:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def dispose(self) -> None:
        self._events.append("engine")


class _FakeClient:
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail_close: bool = False,
        fail_ensure: bool = False,
    ) -> None:
        self._name = name
        self._events = events
        self._fail_close = fail_close
        self._fail_ensure = fail_ensure

    async def credits_left(self) -> int:
        return 0

    async def ensure_collection(self) -> None:
        if self._fail_ensure:
            raise UpstreamError(
                service="qdrant",
                retryable=True,
                status_code=503,
                error_type="Unavailable",
            )

    async def aclose(self) -> None:
        self._events.append(self._name)
        if self._fail_close:
            raise RuntimeError("close boom")


async def _accept_provenance(*_args: object) -> None:
    return None


def test_no_future_annotations() -> None:
    for name, text in SOURCES.items():
        assert "from __future__ import annotations" not in text, name


def test_no_secret_unwrapping_in_services() -> None:
    for name, text in SOURCES.items():
        assert "get_secret_value" not in text, name


def test_services_import_no_forbidden_layers() -> None:
    for path in SERVICES_DIR.rglob("*.py"):
        for module in _imported_modules(path):
            forbidden = any(
                module == prefix or module.startswith(f"{prefix}.")
                for prefix in FORBIDDEN_IMPORTS
            )
            assert not forbidden, f"{path.name}: {module}"


def test_pipeline_discovery_max_queries_matches_schema_limit() -> None:
    cfg = PipelineConfig(discovery_max_queries=MAX_DISCOVERY_QUERIES)
    assert cfg.discovery_max_queries == MAX_DISCOVERY_QUERIES
    with pytest.raises(ValidationError):
        PipelineConfig(discovery_max_queries=MAX_DISCOVERY_QUERIES + 1)


def test_select_documents_respects_max_documents_and_order() -> None:
    docs = [_doc("a", "first"), _doc("b", "second"), _doc("c", "third")]
    assert select_documents(docs, max_documents=2) == [docs[0], docs[1]]
    assert select_documents(docs, max_documents=0) == []
    assert select_documents([], max_documents=5) == []


def test_select_documents_skips_oversized_and_continues() -> None:
    small_1 = _doc("s1", "hello")
    oversized = _doc("big", "x" * MAX_CONTEXT_CHARS)
    small_2 = _doc("s2", "world")
    assert select_documents([small_1, oversized, small_2], max_documents=3) == [
        small_1,
        small_2,
    ]


def test_build_index_text_with_pain_points() -> None:
    q = CompanyQualification(
        company_name="Acme",
        estimated_tech_maturity="Modern",
        ai_readiness_score=8,
        needs_automation=True,
        pain_points_detected=["Manual billing", "Slow intake"],
        source_quotes=["We process invoices by hand."],
        personalized_pitch_angle="Automate intake",
        reasoning="Clear automation fit.",
    )
    assert build_index_text("acme.com", q) == (
        "Acme (acme.com)\n"
        "Tech maturity: Modern. AI readiness: 8/10.\n"
        "Pain points: Manual billing; Slow intake\n"
        "Pitch: Automate intake"
    )


def test_build_index_text_without_pain_points() -> None:
    q = CompanyQualification(
        company_name="Beta",
        estimated_tech_maturity="AI-Native",
        ai_readiness_score=4,
        needs_automation=False,
        pain_points_detected=[],
        source_quotes=["Fully automated internal stack."],
        personalized_pitch_angle="Skip pitch",
        reasoning="Already automated.",
    )
    assert build_index_text("beta.com", q) == (
        "Beta (beta.com)\n"
        "Tech maturity: AI-Native. AI readiness: 4/10.\n"
        "Pain points: none stated\n"
        "Pitch: Skip pitch"
    )


async def test_build_pipeline_deps_unwinds_on_failed_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    fake_engine = _FakeEngine(events)
    fake_search = _FakeClient("search_client", events)
    fake_embedder = _FakeClient("embedder", events)
    fake_store = _FakeClient("vector_store", events, fail_ensure=True)

    monkeypatch.setattr(
        deps_module,
        "build_engine",
        lambda _cfg, *, application_name: fake_engine,
    )
    monkeypatch.setattr(
        deps_module,
        "build_session_factory",
        lambda _eng: "fake-session-factory",
    )
    monkeypatch.setattr(
        deps_module,
        "build_redis_client",
        lambda _cfg: _FakeClient("redis", events),
    )
    monkeypatch.setattr(deps_module, "verify_provenance", _accept_provenance)
    monkeypatch.setattr(deps_module, "build_tavily_client", lambda _cfg: fake_search)
    monkeypatch.setattr(deps_module, "build_embedder", lambda _cfg: fake_embedder)
    monkeypatch.setattr(
        deps_module, "build_vector_store", lambda _cfg, _dim: fake_store
    )

    with pytest.raises(UpstreamError, match="qdrant upstream error"):
        await build_pipeline_deps(_make_settings())

    assert events == ["vector_store", "embedder", "search_client", "redis", "engine"]


async def test_close_pipeline_deps_isolates_close_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    fake_engine = _FakeEngine(events)
    fake_search = _FakeClient("search_client", events)
    fake_embedder = _FakeClient("embedder", events, fail_close=True)
    fake_store = _FakeClient("vector_store", events)

    monkeypatch.setattr(
        deps_module,
        "build_engine",
        lambda _cfg, *, application_name: fake_engine,
    )
    monkeypatch.setattr(
        deps_module,
        "build_session_factory",
        lambda _eng: "fake-session-factory",
    )
    monkeypatch.setattr(
        deps_module,
        "build_redis_client",
        lambda _cfg: _FakeClient("redis", events),
    )
    monkeypatch.setattr(deps_module, "verify_provenance", _accept_provenance)
    monkeypatch.setattr(deps_module, "build_tavily_client", lambda _cfg: fake_search)
    monkeypatch.setattr(deps_module, "build_embedder", lambda _cfg: fake_embedder)
    monkeypatch.setattr(
        deps_module, "build_vector_store", lambda _cfg, _dim: fake_store
    )
    monkeypatch.setattr(deps_module, "build_chat_model", lambda _cfg: TestModel())

    deps = await build_pipeline_deps(_make_settings())
    await close_pipeline_deps(deps)

    assert events == ["vector_store", "embedder", "search_client", "redis", "engine"]
