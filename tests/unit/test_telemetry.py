from typing import Any
from unittest.mock import MagicMock

import pytest

from leadgen.config import telemetry as telemetry_mod
from leadgen.config.settings import Settings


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


def _fake_engine() -> MagicMock:
    engine = MagicMock()
    engine.sync_engine = MagicMock()
    return engine


@pytest.fixture
def fake_logfire(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock()
    monkeypatch.setattr(telemetry_mod, "logfire", fake)
    monkeypatch.setattr(telemetry_mod, "_configured", set())
    monkeypatch.setattr(telemetry_mod, "_instrumented_engines", set())
    return fake


def test_configure_sets_service_name_console_and_no_token(
    fake_logfire: MagicMock,
) -> None:
    settings = _settings()

    telemetry_mod.configure_telemetry(settings, process="api")

    fake_logfire.configure.assert_called_once()
    kwargs = fake_logfire.configure.call_args.kwargs
    assert kwargs["service_name"] == f"{settings.app.service_name}-api"
    assert kwargs["console"] is False
    assert kwargs["token"] is None
    assert kwargs["send_to_logfire"] == "if-token-present"
    assert kwargs["environment"] == "local"


def test_configure_passes_environment_and_send_flag(fake_logfire: MagicMock) -> None:
    settings = _settings(
        app={"environment": "staging"},
        telemetry={"send_to_logfire": False},
    )

    telemetry_mod.configure_telemetry(settings, process="api")

    kwargs = fake_logfire.configure.call_args.kwargs
    assert kwargs["environment"] == "staging"
    assert kwargs["send_to_logfire"] is False


def test_configure_passes_pii_scrubbing_patterns(fake_logfire: MagicMock) -> None:
    telemetry_mod.configure_telemetry(_settings(), process="api")

    scrubbing = fake_logfire.configure.call_args.kwargs["scrubbing"]
    assert scrubbing.extra_patterns == telemetry_mod.PII_SCRUB_PATTERNS
    assert set(telemetry_mod.PII_SCRUB_PATTERNS) == {
        "email",
        "full_name",
        "phone",
        "linkedin",
    }


def test_configure_passes_the_token_value(fake_logfire: MagicMock) -> None:
    settings = _settings(telemetry={"logfire_token": "lf-test-token"})

    telemetry_mod.configure_telemetry(settings, process="api")

    assert fake_logfire.configure.call_args.kwargs["token"] == "lf-test-token"


def test_configure_runs_once_per_process(fake_logfire: MagicMock) -> None:
    settings = _settings()

    telemetry_mod.configure_telemetry(settings, process="api")
    telemetry_mod.configure_telemetry(settings, process="api")
    assert fake_logfire.configure.call_count == 1

    telemetry_mod.configure_telemetry(settings, process="worker")
    assert fake_logfire.configure.call_count == 2

    service = settings.app.service_name
    used = [
        call.kwargs["service_name"] for call in fake_logfire.configure.call_args_list
    ]
    assert used == [f"{service}-api", f"{service}-worker"]


def test_configure_instruments_libraries(fake_logfire: MagicMock) -> None:
    telemetry_mod.configure_telemetry(_settings(), process="api")

    fake_logfire.instrument_pydantic_ai.assert_called_once_with(include_content=False)
    fake_logfire.instrument_openai.assert_not_called()
    fake_logfire.instrument_httpx.assert_called_once_with()
    fake_logfire.instrument_redis.assert_called_once_with()


def test_configure_passes_llm_content_flag(fake_logfire: MagicMock) -> None:
    settings = _settings(telemetry={"capture_llm_content": True})

    telemetry_mod.configure_telemetry(settings, process="api")

    fake_logfire.instrument_pydantic_ai.assert_called_once_with(include_content=True)
    fake_logfire.instrument_openai.assert_called_once_with()


def test_instrument_engine_runs_once_per_engine(fake_logfire: MagicMock) -> None:
    first = _fake_engine()
    second = _fake_engine()

    telemetry_mod.instrument_engine(first)
    telemetry_mod.instrument_engine(first)
    telemetry_mod.instrument_engine(second)

    assert fake_logfire.instrument_sqlalchemy.call_count == 2
    fake_logfire.instrument_sqlalchemy.assert_any_call(
        engine=first.sync_engine, skip_dep_check=True
    )
    fake_logfire.instrument_sqlalchemy.assert_any_call(
        engine=second.sync_engine, skip_dep_check=True
    )


def test_instrument_app_excludes_health_probes(fake_logfire: MagicMock) -> None:
    app = MagicMock()

    telemetry_mod.instrument_app(app)

    fake_logfire.instrument_fastapi.assert_called_once_with(
        app, excluded_urls="/healthz,/readyz"
    )


def test_cli_process_is_accepted_and_openai_stays_off(
    fake_logfire: MagicMock,
) -> None:
    settings = _settings()

    telemetry_mod.configure_telemetry(settings, process="cli")

    kwargs = fake_logfire.configure.call_args.kwargs
    assert kwargs["service_name"] == f"{settings.app.service_name}-cli"
    fake_logfire.instrument_openai.assert_not_called()
    # No arguments: request and response headers and bodies are not captured.
    assert fake_logfire.instrument_httpx.call_args.args == ()
    assert fake_logfire.instrument_httpx.call_args.kwargs == {}
