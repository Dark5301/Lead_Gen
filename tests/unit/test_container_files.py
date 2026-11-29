import re
from pathlib import Path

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
