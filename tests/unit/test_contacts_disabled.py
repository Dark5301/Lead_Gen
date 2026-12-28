from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr
from sqlalchemy.ext.asyncio import create_async_engine

from leadgen.clients.contacts import hunter
from leadgen.config.settings import (
    ContactsConfig,
    EmbeddingConfig,
    LLMConfig,
    PostgresConfig,
    QdrantConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
)
from leadgen.services import deps as deps_module
from leadgen.services.deps import build_pipeline_deps, close_pipeline_deps


class _Closable:
    async def credits_left(self) -> int:
        return 0

    async def aclose(self) -> None:
        return None

    async def ensure_collection(self) -> None:
        return None


def _settings(contacts: ContactsConfig) -> Settings:
    return Settings(
        _env_file=None,
        postgres=PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
        ),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-test")),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"),
            api_key=SecretStr("qdrant-test"),
        ),
        contacts=contacts,
    )


@pytest.fixture
def fake_everything_else(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _accept_provenance(*_a: Any) -> None:
        return None

    def _engine(*_a: Any, **_k: Any) -> Any:
        return create_async_engine("postgresql+asyncpg://u:p@localhost/db")

    monkeypatch.setattr(deps_module, "warm_psl", lambda: None)
    monkeypatch.setattr(deps_module, "load_prompt", lambda *_a, **_k: "prompt")
    monkeypatch.setattr(deps_module, "build_engine", _engine)
    monkeypatch.setattr(deps_module, "build_redis_client", lambda *_a: _Closable())
    monkeypatch.setattr(deps_module, "verify_provenance", _accept_provenance)
    monkeypatch.setattr(deps_module, "build_tavily_client", lambda *_a: _Closable())
    monkeypatch.setattr(deps_module, "build_embedder", lambda *_a: _Closable())
    monkeypatch.setattr(deps_module, "build_vector_store", lambda *_a: _Closable())
    monkeypatch.setattr(deps_module, "build_chat_model", lambda *_a: object())
    monkeypatch.setattr(deps_module, "build_discovery_agent", lambda *_a: object())
    monkeypatch.setattr(deps_module, "build_qualification_agent", lambda *_a: object())
    monkeypatch.setattr(
        deps_module, "build_qualification_agent_v2", lambda *_a: object()
    )


@pytest.mark.usefixtures("fake_everything_else")
async def test_disabled_builds_no_contact_client_and_does_no_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbidden(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a contact client was built while contacts are disabled")

    monkeypatch.setattr(hunter.HunterContactClient, "__init__", _forbidden)

    pipeline = await build_pipeline_deps(_settings(ContactsConfig()))
    try:
        assert pipeline.contact_enricher is None
        assert pipeline.email_verifier is None
    finally:
        await close_pipeline_deps(pipeline)


@pytest.mark.usefixtures("fake_everything_else")
@pytest.mark.parametrize("verifier", ["hunter", "none"])
async def test_enabled_builds_the_clients(verifier: str) -> None:
    contacts = ContactsConfig(
        enabled=True,
        hunter_api_key=SecretStr("hunter-test-key"),
        verifier=verifier,
    )
    pipeline = await build_pipeline_deps(_settings(contacts))
    try:
        assert pipeline.contact_enricher is not None
        assert (pipeline.email_verifier is not None) is (verifier == "hunter")
    finally:
        await close_pipeline_deps(pipeline)
