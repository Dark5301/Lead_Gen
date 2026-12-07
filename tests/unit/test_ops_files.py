"""LG-011 U11: environment examples, compose wiring, ignores and the runbook."""

import re
import tomllib
from pathlib import Path

import pytest

from leadgen.config.settings import Settings

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
_ASSIGNMENT = re.compile(r"^(?:# )?([A-Z][A-Z0-9_]*)=", re.MULTILINE)


def _read(name: str) -> str:
    return (_ROOT / name).read_text(encoding="utf-8")


def _service(name: str) -> str:
    lines = _COMPOSE.splitlines()
    start = lines.index(f"  {name}:", lines.index("services:"))
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    return "\n".join(block)


def test_env_example_holds_only_application_keys() -> None:
    keys = _ASSIGNMENT.findall(_read(".env.example"))

    assert keys
    assert [key for key in keys if not key.startswith("LEADGEN_")] == []


def test_env_example_is_a_valid_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(_env_file=_ROOT / ".env.example")

    assert settings.contacts.enabled is False


def test_compose_env_example_holds_the_database_keys() -> None:
    text = _read("compose.env.example")

    assert set(_ASSIGNMENT.findall(text)) == {
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "ALEMBIC_DATABASE_URL",
    }


def test_postgres_reads_compose_env() -> None:
    postgres = _service("postgres")

    assert (
        "env_file:\n"
        "      - path: ${INFRA_ENV_FILE:-compose.env}\n"
        "        required: true"
    ) in postgres
    assert "environment:" not in postgres
    assert "${POSTGRES_" not in postgres.replace("$${POSTGRES_", "")


def test_migrate_reads_both_env_files() -> None:
    block = _service("migrate")

    assert (
        "env_file:\n"
        "      - path: ${APP_ENV_FILE:-.env}\n"
        "        required: true\n"
        "      - path: ${INFRA_ENV_FILE:-compose.env}\n"
        "        required: true"
    ) in block


@pytest.mark.parametrize("name", ["api", "worker", "scheduler"])
def test_application_services_do_not_read_database_container_keys(name: str) -> None:
    assert "INFRA_ENV_FILE" not in _service(name)
    assert "compose.env" not in _service(name)


@pytest.mark.parametrize("name", [".gitignore", ".dockerignore"])
def test_local_secret_files_are_ignored(name: str) -> None:
    lines = _read(name).splitlines()

    assert "compose.env" in lines
    assert ".env.local" in lines
    assert "eval-report*.json" in lines


def test_cli_entry_point_is_declared() -> None:
    project = tomllib.loads(_read("pyproject.toml"))["project"]

    assert project["scripts"] == {"leadgen": "leadgen.cli:main"}
    assert any(
        dep.startswith("opentelemetry-instrumentation>=")
        for dep in project["dependencies"]
    )


def test_cutover_runbook_covers_every_step() -> None:
    text = _read("docs/runbooks/openai_cutover.md")

    for step in range(9):
        assert f"## {step}. " in text, step
    for needle in (
        "leadgen index adopt",
        "docker compose stop worker scheduler",
        "leadgen preflight",
        "leadgen index reindex --target qualified_leads_te3s_1536",
        "docker compose up -d",
        "leadgen index drop",
        "7 days",
    ):
        assert needle in text, needle
