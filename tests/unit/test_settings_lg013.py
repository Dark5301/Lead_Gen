"""LG-013 U13: DSN guard, new worker/sweeper/pipeline settings, prompt version,
Hunter credit cap and the embedding host."""

import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr, ValidationError

from leadgen.config.settings import (
    OPENAI_DEFAULT_HOST,
    BudgetConfig,
    EmbeddingConfig,
    PipelineConfig,
    PostgresConfig,
    QualificationConfig,
    RedisConfig,
    Settings,
    SweeperConfig,
    WorkerConfig,
    check_asyncpg_dsn,
    embedding_host,
)

_ROOT = Path(__file__).resolve().parents[2]
_FIXED_MESSAGE = (
    "dsn must not contain sslmode or channel_binding; asyncpg takes ?ssl=require"
)
_PASSWORD = "p4ss-w0rd-never-echoed"
_USER = "neon_owner"
_HOST = "ep-quiet-tree-123456.ap-southeast-1.aws.neon.tech"
_BASE = f"postgresql+asyncpg://{_USER}:{_PASSWORD}@{_HOST}/leadgen"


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


def _embedding(base_url: str | None = None) -> EmbeddingConfig:
    data: dict[str, Any] = {"api_key": "sk-test", "base_url": base_url}
    return EmbeddingConfig.model_validate(data)


def _assert_no_dsn_fragment(text: str) -> None:
    for fragment in (_PASSWORD, _USER, _HOST):
        assert fragment not in text


# --------------------------------------------------------------------- DSN guard

_LIBPQ_QUERIES = [
    "sslmode=require",
    "SSLMODE=require",
    "SslMode=verify-full",
    "channel_binding=require",
    "Channel_Binding=require",
    "ssl=require&sslmode=require",
    "application_name=x&channel_binding=prefer",
    "sslmode=",
    "ssl%6Dode=require",
]


@pytest.mark.parametrize("query", _LIBPQ_QUERIES)
def test_check_asyncpg_dsn_rejects_libpq_only_keys(query: str) -> None:
    with pytest.raises(ValueError) as caught:  # noqa: PT011
        check_asyncpg_dsn(f"{_BASE}?{query}")

    assert str(caught.value) == _FIXED_MESSAGE
    _assert_no_dsn_fragment(str(caught.value))


@pytest.mark.parametrize(
    "query",
    ["", "ssl=require", "ssl=require&application_name=leadgen", "sslmodes=1"],
)
def test_check_asyncpg_dsn_accepts_asyncpg_queries(query: str) -> None:
    check_asyncpg_dsn(f"{_BASE}?{query}" if query else _BASE)


@pytest.mark.parametrize("query", _LIBPQ_QUERIES)
def test_postgres_config_rejects_libpq_only_keys_without_echoing_the_dsn(
    query: str,
) -> None:
    with pytest.raises(ValidationError) as caught:
        PostgresConfig(dsn=SecretStr(f"{_BASE}?{query}"))

    assert _FIXED_MESSAGE in str(caught.value)
    _assert_no_dsn_fragment(str(caught.value))
    _assert_no_dsn_fragment(repr(caught.value))


def test_settings_rejects_libpq_only_keys_without_echoing_the_dsn() -> None:
    with pytest.raises(ValidationError) as caught:
        _settings(postgres={"dsn": f"{_BASE}?sslmode=require"})

    assert _FIXED_MESSAGE in str(caught.value)
    _assert_no_dsn_fragment(str(caught.value))


def test_postgres_config_accepts_ssl_require() -> None:
    cfg = PostgresConfig(dsn=SecretStr(f"{_BASE}?ssl=require"))

    assert cfg.dsn.get_secret_value().endswith("?ssl=require")
    _assert_no_dsn_fragment(repr(cfg))


_NFKC_DSN = "postgresql+asyncpg://user:pa℀ss@db-host.example.com/leadgen"


def test_a_url_urlsplit_cannot_parse_never_leaks_its_netloc() -> None:
    """urlsplit puts the whole netloc, password included, in its own message."""
    with pytest.raises(ValueError, match="not a valid URL") as caught:
        check_asyncpg_dsn(_NFKC_DSN)
    assert "pa℀ss" not in str(caught.value)

    with pytest.raises(ValidationError) as validation:
        PostgresConfig(dsn=SecretStr(_NFKC_DSN))
    assert "postgresql+asyncpg:// URL with a host" in str(validation.value)
    assert "pa℀ss" not in str(validation.value)
    assert "db-host" not in str(validation.value)


