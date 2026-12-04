"""LG-011 U1: settings, reasoning-model rules, "null" values and env files."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from leadgen.config.settings import (
    ApiConfig,
    BudgetConfig,
    ContactsConfig,
    LLMConfig,
    PipelineConfig,
    Settings,
    is_reasoning_model,
)

_REQUIRED_ENV = {
    "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:p@localhost:5432/leadgen",
    "LEADGEN_REDIS__URL": "redis://localhost:6379/0",
    "LEADGEN_TAVILY__API_KEY": "tvly-test",
    "LEADGEN_LLM__API_KEY": "sk-test",
    "LEADGEN_EMBEDDING__API_KEY": "sk-test",
    "LEADGEN_QDRANT__URL": "http://localhost:6333",
    "LEADGEN_QDRANT__API_KEY": "qdrant-test",
}


def _llm(**overrides: Any) -> LLMConfig:
    return LLMConfig(api_key=SecretStr("sk-test"), **overrides)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """The required variables only, in a folder without env files."""
    monkeypatch.chdir(tmp_path)
    for key, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)
    return monkeypatch


@pytest.mark.parametrize(
    "model",
    [
        "openai:o1",
        "openai:o3-mini",
        "openai:o4-mini",
        "openai:gpt-5",
        "openai:gpt-5-mini",
        "openai:gpt-5.1",
    ],
)
def test_reasoning_models_are_recognised(model: str) -> None:
    assert is_reasoning_model(model)


@pytest.mark.parametrize(
    "model",
    [
        "openai:gpt-4o-mini",
        "openai:gpt-4.1",
        "openai:gpt-5-chat-latest",
        "openai:omni-moderation-latest",
        "anthropic:o3",
        "o3",
    ],
)
def test_other_models_are_not_reasoning_models(model: str) -> None:
    assert not is_reasoning_model(model)


def test_reasoning_models_require_a_null_temperature() -> None:
    with pytest.raises(ValidationError, match="temperature must be null"):
        _llm(model="openai:o3-mini")

    cfg = _llm(model="openai:o3-mini", temperature=None, reasoning_effort="low")
    assert cfg.temperature is None
    assert cfg.reasoning_effort == "low"


def test_reasoning_effort_is_rejected_for_other_models() -> None:
    with pytest.raises(ValidationError, match="reasoning_effort"):
        _llm(reasoning_effort="high")


def test_other_models_may_omit_the_temperature() -> None:
    assert _llm(temperature=None).temperature is None
    assert _llm().temperature == 0.0


def test_budget_defaults_and_bounds() -> None:
    cfg = BudgetConfig()
    assert cfg.hunter_search_daily == 100
    assert cfg.hunter_verify_daily == 300
    assert cfg.tavily_daily is None
    assert cfg.llm_requests_daily is None

    for bad in (
        {"hunter_search_daily": -1},
        {"hunter_search_daily": 100_001},
        {"hunter_verify_daily": None},
        {"tavily_daily": 1_000_001},
        {"llm_requests_daily": -1},
        {"unknown": 1},
    ):
        with pytest.raises(ValidationError):
            BudgetConfig.model_validate(bad)


def test_contacts_retention_and_kick_limits() -> None:
    cfg = ContactsConfig()
    assert cfg.retention_days == 365
    assert cfg.max_pending_kicks == 5
    assert ContactsConfig(retention_days=None).retention_days is None
    for bad in ({"retention_days": 6}, {"retention_days": 3651}):
        with pytest.raises(ValidationError):
            ContactsConfig.model_validate(bad)
    for bad in ({"max_pending_kicks": 0}, {"max_pending_kicks": 21}):
        with pytest.raises(ValidationError):
            ContactsConfig.model_validate(bad)


def test_compliance_settings() -> None:
    cfg = PipelineConfig()
    assert cfg.exclude_domains == ()
    assert cfg.disqualifier_tokens == ()
    assert cfg.disqualifier_min_matches == 1

    cfg = PipelineConfig(
        exclude_domains=("acme.com",), disqualifier_tokens=("  no solicitation  ",)
    )
    assert cfg.disqualifier_tokens == ("no solicitation",)


@pytest.mark.parametrize(
    "values",
    [
        {"exclude_domains": ("https://acme.com",)},
        {"exclude_domains": ("ACME.com",)},
        {"disqualifier_tokens": ("x",)},
        {"disqualifier_tokens": ("y" * 41,)},
        {"disqualifier_tokens": ("Do-Not-Contact", "do not contact")},
        {"disqualifier_tokens": ("!!",)},
        {"disqualifier_min_matches": 0},
        {"disqualifier_min_matches": 11},
    ],
)
def test_invalid_compliance_settings(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PipelineConfig.model_validate(values)


def test_export_row_limit() -> None:
    assert ApiConfig().export_max_rows == 5000
    for bad in (99, 20_001):
        with pytest.raises(ValidationError):
            ApiConfig(export_max_rows=bad)


def test_the_word_null_unsets_optional_values(env: pytest.MonkeyPatch) -> None:
    env.setenv("LEADGEN_LLM__MODEL", "openai:o3-mini")
    env.setenv("LEADGEN_LLM__TEMPERATURE", "null")
    env.setenv("LEADGEN_BUDGET__TAVILY_DAILY", "null")
    env.setenv("LEADGEN_CONTACTS__RETENTION_DAYS", "null")

    settings = Settings()

    assert settings.llm.temperature is None
    assert settings.budget.tavily_daily is None
    assert settings.contacts.retention_days is None


def test_compliance_lists_are_read_from_the_environment(
    env: pytest.MonkeyPatch,
) -> None:
    env.setenv("LEADGEN_PIPELINE__EXCLUDE_DOMAINS", '["acme.com","example.org"]')
    env.setenv("LEADGEN_PIPELINE__DISQUALIFIER_TOKENS", '["do not contact"]')

    pipeline = Settings().pipeline

    assert pipeline.exclude_domains == ("acme.com", "example.org")
    assert pipeline.disqualifier_tokens == ("do not contact",)


def test_env_local_overrides_env(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert Settings.model_config["env_file"] == (".env", ".env.local")
    (tmp_path / ".env").write_text(
        "LEADGEN_QDRANT__COLLECTION_NAME=from_env\nLEADGEN_EMBEDDING__DIMENSION=256\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.local").write_text(
        "LEADGEN_QDRANT__COLLECTION_NAME=from_local\n", encoding="utf-8"
    )

    settings = Settings()

    assert settings.qdrant.collection_name == "from_local"
    assert settings.embedding.dimension == 256


@pytest.mark.parametrize("environment", ["production", "local"])
def test_a_null_api_key_is_allowed_only_outside_production(
    env: pytest.MonkeyPatch, environment: str
) -> None:
    env.setenv("LEADGEN_APP__ENVIRONMENT", environment)
    env.setenv("LEADGEN_TELEMETRY__LOGFIRE_TOKEN", "logfire-test")
    env.setenv("LEADGEN_API__API_KEY", "null")

    if environment == "production":
        with pytest.raises(ValidationError, match=r"api\.api_key is required"):
            Settings()
    else:
        assert Settings().api.api_key is None
