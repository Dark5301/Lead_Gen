from datetime import UTC, datetime
from typing import get_args

import pytest
from pydantic import HttpUrl, SecretStr, ValidationError
from taskiq import InMemoryBroker
from taskiq.cli.scheduler.run import is_cron_task_now

from leadgen.cli.commands import preflight
from leadgen.clients.probe import HostProbe
from leadgen.config import settings as settings_mod
from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PostgresConfig,
    QdrantConfig,
    RedisConfig,
    Settings,
    SweeperConfig,
    TavilyConfig,
    WorkerConfig,
)
from leadgen.services import discovery, research_loop, site_contacts
from leadgen.workers import names
from leadgen.workers.broker import register_tasks


def _base_settings(
    *,
    postgres: PostgresConfig | None = None,
    worker: WorkerConfig | None = None,
    sweeper: SweeperConfig | None = None,
) -> Settings:
    return Settings(
        _env_file=None,
        postgres=postgres
        or PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
            pool_size=10,
            max_overflow=10,
        ),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-test")),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"),
            api_key=SecretStr("qdrant-test"),
        ),
        worker=worker or WorkerConfig(),
        sweeper=sweeper or SweeperConfig(),
    )


def test_qualify_timeout_constant_matches_names() -> None:
    assert settings_mod._QUALIFY_TIMEOUT_S == names.QUALIFY_TIMEOUT_S


def test_pool_fit_validation() -> None:
    _base_settings(
        postgres=PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
            pool_size=10,
            max_overflow=10,
        ),
        worker=WorkerConfig(max_async_tasks=20),
    )

    with pytest.raises(ValidationError, match="max_async_tasks"):
        _base_settings(
            postgres=PostgresConfig(
                dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
                pool_size=10,
                max_overflow=10,
            ),
            worker=WorkerConfig(max_async_tasks=21),
        )


def test_stream_idle_timeout_validation() -> None:
    _base_settings(worker=WorkerConfig(stream_idle_timeout_s=2701))

    with pytest.raises(ValidationError, match="stream_idle_timeout_s"):
        _base_settings(worker=WorkerConfig(stream_idle_timeout_s=2700))


def test_sweeper_lease_validation() -> None:
    _base_settings(sweeper=SweeperConfig(enriching_stale_s=5400))

    with pytest.raises(ValidationError, match="enriching_stale_s"):
        _base_settings(sweeper=SweeperConfig(enriching_stale_s=5399))


def test_sweeper_config_bounds() -> None:
    with pytest.raises(ValidationError):
        SweeperConfig.model_validate({"interval_minutes": 3})

    with pytest.raises(ValidationError):
        SweeperConfig.model_validate({"unknown_field": 1})


# --- LG-013 U15: sweeper cadence ---

_INTERVALS = get_args(SweeperConfig.model_fields["interval_minutes"].annotation)


def _fire_minutes(cron: str) -> list[int]:
    base = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    return [
        minute
        for minute in range(60)
        if is_cron_task_now(
            cron_value=cron, now=base.replace(minute=minute), offset=None, last_run=None
        )
    ]


def test_every_allowed_interval_is_covered() -> None:
    assert _INTERVALS == (1, 2, 5, 10, 15, 30, 60)


@pytest.mark.parametrize("minutes", [1, 2, 5, 10, 15, 30])
def test_sweep_cron_steps_through_the_hour(minutes: int) -> None:
    cron = names.sweep_cron(minutes)

    assert cron == f"*/{minutes} * * * *"
    assert _fire_minutes(cron) == list(range(0, 60, minutes))


def test_sweep_cron_for_sixty_minutes_runs_once_an_hour_on_the_hour() -> None:
    cron = names.sweep_cron(60)

    assert cron == "0 * * * *"
    assert _fire_minutes(cron) == [0]


@pytest.mark.parametrize("minutes", _INTERVALS)
def test_register_tasks_wires_the_sweeper_cron(minutes: int) -> None:
    settings = _base_settings(sweeper=SweeperConfig(interval_minutes=minutes))
    broker = InMemoryBroker()

    register_tasks(broker, settings)

    task = broker.find_task(names.TASK_SWEEP)
    assert task is not None
    assert task.labels["schedule"] == [{"cron": names.sweep_cron(minutes)}]


