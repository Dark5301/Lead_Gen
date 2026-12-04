import ast
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr

from leadgen.config.settings import EmbeddingConfig, QdrantConfig, TavilyConfig

SRC = Path(__file__).resolve().parents[2] / "src" / "leadgen"
CLIENT_FILES = sorted((SRC / "clients").glob("*.py"))
PURE_FILES = sorted((SRC / "utils").glob("*.py"))
FACTORIES = {
    "build_tavily_client",
    "build_embedder",
    "build_vector_store",
    "build_redis_client",
}
FORBIDDEN_PREFIXES = ("leadgen.db", "leadgen.workers")


def _secret_call_owners(path: Path) -> list[str | None]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    owners: list[str | None] = []
    for node in tree.body:
        owner = node.name if isinstance(node, ast.FunctionDef) else None
        for sub in ast.walk(node):
            if isinstance(sub, ast.Attribute) and sub.attr == "get_secret_value":
                owners.append(owner)
    return owners


def test_get_secret_value_is_only_called_inside_the_factories() -> None:
    found: list[str] = []
    for path in [*CLIENT_FILES, *PURE_FILES]:
        for owner in _secret_call_owners(path):
            assert owner in FACTORIES, f"{path.name}: secret unwrapped in {owner}"
            found.append(owner)
    assert sorted(found) == sorted(FACTORIES)


def test_secrets_do_not_appear_in_config_repr() -> None:
    secret = "sk-super-secret-value"
    configs = [
        TavilyConfig(api_key=SecretStr(secret)),
        EmbeddingConfig(api_key=SecretStr(secret)),
        QdrantConfig(url="http://localhost:6333", api_key=SecretStr(secret)),
    ]
    for config in configs:
        assert secret not in repr(config)
        assert secret not in str(config)


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


@pytest.mark.parametrize("path", [*CLIENT_FILES, *PURE_FILES], ids=lambda p: p.name)
def test_no_forbidden_imports_in_source(path: Path) -> None:
    for module in _imported_modules(path):
        assert not module.startswith(FORBIDDEN_PREFIXES), f"{path.name}: {module}"


def test_importing_clients_never_loads_db_or_workers() -> None:
    code = (
        "import sys\n"
        "import leadgen.clients.tavily\n"
        "import leadgen.clients.embeddings\n"
        "import leadgen.clients.qdrant\n"
        "import leadgen.utils.text\n"
        "banned = ('leadgen.db', 'leadgen.workers')\n"
        "bad = [m for m in sys.modules if m.startswith(banned)]\n"
        "print(bad)\n"
        "sys.exit(1 if bad else 0)\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