def test_the_scheme_and_host_rules_are_unchanged() -> None:
    for dsn in ("postgresql://u:p@h/db", "postgresql+asyncpg:///db", "mysql://u@h/d"):
        with pytest.raises(ValidationError, match=r"postgresql\+asyncpg:// URL"):
            PostgresConfig(dsn=SecretStr(dsn))


def _env_py() -> ast.Module:
    return ast.parse((_ROOT / "migrations" / "env.py").read_text(encoding="utf-8"))


def test_migrations_env_runs_the_guard_before_escaping_the_url() -> None:
    tree = _env_py()
    guard_lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "check_asyncpg_dsn"
    ]
    escape_lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "replace"
        and [a.value for a in node.args if isinstance(a, ast.Constant)] == ["%", "%%"]
    ]
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "leadgen.config.settings"
        and any(alias.name == "check_asyncpg_dsn" for alias in node.names)
    ]

    assert len(imports) == 1
    assert len(guard_lines) == 1
    assert len(escape_lines) == 1
    assert guard_lines[0] < escape_lines[0]


def test_alembic_refuses_a_libpq_dsn_and_prints_no_credentials() -> None:
    env = {**os.environ, "ALEMBIC_DATABASE_URL": f"{_BASE}?sslmode=require"}

    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "alembic", "-c", str(_ROOT / "alembic.ini"), "current"],
        capture_output=True,
        text=True,
        env=env,
        cwd=_ROOT,
        timeout=120,
        check=False,
    )

    assert proc.returncode != 0
    assert "RuntimeError" in proc.stderr
    assert _FIXED_MESSAGE in proc.stderr
    _assert_no_dsn_fragment(proc.stdout + proc.stderr)


# ------------------------------------------------------------ worker settings


@pytest.mark.parametrize(
    ("field", "default", "low", "high"),
    [
        ("xread_block_ms", 10000, 1000, 30000),
        ("stream_maxlen", 10000, 1000, 1_000_000),
        ("heartbeat_interval_s", 60, 10, 60),
        ("heartbeat_max_failures", 5, 1, 20),
    ],
)
def test_worker_config_new_fields_have_the_specified_ranges(
    field: str, default: int, low: int, high: int
) -> None:
    assert getattr(WorkerConfig(), field) == default
    assert getattr(WorkerConfig.model_validate({field: low}), field) == low
    assert getattr(WorkerConfig.model_validate({field: high}), field) == high
    for outside in (low - 1, high + 1):
        with pytest.raises(ValidationError):
            WorkerConfig.model_validate({field: outside})


def test_sweeper_interval_accepts_sixty_minutes_only_as_the_new_value() -> None:
    assert SweeperConfig().interval_minutes == 5
    for minutes in (1, 2, 5, 10, 15, 30, 60):
        assert SweeperConfig.model_validate({"interval_minutes": minutes})
    for minutes in (0, 3, 45, 61, 120):
        with pytest.raises(ValidationError):
            SweeperConfig.model_validate({"interval_minutes": minutes})


def test_pipeline_host_probe_defaults_and_range() -> None:
    cfg = PipelineConfig()

    assert cfg.host_probe is True
    assert cfg.host_probe_timeout_s == 20.0
    assert PipelineConfig(host_probe=False).host_probe is False
    for seconds in (5.0, 60.0):
        assert PipelineConfig(host_probe_timeout_s=seconds).host_probe_timeout_s == (
            seconds
        )
    for seconds in (4.9, 60.1):
        with pytest.raises(ValidationError):
            PipelineConfig(host_probe_timeout_s=seconds)


def test_redis_result_ttl_is_kept_but_marked_deprecated() -> None:
    cfg = RedisConfig(url=SecretStr("redis://localhost:6379/0"))

    assert cfg.result_ttl_s == 86400
    assert RedisConfig.model_fields["result_ttl_s"].description == (
        "deprecated since LG-013; ignored (no result backend)"
    )


def test_budget_descriptions_name_credits_and_verifications() -> None:
    assert BudgetConfig.model_fields["hunter_search_daily"].description == (
        "Hunter credits per UTC day "
        "(1 credit per 1-10 emails returned by a domain search)"
    )
    assert BudgetConfig.model_fields["hunter_verify_daily"].description == (
        "Hunter verifications per UTC day (0.5 credit each)"
    )
    assert BudgetConfig().hunter_search_daily == 100
    assert BudgetConfig().hunter_verify_daily == 300


