import ast
from pathlib import Path

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "leadgen"
_API_DIR = _SRC_ROOT / "api"
_SERVICES_DIR = _SRC_ROOT / "services"

_API_FORBIDDEN = ("leadgen.workers.tasks", "taskiq_fastapi", "sqlalchemy")
_API_ALLOWED_WORKER_MODULES = (
    "leadgen.workers.broker",
    "leadgen.workers.kick",
    "leadgen.workers.names",
)
_SERVICES_FORBIDDEN = (
    "leadgen.config.telemetry",
    "leadgen.workers",
    "leadgen.api",
    "fastapi",
    "taskiq",
)
_NO_FUTURE_ANNOTATIONS = [
    *sorted(_API_DIR.rglob("*.py")),
    _SRC_ROOT / "main.py",
    _SRC_ROOT / "config" / "telemetry.py",
    _SERVICES_DIR / "leads.py",
]


def _import_names(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.append(node.module)
            names.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _is_under(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(f"{prefix}.")


def test_api_does_not_import_tasks_taskiq_fastapi_or_sqlalchemy() -> None:
    for path in _API_DIR.rglob("*.py"):
        for name in _import_names(path):
            for prefix in _API_FORBIDDEN:
                assert not _is_under(name, prefix), f"{path} imports {name}"


def test_api_imports_only_allowed_worker_modules() -> None:
    for path in _API_DIR.rglob("*.py"):
        for name in _import_names(path):
            if name == "leadgen.workers" or not _is_under(name, "leadgen.workers"):
                continue
            assert any(_is_under(name, ok) for ok in _API_ALLOWED_WORKER_MODULES), (
                f"{path} imports {name}"
            )


def test_services_do_not_import_telemetry_workers_api_fastapi_or_taskiq() -> None:
    for path in _SERVICES_DIR.rglob("*.py"):
        for name in _import_names(path):
            for prefix in _SERVICES_FORBIDDEN:
                assert not _is_under(name, prefix), f"{path} imports {name}"


def test_get_secret_value_called_only_in_security() -> None:
    for path in _API_DIR.rglob("*.py"):
        if path.name == "security.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get_secret_value"
            ):
                raise AssertionError(f"{path} calls get_secret_value()")


def test_no_future_annotations_in_new_files() -> None:
    for path in _NO_FUTURE_ANNOTATIONS:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "__future__"
                and any(alias.name == "annotations" for alias in node.names)
            ):
                raise AssertionError(f"{path} imports future annotations")
