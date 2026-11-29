from typing import Any

import pytest
from pydantic import ValidationError

from leadgen.config.settings import ApiConfig, Settings

_LONG_KEY = "k" * 32
_PRODUCTION: dict[str, Any] = {"environment": "production"}


def _settings(**overrides: Any) -> Settings:
    data: dict[str, Any] = {
        "postgres": {"dsn": "postgresql+asyncpg://user:pass@localhost:5432/leadgen"},
        "redis": {"url": "redis://localhost:6379/0"},
        "tavily": {"api_key": "tvly-test"},
        "llm": {"api_key": "sk-test"},
        "embedding": {"api_key": "sk-test"},
        "qdrant": {"url": "http://localhost:6333", "api_key": "qdrant-test"},
    }
    data.update(overrides)
    return Settings(_env_file=None, **data)


def test_api_defaults() -> None:
    settings = _settings()

    assert settings.api.api_key is None
    assert settings.api.max_body_bytes == 1_048_576
    assert settings.api.ready_timeout_s == 2.0
    assert settings.telemetry.capture_llm_content is False


def test_production_requires_api_key() -> None:
    with pytest.raises(ValidationError, match=r"api\.api_key is required"):
        _settings(
            app=_PRODUCTION,
            telemetry={"logfire_token": "lf-test-token"},
        )


def test_production_accepts_api_key() -> None:
    settings = _settings(
        app=_PRODUCTION,
        api={"api_key": _LONG_KEY},
        telemetry={"logfire_token": "lf-test-token"},
    )

    assert settings.api.api_key is not None
    assert settings.api.api_key.get_secret_value() == _LONG_KEY


def test_production_rejects_llm_content_capture() -> None:
    with pytest.raises(ValidationError, match="capture_llm_content"):
        _settings(
            app=_PRODUCTION,
            api={"api_key": _LONG_KEY},
            telemetry={"logfire_token": "lf-test-token", "capture_llm_content": True},
        )


def test_llm_content_capture_allowed_outside_production() -> None:
    settings = _settings(telemetry={"capture_llm_content": True})

    assert settings.telemetry.capture_llm_content is True


def test_api_config_accepts_boundary_values() -> None:
    low = ApiConfig.model_validate(
        {"api_key": _LONG_KEY, "max_body_bytes": 1024, "ready_timeout_s": 0.5}
    )
    high = ApiConfig.model_validate(
        {"max_body_bytes": 10_485_760, "ready_timeout_s": 10.0}
    )

    assert low.max_body_bytes == 1024
    assert low.ready_timeout_s == 0.5
    assert high.max_body_bytes == 10_485_760
    assert high.ready_timeout_s == 10.0


@pytest.mark.parametrize(
    "data",
    [
        {"api_key": "short"},
        {"max_body_bytes": 1023},
        {"max_body_bytes": 10_485_761},
        {"ready_timeout_s": 0.4},
        {"ready_timeout_s": 10.1},
        {"unknown_field": 1},
    ],
)
def test_api_config_rejects_bad_values(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ApiConfig.model_validate(data)


def test_api_config_errors_do_not_echo_the_key() -> None:
    with pytest.raises(ValidationError) as excinfo:
        ApiConfig.model_validate({"api_key": "too-short-secret"})

    assert "too-short-secret" not in str(excinfo.value)


def test_api_settings_load_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {
        "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://user:pass@localhost:5432/db",
        "LEADGEN_REDIS__URL": "redis://localhost:6379/0",
        "LEADGEN_TAVILY__API_KEY": "tvly-test",
        "LEADGEN_LLM__API_KEY": "sk-test",
        "LEADGEN_EMBEDDING__API_KEY": "sk-test",
        "LEADGEN_QDRANT__URL": "http://localhost:6333",
        "LEADGEN_QDRANT__API_KEY": "qdrant-test",
        "LEADGEN_API__API_KEY": _LONG_KEY,
        "LEADGEN_API__MAX_BODY_BYTES": "2048",
        "LEADGEN_TELEMETRY__CAPTURE_LLM_CONTENT": "true",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    settings = Settings(_env_file=None)

    assert settings.api.api_key is not None
    assert settings.api.api_key.get_secret_value() == _LONG_KEY
    assert settings.api.max_body_bytes == 2048
    assert settings.telemetry.capture_llm_content is True
