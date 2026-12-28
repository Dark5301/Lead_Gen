import ast
import importlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr
from taskiq import InMemoryBroker

from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PostgresConfig,
    QdrantConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
)
from leadgen.services.contacts import CONTACTS_LOCK_TTL_S
from leadgen.workers import names
from leadgen.workers.broker import register_tasks

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "leadgen"
_WORKERS_DIR = _SRC_ROOT / "workers"
_TASKS_DIR = _WORKERS_DIR / "tasks"


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.append(node.module)
    return modules


def test_workers_do_not_import_api_or_taskiq_fastapi() -> None:
    for path in _WORKERS_DIR.rglob("*.py"):
        for mod in _imported_modules(path):
            assert not mod.startswith("leadgen.api"), f"{path} imports {mod}"
            assert not mod.startswith("taskiq_fastapi"), f"{path} imports {mod}"


def test_task_modules_do_not_import_each_other() -> None:
    for path in _TASKS_DIR.glob("*.py"):
        if path.name == "__init__.py":
            continue
        for mod in _imported_modules(path):
            assert not mod.startswith("leadgen.workers.tasks"), (
                f"{path} imports task module {mod}"
            )


def test_services_and_domain_do_not_import_workers() -> None:
    for sub in ("services", "domain"):
        for path in (_SRC_ROOT / sub).rglob("*.py"):
            for mod in _imported_modules(path):
                assert not mod.startswith("leadgen.workers"), f"{path} imports {mod}"


def test_get_secret_value_called_only_in_build_broker() -> None:
    for path in _WORKERS_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if path.name != "broker.py":
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get_secret_value"
                ):
                    raise AssertionError(f"{path} calls get_secret_value()")
        else:
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name == "build_broker":
                    continue
                for child in ast.walk(node):
                    if (
                        isinstance(child, ast.Call)
                        and isinstance(child.func, ast.Attribute)
                        and child.func.attr == "get_secret_value"
                    ):
                        raise AssertionError(
                            "get_secret_value() in broker.py outside build_broker"
                        )


def test_no_future_annotations_in_workers() -> None:
    for path in _WORKERS_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
            ):
                raise AssertionError(f"{path} imports future annotations")


def test_workers_do_not_import_sqlalchemy() -> None:
    for path in _WORKERS_DIR.rglob("*.py"):
        for mod in _imported_modules(path):
            if path.name == "exceptions.py" and mod == "sqlalchemy.exc":
                continue
            assert not mod.startswith("sqlalchemy"), f"{path} imports {mod}"


def _worker_test_settings() -> Settings:
    return Settings(
        _env_file=None,
        postgres=PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://user:pass@localhost:5432/leadgen"),
        ),
        redis=RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        tavily=TavilyConfig(api_key=SecretStr("tvly-test")),
        llm=LLMConfig(api_key=SecretStr("sk-test")),
        embedding=EmbeddingConfig(api_key=SecretStr("sk-test")),
        qdrant=QdrantConfig(
            url=HttpUrl("http://localhost:6333"),
            api_key=SecretStr("qdrant-test"),
        ),
    )


def test_lazy_broker_is_built_once_and_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _worker_test_settings()
    module = importlib.import_module("leadgen.workers.broker")
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    vars(module).pop("broker", None)
    try:
        first = module.broker
        second = module.broker
        assert first is second
    finally:
        vars(module).pop("broker", None)


def test_register_tasks_registers_each_task_once_with_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _worker_test_settings()
    broker = InMemoryBroker()
    registered: list[str | None] = []
    original = broker.register_task

    def _spy(func: Any, task_name: str | None = None, **labels: Any) -> Any:
        registered.append(task_name)
        return original(func, task_name, **labels)

    monkeypatch.setattr(broker, "register_task", _spy)
    register_tasks(broker, settings)

    expected = {
        names.TASK_DISCOVER: (names.DISCOVER_TIMEOUT_S, True),
        names.TASK_QUALIFY: (names.QUALIFY_TIMEOUT_S, True),
        names.TASK_RESEARCH_AGAIN: (names.RESEARCH_AGAIN_TIMEOUT_S, True),
        names.TASK_INDEX: (names.INDEX_TIMEOUT_S, True),
        names.TASK_CONTACTS: (names.CONTACTS_TIMEOUT_S, True),
        names.TASK_SWEEP: (names.SWEEP_TIMEOUT_S, False),
        names.TASK_PURGE: (names.PURGE_TIMEOUT_S, False),
    }
    assert sorted(t for t in registered if t is not None) == sorted(expected)
    for task_name, (timeout, retry_on_error) in expected.items():
        task = broker.find_task(task_name)
        assert task is not None
        assert task.labels["timeout"] == timeout
        assert task.labels["retry_on_error"] is retry_on_error
        assert task.labels["max_retries"] == settings.worker.max_retries

    sweep = broker.find_task(names.TASK_SWEEP)
    assert sweep is not None
    cron = f"*/{settings.sweeper.interval_minutes} * * * *"
    assert sweep.labels["schedule"] == [{"cron": cron}]

    purge = broker.find_task(names.TASK_PURGE)
    assert purge is not None
    assert purge.labels["schedule"] == [{"cron": "23 3 * * *"}]


def test_the_contacts_lock_outlives_the_task_timeout() -> None:
    assert CONTACTS_LOCK_TTL_S == names.CONTACTS_TIMEOUT_S + 30
    assert names.PURGE_CRON == "23 3 * * *"
    assert names.PURGE_TIMEOUT_S == 300
