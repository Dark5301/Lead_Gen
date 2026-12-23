"""LG-011 U11: environment examples, compose wiring, ignores and the runbook."""

import re
import subprocess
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


def test_the_gemini_block_of_env_example_is_a_valid_configuration(
    tmp_path: Path,
) -> None:
    text = _read(".env.example")
    start = text.index("# LEADGEN_LLM__MODEL=openai:gemini-helium\n")
    block = text[start : text.index("# LEADGEN_EMBEDDING__MODEL", start)]
    env = tmp_path / "gemini.env"
    env.write_text(text + "\n" + block.replace("# LEADGEN", "LEADGEN"))

    llm = Settings(_env_file=env).llm

    assert llm.model == "openai:gemini-helium"
    assert llm.reasoning_effort == "high"
    assert llm.request_timeout_s == 300
    assert llm.max_concurrency == 10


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


def test_gemini_runbook_covers_every_step() -> None:
    text = _read("docs/runbooks/gemini_cutover.md")

    for step in range(1, 6):
        assert f"## {step}. " in text, step
    for needle in (
        "grep -ciE 'stream_idle_timeout_s|enriching_stale_s|run_stale_s' "
        "~/Lead_Gen/.env",
        "docker compose -p lead_gen up -d api worker scheduler",
        "leadgen preflight --only chat",
        "leadgen index reindex --target leads_gemini_embedding_2_1536 --yes",
        "LEADGEN_QDRANT__COLLECTION_NAME=leads_gemini_embedding_2_1536",
        "bash scripts/deploy.sh --rollback",
    ):
        assert needle in text, needle
    # It would keep the old environment.
    assert "docker compose -p lead_gen restart" not in text


def test_the_check_before_deploying_finds_json_and_prints_a_count(
    tmp_path: Path,
) -> None:
    env = tmp_path / ".env"
    command = ["grep", "-ciE", "stream_idle_timeout_s|enriching_stale_s|run_stale_s"]
    assert " ".join([*command[:2], f"'{command[2]}'"]) in _read(
        "docs/runbooks/gemini_cutover.md"
    )

    def count(text: str) -> str:
        env.write_text(text)
        return subprocess.run(  # noqa: S603
            [*command, str(env)], capture_output=True, text=True, check=False
        ).stdout.strip()

    assert count("LEADGEN_SWEEPER__INTERVAL_MINUTES=30\n") == "0"
    assert count("LEADGEN_SWEEPER__ENRICHING_STALE_S=1800\n") == "1"
    assert count("LEADGEN_SWEEPER='{\"run_stale_s\": 900}'\n") == "1"