# -------------------------------------------------------------- prompt version


def test_prompt_version_defaults_to_v3() -> None:
    assert QualificationConfig().prompt_version == "v3"
    assert _settings().qualification.prompt_version == "v3"


@pytest.mark.parametrize("version", ["v1", "v2", "v3", "v4", "v5"])
def test_prompt_version_accepts_the_shipped_versions(version: str) -> None:
    cfg = QualificationConfig.model_validate({"prompt_version": version})

    assert cfg.prompt_version == version


@pytest.mark.parametrize("version", ["v6", "v0", "1", "V2", "v1.2", "", "latest"])
def test_prompt_version_rejects_everything_else(version: str) -> None:
    with pytest.raises(ValidationError):
        QualificationConfig.model_validate({"prompt_version": version})


def test_min_source_quotes_description_covers_both_versions() -> None:
    assert QualificationConfig.model_fields["min_source_quotes"].description == (
        "v1: minimum verbatim quotes; "
        "v2 and later: minimum first-party quotes for QUALIFIED"
    )


# ------------------------------------------------------------ Hunter credit cap

# 25 candidates can cost 3 credits in one search (LG-014, A1).
_CONTACTS: dict[str, Any] = {
    "enabled": True,
    "hunter_api_key": "hk-test",
    "candidate_limit": 25,
}


@pytest.mark.parametrize("daily", [1, 2])
def test_enabled_contacts_reject_a_cap_below_one_search(daily: int) -> None:
    with pytest.raises(
        ValidationError,
        match=r"hunter_search_daily must be 0 or >= ceil\(contacts\.candidate_limit",
    ):
        _settings(contacts=_CONTACTS, budget={"hunter_search_daily": daily})


@pytest.mark.parametrize("daily", [0, 3, 4, 100])
def test_enabled_contacts_accept_zero_or_a_cap_that_fits_one_search(
    daily: int,
) -> None:
    settings = _settings(contacts=_CONTACTS, budget={"hunter_search_daily": daily})

    assert settings.budget.hunter_search_daily == daily


def test_the_credit_cap_only_applies_when_contacts_are_enabled() -> None:
    settings = _settings(
        contacts={"enabled": False, "candidate_limit": 25},
        budget={"hunter_search_daily": 2},
    )

    assert settings.budget.hunter_search_daily == 2


# ---------------------------------------------------------------- embedding host


def test_embedding_host_defaults_to_openai_when_base_url_is_null() -> None:
    assert OPENAI_DEFAULT_HOST == "api.openai.com"
    assert embedding_host(_embedding()) == "api.openai.com"


def test_embedding_host_is_lowercase_and_has_no_port() -> None:
    cfg = EmbeddingConfig(
        api_key=SecretStr("sk-test"),
        base_url=HttpUrl("https://Proxy.Example.COM:8443/v1"),
    )

    assert embedding_host(cfg) == "proxy.example.com"


def test_embedding_host_drops_credentials_scheme_and_path() -> None:
    host = embedding_host(_embedding("https://user:pw@gw.example.com/openai/v1?x=1"))

    assert host == "gw.example.com"


def test_embedding_host_of_an_idn_is_its_punycode_form() -> None:
    assert embedding_host(_embedding("https://bücher.de/v1")) == "xn--bcher-kva.de"


def test_embedding_host_accepts_an_ipv4_literal() -> None:
    assert embedding_host(_embedding("http://127.0.0.1:8080/v1")) == "127.0.0.1"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://[::1]:8080/v1",
        "https://my_proxy.example.com/v1",
        "https://" + ("a" * 60 + ".") * 4 + "a" * 10 + "/v1",
    ],
    ids=["ipv6-literal", "underscore", "over-253-characters"],
)
def test_embedding_base_url_rejects_hosts_the_provenance_check_cannot_store(
    base_url: str,
) -> None:
    with pytest.raises(ValidationError, match="DNS name or IPv4 address"):
        _embedding(base_url)


def test_embedding_base_url_accepts_a_253_character_host() -> None:
    host = ("a" * 60 + ".") * 4 + "a" * 9

    assert len(host) == 253
    assert embedding_host(_embedding(f"https://{host}/v1")) == host


def test_settings_rejects_an_embedding_host_that_cannot_be_recorded() -> None:
    with pytest.raises(ValidationError, match="DNS name or IPv4 address"):
        _settings(embedding={"api_key": "sk-test", "base_url": "http://[::1]:8080"})
