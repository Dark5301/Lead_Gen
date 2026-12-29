"""LG-011 U10: source-level rules, checked on the syntax tree."""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC = _REPO_ROOT / "src" / "leadgen"
_FILES = sorted(_SRC.rglob("*.py"))
_HUNTER = _SRC / "clients" / "contacts" / "hunter.py"
_TAVILY = _SRC / "clients" / "tavily.py"
_REQUEST_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "request", "send", "stream"}
)
# The only places that may unwrap a secret. None means anywhere in the file.
_SECRET_ALLOWLIST: dict[str, frozenset[str] | None] = {
    "agents/models.py": frozenset({"build_openai_client"}),
    "api/security.py": None,
    "clients/contacts/hunter.py": frozenset({"build_contact_clients"}),
    "clients/embeddings.py": frozenset({"build_embedder"}),
    "clients/qdrant.py": frozenset({"build_vector_store"}),
    "clients/redis.py": frozenset({"build_redis_client"}),
    "clients/tavily.py": frozenset({"build_tavily_client"}),
    "config/settings.py": None,
    "config/telemetry.py": frozenset({"configure_telemetry"}),
    "db/engine.py": frozenset({"build_engine"}),
    "workers/broker.py": frozenset({"build_broker"}),
}


def _relative(path: Path) -> str:
    return path.relative_to(_SRC).as_posix()


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _functions_with_nodes(
    node: ast.AST, owner: str | None = None
) -> Iterator[tuple[str | None, ast.AST]]:
    """Every node with the name of the outermost function that contains it."""
    for child in ast.iter_child_nodes(node):
        inner = owner
        if owner is None and isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            inner = child.name
        yield inner, child
        yield from _functions_with_nodes(child, inner)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_secrets_are_unwrapped_only_at_the_allowed_places() -> None:
    seen: set[str] = set()
    for path in _FILES:
        for owner, node in _functions_with_nodes(_tree(path)):
            if isinstance(node, ast.Attribute) and node.attr == "get_secret_value":
                name = _relative(path)
                assert name in _SECRET_ALLOWLIST, f"{name} unwraps a secret"
                allowed = _SECRET_ALLOWLIST[name]
                assert allowed is None or owner in allowed, f"{name}: {owner}"
                seen.add(name)
    assert seen == set(_SECRET_ALLOWLIST)


def test_http_requests_are_made_only_by_hunter_and_the_tavily_usage_call() -> None:
    """The host probe streams through its own client; see test_probe."""
    sites: list[tuple[str, str | None]] = []
    for path in _FILES:
        for owner, node in _functions_with_nodes(_tree(path)):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _REQUEST_METHODS
            ):
                continue
            target = ast.unparse(node.func.value)
            if (
                target == "httpx"
                or (path == _HUNTER and target == "self._client")
                or (path == _TAVILY and target == "self._account")
            ):
                sites.append((_relative(path), owner))
    assert sites == [
        ("clients/contacts/hunter.py", "_get"),
        # LG-020: GET /usage, which the SDK has no call for.
        ("clients/tavily.py", "credits_left"),
    ]


def test_only_three_clients_build_an_http_client() -> None:
    builders = {
        _relative(path)
        for path in _FILES
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) in {"httpx.AsyncClient", "httpx.Client"}
    }
    assert builders == {
        "clients/contacts/hunter.py",
        "clients/probe.py",
        "clients/tavily.py",
    }


def test_openai_instrumentation_is_gated_on_content_capture() -> None:
    tree = _tree(_SRC / "config" / "telemetry.py")

    def calls(node: ast.AST) -> int:
        return sum(
            isinstance(n, ast.Call)
            and ast.unparse(n.func) == "logfire.instrument_openai"
            for n in ast.walk(node)
        )

    gated = sum(
        calls(statement)
        for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and ast.unparse(node.test) == "settings.telemetry.capture_llm_content"
        for statement in node.body
    )
    total = sum(calls(_tree(path)) for path in _FILES)
    assert total == gated == 1


@pytest.mark.parametrize(
    "path",
    [p for p in _FILES if "cli" not in p.relative_to(_SRC).parts],
    ids=_relative,
)
def test_nothing_outside_the_cli_imports_it(path: Path) -> None:
    for name in _imports(path):
        assert name != "leadgen.cli", path
        assert not name.startswith("leadgen.cli."), path


def test_cli_never_touches_contact_fields() -> None:
    pii = {"full_name", "email", "phone", "linkedin_url", "title"}
    for path in (_SRC / "cli").rglob("*.py"):
        for node in ast.walk(_tree(path)):
            if isinstance(node, ast.Attribute):
                assert node.attr not in pii, f"{_relative(path)}: .{node.attr}"
        assert "leadgen.db.repositories.contacts" not in _imports(path)


