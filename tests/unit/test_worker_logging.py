"""LG-017-F1: the worker child prints our INFO lines, and only ours."""

import multiprocessing
import re
from pathlib import Path

import pytest
from taskiq import InMemoryBroker, TaskiqEvents, TaskiqState

from leadgen.workers import lifecycle
from tests.support.worker_logging import HTTPX_LINE, LEADGEN_LINE, log_in_child


def _child_output(path: Path, *, calls: int = 1, root_handler: bool = False) -> str:
    # What Python 3.14 uses on Linux, and so what taskiq starts its workers with.
    process = multiprocessing.get_context("forkserver").Process(
        target=log_in_child,
        args=(str(path),),
        kwargs={"calls": calls, "root_handler": root_handler},
    )
    process.start()
    process.join(60)
    assert process.exitcode == 0
    return path.read_text(encoding="utf-8")


def test_workers_start_with_forkserver() -> None:
    """If this changes, taskiq may configure logging in the child itself again."""
    assert multiprocessing.get_start_method() == "forkserver"


@pytest.mark.parametrize("calls", [1, 2])
def test_our_info_lines_are_printed_once_and_httpx_is_not(
    tmp_path: Path, calls: int
) -> None:
    output = _child_output(tmp_path / "log", calls=calls)

    assert output.count(LEADGEN_LINE) == 1
    assert re.search(
        r"^\[\d{4}-\d\d-\d\d [\d:,]+\]\[leadgen\.services\.discovery\]\[INFO\] "
        + LEADGEN_LINE,
        output,
        re.MULTILINE,
    )
    assert HTTPX_LINE not in output
    assert "handlers=1 propagate=True root=WARNING" in output


def test_an_existing_root_handler_is_used_and_no_second_one_added(
    tmp_path: Path,
) -> None:
    output = _child_output(tmp_path / "log", calls=2, root_handler=True)

    assert output.count(LEADGEN_LINE) == 1
    assert HTTPX_LINE not in output
    assert "handlers=0 propagate=True root=WARNING" in output


async def test_startup_configures_logging_before_anything_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Reached(Exception):
        pass

    calls: list[str] = []

    def settings() -> None:
        calls.append("settings")
        raise _Reached

    monkeypatch.setattr(
        lifecycle, "configure_worker_logging", lambda: calls.append("logging")
    )
    monkeypatch.setattr(lifecycle, "get_settings", settings)
    broker = InMemoryBroker()
    lifecycle.register_lifecycle(broker)
    startup = broker.event_handlers[TaskiqEvents.WORKER_STARTUP][-1]

    with pytest.raises(_Reached):
        await startup(TaskiqState())  # type: ignore[misc]

    assert calls == ["logging", "settings"]