# --- LG-018 B2: time for models that think for minutes ---


def test_the_time_limits() -> None:
    assert names.DISCOVER_TIMEOUT_S == 1200
    assert names.QUALIFY_TIMEOUT_S == 2700
    assert discovery.DISCOVERY_FILTER_TIMEOUT_S == 150.0
    assert discovery.DISCOVERY_FOLLOWUP_CUTOFF_S == 600.0
    assert discovery.DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S == 300.0
    assert site_contacts.SITE_PEOPLE_TIMEOUT_S == 180.0
    assert site_contacts.SITE_CONTACTS_TIMEOUT_S == 210.0
    assert preflight.CHECK_TIMEOUT_S == 120.0
    settings = _base_settings()
    assert settings.worker.stream_idle_timeout_s == 3600
    assert settings.sweeper.enriching_stale_s == 5400


def test_one_slow_company_fits_the_task_timeout() -> None:
    """Every call at its longest, with the longest request timeout allowed."""
    settings = _base_settings()
    margin = 5  # what the Tavily client adds to each of its timeouts
    research = (
        settings.pipeline.host_probe_timeout_s
        + settings.research.map_timeout_s
        + settings.research.extract_timeout_s
        + settings.tavily.timeout_s
        + 3 * margin
    )
    scoring = (1 + settings.llm.agent_retries) * 300

    longest = research + scoring + site_contacts.SITE_CONTACTS_TIMEOUT_S
    assert longest < names.QUALIFY_TIMEOUT_S


def test_one_company_with_the_research_agent_fits_the_task_timeout() -> None:
    """LG-020: every step of agent mode at its longest; see the plan's table."""
    settings = _base_settings()
    margin = 5
    # The site itself, www, the picked pages and the pages Map found.
    robots = 4 * HostProbe.ROBOTS_TIMEOUT_S
    first_pass = (
        settings.pipeline.host_probe_timeout_s
        + settings.research.map_timeout_s
        + settings.research.extract_timeout_s
        + 2 * margin
    )
    scoring = (1 + settings.llm.agent_retries) * 300

    longest = (
        robots
        + first_pass
        + research_loop.LOOP_TIMEOUT_S
        + scoring
        + site_contacts.SITE_CONTACTS_TIMEOUT_S
    )
    assert longest < names.QUALIFY_TIMEOUT_S


def test_the_steps_of_the_research_loop_fit_its_limit() -> None:
    settings = _base_settings()
    margin = 5
    # A move asks for every robots.txt at the same time, visits the company's own
    # pages at the same time, and then extracts.
    move = (
        HostProbe.ROBOTS_TIMEOUT_S
        + HostProbe.PAGE_TIMEOUT_S
        + max(settings.research.extract_timeout_s, settings.research.map_timeout_s)
        + margin
    )
    assert move < research_loop.MOVE_TIMEOUT_S
    assert settings.tavily.timeout_s + margin <= research_loop.MOVE_TIMEOUT_S + margin
    # Three turns in a row that all time out, with their pauses, still end inside it.
    failing = research_loop.MAX_FAILED_TURNS * research_loop.TURN_TIMEOUT_S
    assert failing + sum(research_loop.RETRY_PAUSES_S) < research_loop.LOOP_TIMEOUT_S
    # 20 agent requests, 20 checks and no more: 46 with scoring and contacts.
    assert (
        research_loop.MAX_TURNS * 2 * research_loop.REQUESTS_PER_RUN
        == research_loop.MAX_LOOP_REQUESTS
    )
    assert research_loop.RETRY_PAUSES_S == (20.0, 60.0)


def test_a_running_task_is_never_taken_for_a_stale_one() -> None:
    """Each attempt renews the row, so one attempt is what has to fit."""
    settings = _base_settings()

    longest = max(names.DISCOVER_TIMEOUT_S, names.QUALIFY_TIMEOUT_S)
    assert settings.worker.stream_idle_timeout_s > longest
    assert settings.sweeper.run_stale_s > names.DISCOVER_TIMEOUT_S
    assert settings.sweeper.enriching_stale_s >= 2 * names.QUALIFY_TIMEOUT_S