@pytest.mark.parametrize(
    "path",
    [
        *sorted((_SRC / "cli").rglob("*.py")),
        _SRC / "services" / "contacts.py",
        _SRC / "services" / "exports.py",
        _SRC / "workers" / "tasks" / "purge.py",
        # LG-015 B4: website contacts hold names, emails and phones.
        _SRC / "services" / "site_contacts.py",
        _SRC / "db" / "repositories" / "site_contacts.py",
        _SRC / "utils" / "site_contacts.py",
        _SRC / "agents" / "site_people.py",
        # LG-020: page text, quotes, queries and names.
        _SRC / "agents" / "research.py",
        _SRC / "agents" / "fact_check.py",
        _SRC / "services" / "company_match.py",
        _SRC / "services" / "fact_checks.py",
        _SRC / "services" / "research_loop.py",
        _SRC / "services" / "robots.py",
        _SRC / "services" / "evidence.py",
        _SRC / "services" / "evidence_store.py",
        _SRC / "services" / "research_again.py",
        _SRC / "workers" / "tasks" / "research_again.py",
    ],
    ids=_relative,
)
def test_no_tracebacks_are_logged(path: Path) -> None:
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Call):
            assert not (
                isinstance(node.func, ast.Attribute) and node.func.attr == "exception"
            ), path
            assert all(k.arg != "exc_info" for k in node.keywords), path


def test_exports_never_read_contacts() -> None:
    imports = _imports(_SRC / "services" / "exports.py")
    assert not any("repositories.contacts" in name for name in imports)
    assert not any(name.endswith((".Contact", "ContactRead")) for name in imports)
    assert not any("site_contacts" in name for name in imports)
    assert not any(name.endswith(".SiteContact") for name in imports)


@pytest.mark.parametrize(
    "path",
    [
        _SRC / "services" / "exports.py",
        _SRC / "services" / "indexing.py",
        _SRC / "services" / "search.py",
        _SRC / "clients" / "qdrant.py",
        _SRC / "clients" / "embeddings.py",
    ],
    ids=_relative,
)
def test_website_contacts_stay_out_of_exports_and_the_index(path: Path) -> None:
    """LG-015 B4: never in the CSV, the Qdrant payload or the embedding text."""
    for name in _imports(path):
        assert "site_contacts" not in name, (path, name)
        assert "site_people" not in name, (path, name)
        assert not name.endswith((".SiteContact", "WebsiteContacts")), (path, name)


def test_site_contacts_service_logs_no_values() -> None:
    """Website contacts log only ids, counts, kinds and error types."""
    allowed = {
        "lead_id",
        "channels",
        "people",
        "item.kind",
        "type(exc).__name__",
        "exc.reason",
    }
    tree = _tree(_SRC / "services" / "site_contacts.py")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "_logger"
        ):
            for arg in node.args[1:]:
                assert ast.unparse(arg) in allowed, ast.unparse(arg)


def test_the_research_loop_logs_no_page_text_queries_or_names() -> None:
    """Only counts, domains, kinds, reasons, error types and status codes (LG-020)."""
    allowed = {
        "error_type",
        "_status_of(exc)",
        "self._domain",
        "turn",
        "move.kind",
        "stop_reason",
        "self._finished_turns",
        "self._requests",
        "self._credits.used",
        "sum((len(piece.facts) for piece in result.record.pieces.values()))",
        "sum((p.state != 'not_found' for p in result.record.pieces.values()))",
        "len(self._searches)",
        "len(self._pages)",
    }
    calls = [
        node
        for node in ast.walk(_tree(_SRC / "services" / "research_loop.py"))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "_logger"
    ]
    assert calls
    for call in calls:
        for arg in call.args[1:]:
            assert ast.unparse(arg) in allowed, ast.unparse(arg)


@pytest.mark.parametrize("path", _FILES, ids=_relative)
def test_global_source_rules(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "from __future__ import annotations" not in text
    assert "model_copy(update=" not in text


def test_scratch_package_does_not_exist() -> None:
    assert not (_SRC / "scratch").exists()


@pytest.mark.parametrize(
    ("name", "required"),
    [
        (
            ".gitignore",
            (".env", ".env.*", "!.env.example", ".env.local", "compose.env"),
        ),
        (".dockerignore", (".env", ".env.*", "!.env.example", "compose.env")),
    ],
)
def test_env_files_are_ignored_but_the_example_is_kept(
    name: str, required: tuple[str, ...]
) -> None:
    lines = (_REPO_ROOT / name).read_text(encoding="utf-8").splitlines()

    assert set(required) <= set(lines)
    # A later pattern wins, so the exception must follow the pattern it undoes.
    assert lines.index("!.env.example") > lines.index(".env.*")
