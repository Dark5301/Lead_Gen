"""LG-013 U33: managed-cloud compose wiring (profiles, restart, env files, health)."""

import re
from pathlib import Path

import pytest

from leadgen.config.settings import check_asyncpg_dsn
from leadgen.workers.names import HEARTBEAT_PATH

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
_ASSIGNMENT = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$", re.MULTILINE)
_INFRA = ("postgres", "redis", "qdrant")
_APP = ("api", "worker", "scheduler", "ui")


def _service(name: str) -> str:
    lines = _COMPOSE.splitlines()
    start = lines.index(f"  {name}:", lines.index("services:"))
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    return "\n".join(block)


@pytest.mark.parametrize("name", _INFRA)
def test_infrastructure_services_sit_behind_the_local_infra_profile(name: str) -> None:
    assert 'profiles: ["local-infra"]' in _service(name)


@pytest.mark.parametrize("name", ["migrate", *_APP])
def test_application_services_are_not_profiled(name: str) -> None:
    assert "profiles:" not in _service(name)


@pytest.mark.parametrize("name", [*_INFRA, *_APP])
def test_long_running_services_restart_unless_stopped(name: str) -> None:
    assert "restart: unless-stopped" in _service(name)


def test_migrate_is_a_one_shot_job() -> None:
    assert 'restart: "no"' in _service("migrate")


def test_shared_app_dependencies_make_redis_and_qdrant_optional() -> None:
    block = _COMPOSE[_COMPOSE.index("x-app-depends:") : _COMPOSE.index("services:")]

    assert re.search(
        r"redis:\s*\n\s+condition: service_\w+\s*\n\s+required: false", block
    )
    assert re.search(
        r"qdrant:\s*\n\s+condition: service_healthy\s*\n\s+required: false", block
    )


def test_migrate_makes_postgres_optional() -> None:
    block = _service("migrate")

    assert re.search(
        r"postgres:\s*\n\s+condition: service_healthy\s*\n\s+required: false", block
    )


def test_env_files_are_selected_by_unprefixed_variables() -> None:
    for variable in ("APP_ENV_FILE", "INFRA_ENV_FILE", "UI_ENV_FILE"):
        assert f"${{{variable}:-" in _COMPOSE
        assert f"LEADGEN_{variable}" not in _COMPOSE


def test_every_env_file_entry_is_required() -> None:
    paths = re.findall(r"- path: (\S+)\n\s+required: (\w+)", _COMPOSE)

    assert len(paths) >= 4
    assert {required for _, required in paths} == {"true"}


def test_api_health_check_uses_the_static_liveness_route() -> None:
    block = _service("api")

    assert "/healthz" in block
    assert "interval: 30s" in block


def test_worker_health_check_reads_the_heartbeat_file() -> None:
    block = _service("worker")

    assert str(HEARTBEAT_PATH) in block
    assert (
        "3*float(os.environ.get('LEADGEN_WORKER__HEARTBEAT_INTERVAL_S','60'))" in block
    )
    assert "start_period: 90s" in block
    assert "retries: 3" in block


def test_qdrant_health_check_uses_bash_and_readyz() -> None:
    block = _service("qdrant")

    assert "bash" in block
    assert "/readyz" in block
    assert "/dev/tcp/" in block


def test_scheduler_waits_for_migrations() -> None:
    assert "migrate" in _service("scheduler")


def test_compose_env_example_ships_a_valid_managed_url_by_default() -> None:
    text = (_ROOT / "compose.env.example").read_text(encoding="utf-8")
    active = {key: value for key, value in _ASSIGNMENT.findall(text)}

    assert set(active) >= {"ALEMBIC_DATABASE_URL"}
    check_asyncpg_dsn(active["ALEMBIC_DATABASE_URL"])
    assert "ssl=require" in active["ALEMBIC_DATABASE_URL"]


@pytest.mark.parametrize("name", [".env.example", "compose.env.example"])
def test_examples_never_define_the_env_file_selectors(name: str) -> None:
    text = (_ROOT / name).read_text(encoding="utf-8")

    assert not re.search(r"^(?:# )?(?:APP|INFRA|UI)_ENV_FILE=", text, re.MULTILINE)
