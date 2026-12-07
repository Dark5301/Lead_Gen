import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DOCKERFILE = (_ROOT / "Dockerfile").read_text(encoding="utf-8")
_COMPOSE = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
_PINNED_PYTHON_FROM = re.compile(
    r"^FROM python:3\.14-slim@sha256:[0-9a-f]{64}( AS \w+)?$"
)


def _service_block(name: str) -> str:
    lines = _COMPOSE.splitlines()
    services_start = lines.index("services:")
    start = lines.index(f"  {name}:", services_start)
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    return "\n".join(block)


def test_dockerfile_installs_without_build_or_dev() -> None:
    sync_lines = [line for line in _DOCKERFILE.splitlines() if "uv sync" in line]

    assert sync_lines
    assert all("--frozen" in line for line in sync_lines)
    assert all("--no-dev" in line for line in sync_lines)
    assert any("--no-build" in line for line in sync_lines)


def test_dockerfile_base_images_are_pinned_by_digest() -> None:
    lines = _DOCKERFILE.splitlines()
    from_lines = [line for line in lines if line.startswith("FROM ")]
    uv_lines = [line for line in lines if "ghcr.io/astral-sh/uv:" in line]

    assert len(from_lines) == 2
    for line in from_lines:
        assert _PINNED_PYTHON_FROM.match(line), line
    assert uv_lines
    for line in uv_lines:
        assert "@sha256:" in line, line


def test_dockerfile_runs_as_non_root() -> None:
    users = [
        line.split(maxsplit=1)[1].strip()
        for line in _DOCKERFILE.splitlines()
        if line.startswith("USER ")
    ]

    assert users
    uid = users[-1].split(":")[0]
    assert uid.isdigit()
    assert int(uid) != 0


def test_dockerfile_runtime_stage_is_minimal() -> None:
    _, _, runtime = _DOCKERFILE.partition(" AS runtime")

    assert runtime
    assert "astral-sh/uv" not in runtime
    assert not any(line.startswith("CMD") for line in _DOCKERFILE.splitlines())
    assert "/app/.venv/bin" in _DOCKERFILE
    assert "PYTHONDONTWRITEBYTECODE=1" in _DOCKERFILE
    assert "PYTHONUNBUFFERED=1" in _DOCKERFILE


def test_compose_redis_is_durable_and_never_evicts() -> None:
    redis = _service_block("redis")

    assert "--appendonly yes" in redis
    assert "--maxmemory-policy noeviction" in redis


def test_compose_scheduler_runs_exactly_one_replica() -> None:
    scheduler = _service_block("scheduler")

    assert "replicas: 1" in scheduler
    assert "restart: unless-stopped" in scheduler


def test_compose_qdrant_version_is_pinned() -> None:
    assert "qdrant/qdrant:v1.20.0" in _service_block("qdrant")


def test_compose_worker_acks_when_executed() -> None:
    assert "--ack-type when_executed" in _service_block("worker")


def test_compose_has_no_secret_literals() -> None:
    pattern = re.compile(r"^\s+(POSTGRES_\w+|QDRANT__\w+):\s*(\S.*)$", re.MULTILINE)
    matches = pattern.findall(_COMPOSE)

    assert matches
    for key, value in matches:
        assert value.startswith("${"), f"{key} is a literal value"


# --- LG-012: operator UI ---

_FRONTEND = _ROOT / "frontend"
_UI_DOCKERFILE = (_FRONTEND / "Dockerfile").read_text(encoding="utf-8")
_PINNED_NODE_FROM = re.compile(r"^FROM node:26-alpine@sha256:[0-9a-f]{64} AS \w+$")


def _lines(path: str) -> list[str]:
    return (_ROOT / path).read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    "setting",
    [
        "read_only: true",
        "tmpfs:\n      - /tmp\n",
        "- /app/.next/cache:uid=10002,gid=10002,mode=0700",
        "cap_drop:\n      - ALL",
        'security_opt:\n      - "no-new-privileges:true"',
        "env_file:\n      - path: ${UI_ENV_FILE:-ui.env}\n        required: true",
        "/api/health/self",
    ],
)
def test_compose_ui_is_locked_down(setting: str) -> None:
    assert setting in _service_block("ui")


@pytest.mark.parametrize(("service", "port"), [("api", 8000), ("ui", 3000)])
def test_compose_publishes_only_on_loopback(service: str, port: int) -> None:
    block = _service_block(service)

    assert f'ports:\n      - "127.0.0.1:{port}:{port}"' in block


def test_compose_publishes_no_port_on_all_interfaces() -> None:
    published = re.findall(r'^\s+- "?([\d.]*:?\d+:\d+)"?\s*$', _COMPOSE, re.MULTILINE)

    assert published
    assert [entry for entry in published if not entry.startswith("127.0.0.1:")] == []


def test_compose_ui_requires_the_api_key_from_the_environment() -> None:
    block = _service_block("ui")

    assert "LEADGEN_API_KEY: ${LEADGEN_API__API_KEY:?" in block
    assert "LEADGEN_API_URL: http://api:8000" in block


def test_ui_env_example_ships_no_password() -> None:
    lines = _lines("ui.env.example")

    assert "UI_BASIC_AUTH_PASSWORD=" in lines
    assert not any(line.startswith("LEADGEN_API_KEY=") for line in lines)


@pytest.mark.parametrize("name", [".gitignore", ".dockerignore"])
def test_ui_env_is_ignored_and_older_entries_remain(name: str) -> None:
    lines = _lines(name)

    assert {"ui.env", ".env", ".env.*", "!.env.example"} <= set(lines)
    assert {".env.local", "compose.env"} <= set(lines)
    assert "ui.env.example" not in lines


def test_nothing_declares_a_public_next_variable() -> None:
    files = [
        _ROOT / "docker-compose.yml",
        _ROOT / "ui.env.example",
        _FRONTEND / "Dockerfile",
        _FRONTEND / "next.config.ts",
        *sorted((_FRONTEND / "src").rglob("*.ts*")),
    ]

    for path in files:
        assert "NEXT_PUBLIC_" not in path.read_text(encoding="utf-8"), path


def test_ui_dockerfile_base_images_are_pinned_by_one_digest() -> None:
    from_lines = [
        line for line in _UI_DOCKERFILE.splitlines() if line.startswith("FROM ")
    ]

    assert len(from_lines) == 3
    for line in from_lines:
        assert _PINNED_NODE_FROM.match(line), line
    assert len({line.split()[1] for line in from_lines}) == 1


def test_ui_dockerfile_installs_from_the_lockfile() -> None:
    assert "RUN npm ci" in _UI_DOCKERFILE
    assert "npm install" not in _UI_DOCKERFILE
    assert (_FRONTEND / "package-lock.json").is_file()


def test_ui_dockerfile_runtime_is_non_root_and_standalone() -> None:
    _, _, runtime = _UI_DOCKERFILE.partition(" AS runtime")

    assert "\nUSER 10002\n" in runtime
    assert "EXPOSE 3000" in runtime
    assert 'CMD ["node", "server.js"]' in runtime
    assert ".next/standalone" in runtime


def test_frontend_build_context_excludes_local_secrets() -> None:
    lines = _lines("frontend/.dockerignore")

    assert {".env", ".env.*", "ui.env", "node_modules", ".next"} <= set(lines)
