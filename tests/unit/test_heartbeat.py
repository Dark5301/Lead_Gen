"""LG-013 U18: worker heartbeat and the compose health check that reads it."""

import asyncio
import os
import re
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from taskiq import TaskiqState

from leadgen.workers import heartbeat as heartbeat_module
from leadgen.workers import lifecycle
from leadgen.workers.heartbeat import Heartbeat
from leadgen.workers.names import HEARTBEAT_PATH

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")


class _Recorder:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


async def _ok() -> bool:
    return True


async def _down() -> bool:
    raise RedisConnectionError("redis is down")


def _beat(
    path: Path,
    ping: Callable[[], Awaitable[object]],
    *,
    max_failures: int = 3,
    on_give_up: Callable[[], None] | None = None,
) -> Heartbeat:
    return Heartbeat(
        path=path,
        interval_s=0.01,
        max_failures=max_failures,
        ping=ping,
        on_give_up=on_give_up or _Recorder(),
    )


async def _until(predicate: Callable[[], bool], within_s: float = 3.0) -> None:
    deadline = time.monotonic() + within_s
    while not predicate():
        assert time.monotonic() < deadline, "condition was not reached in time"
        await asyncio.sleep(0.005)


async def _cancel(task: asyncio.Task[None]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_successful_ping_creates_and_keeps_touching_the_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hb"
    give_up = _Recorder()
    task = asyncio.create_task(_beat(path, _ok, on_give_up=give_up).run())

    await _until(path.exists)
    os.utime(path, (1, 1))
    await _until(lambda: path.stat().st_mtime > 1_000_000)

    await _cancel(task)
    assert give_up.calls == 0


async def test_a_failed_ping_never_touches_the_file(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    task = asyncio.create_task(_beat(path, _down, max_failures=10_000).run())

    await asyncio.sleep(0.15)

    assert not path.exists()
    await _cancel(task)


async def test_one_success_resets_the_failure_count(tmp_path: Path) -> None:
    path = tmp_path / "hb"
    outcomes = [False, False, True, False, False, True]
    seen: list[bool] = []
    give_up = _Recorder()

    async def scripted() -> bool:
        succeeded = outcomes[len(seen)] if len(seen) < len(outcomes) else True
        seen.append(succeeded)
        if not succeeded:
            raise RedisConnectionError("blip")
        return True

    task = asyncio.create_task(
        _beat(path, scripted, max_failures=3, on_give_up=give_up).run()
    )
    await _until(lambda: len(seen) > len(outcomes))

    assert give_up.calls == 0
    assert path.exists()
    await _cancel(task)


async def test_it_gives_up_exactly_once_after_max_failures_and_stops(
    tmp_path: Path,
) -> None:
    path = tmp_path / "hb"
    give_up = _Recorder()
    pings = 0

    async def always_down() -> bool:
        nonlocal pings
        pings += 1
        raise RedisConnectionError("redis is down")

    await asyncio.wait_for(
        _beat(path, always_down, max_failures=3, on_give_up=give_up).run(), timeout=3
    )

    assert give_up.calls == 1
    assert pings == 3
    assert not path.exists()


async def test_a_ping_that_never_answers_counts_as_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(heartbeat_module, "PING_TIMEOUT_S", 0.01)
    give_up = _Recorder()

    async def hangs() -> bool:
        await asyncio.sleep(30)
        return True

    await asyncio.wait_for(
        _beat(tmp_path / "hb", hangs, max_failures=2, on_give_up=give_up).run(),
        timeout=3,
    )

    assert give_up.calls == 1


async def test_a_file_error_counts_as_a_failure(tmp_path: Path) -> None:
    give_up = _Recorder()
    unwritable = tmp_path / "missing-directory" / "hb"

    await asyncio.wait_for(
        _beat(unwritable, _ok, max_failures=2, on_give_up=give_up).run(), timeout=3
    )

    assert give_up.calls == 1


async def test_cancellation_is_clean_and_does_not_give_up(tmp_path: Path) -> None:
    give_up = _Recorder()
    task = asyncio.create_task(_beat(tmp_path / "hb", _ok, on_give_up=give_up).run())
    await asyncio.sleep(0.05)

    await _cancel(task)

    assert task.cancelled()
    assert give_up.calls == 0


async def test_stopping_without_a_running_heartbeat_just_removes_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = tmp_path / "hb"
    stale.touch()
    monkeypatch.setattr(lifecycle, "HEARTBEAT_PATH", stale)

    await lifecycle._stop_heartbeat(TaskiqState())

    assert not stale.exists()


# --- the compose health check that reads the heartbeat file ---


def _worker_health_code() -> str:
    lines = _COMPOSE.splitlines()
    start = lines.index("  worker:")
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    "):
            break
        block.append(line)
    matches = re.findall(
        r'"python", "-c", "(.+)"\]\s*$', "\n".join(block), re.MULTILINE
    )
    assert len(matches) == 1
    return str(matches[0])


def _run_health(path: Path, *, age_s: float | None, interval: str | None) -> int:
    code = _worker_health_code().replace(str(HEARTBEAT_PATH), str(path))
    if age_s is not None:
        path.touch()
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))
    env = {"PATH": os.environ["PATH"]}
    if interval is not None:
        env["LEADGEN_WORKER__HEARTBEAT_INTERVAL_S"] = interval
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], env=env, capture_output=True, check=False
    ).returncode


def test_the_health_check_embeds_the_heartbeat_path_and_the_3x_formula() -> None:
    code = _worker_health_code()

    assert str(HEARTBEAT_PATH) in code
    assert (
        "3*float(os.environ.get('LEADGEN_WORKER__HEARTBEAT_INTERVAL_S','60'))" in code
    )


@pytest.mark.parametrize(
    ("age_s", "interval", "healthy"),
    [
        (1, "10", True),
        (25, "10", True),
        (35, "10", False),
        (100, None, True),
        (200, None, False),
        (None, "10", False),
    ],
    ids=[
        "fresh",
        "inside-3x",
        "past-3x",
        "default-60s-inside",
        "default-60s-past",
        "missing",
    ],
)
def test_the_health_check_follows_the_file_age(
    tmp_path: Path, age_s: float | None, interval: str | None, healthy: bool
) -> None:
    code = _run_health(tmp_path / "hb", age_s=age_s, interval=interval)

    assert (code == 0) is healthy
