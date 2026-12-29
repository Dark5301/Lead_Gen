import ast
import importlib
import inspect
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from pydantic_ai import Agent

import leadgen.agents as agents_pkg
from leadgen.agents.discovery import build_discovery_agent
from leadgen.agents.discovery_filter import build_discovery_filter_agent
from leadgen.agents.fact_check import build_fact_check_agent
from leadgen.agents.qualification import build_qualification_agent
from leadgen.agents.research import build_research_agent
from leadgen.agents.site_people import build_site_people_agent
from leadgen.config.settings import LLMConfig

AGENTS_DIR = Path(agents_pkg.__file__).parent
SOURCES = {p.name: p.read_text() for p in AGENTS_DIR.rglob("*.py")}
FORBIDDEN = ("leadgen.db", "leadgen.workers")
# Gemini answers 400 "too many states for serving" to a schema with a long list:
# 200 is refused and 25, the longest in use, is accepted.
MAX_SCHEMA_ITEMS = 25


def _imported_modules(path: Path) -> list[str]:
    modules: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    return modules


def _function_tools(agent: Agent[Any, Any]) -> list[str]:
    names: list[str] = []
    for toolset in agent.toolsets:
        tools = getattr(toolset, "tools", None)
        if isinstance(tools, dict):
            names.extend(tools)
    return names


def test_no_future_annotations() -> None:
    for name, text in SOURCES.items():
        assert "from __future__ import annotations" not in text, name


def test_secret_unwrapped_only_in_models() -> None:
    offenders = [n for n, t in SOURCES.items() if "get_secret_value" in t]
    assert offenders == ["models.py"]


def test_agents_have_no_tools_in_source() -> None:
    for name, text in SOURCES.items():
        for banned in ("@agent.tool", "tool_plain", "tools="):
            assert banned not in text, f"{name}: {banned}"


def test_openai_client_does_not_stack_retries() -> None:
    assert "max_retries=0" in SOURCES["models.py"]


def test_agents_are_built_without_a_model(cfg: LLMConfig) -> None:
    assert build_qualification_agent(cfg, "p").model is None
    assert build_discovery_agent(cfg, "p").model is None
    assert build_site_people_agent(cfg, "p").model is None
    assert build_discovery_filter_agent(cfg, "p").model is None
    assert build_research_agent(cfg, "p").model is None
    assert build_fact_check_agent(cfg, "p").model is None


def test_agents_import_no_db_or_workers() -> None:
    for path in AGENTS_DIR.rglob("*.py"):
        for module in _imported_modules(path):
            assert not module.startswith(FORBIDDEN), f"{path.name}: {module}"


def test_built_agents_have_zero_function_tools(cfg: LLMConfig) -> None:
    assert _function_tools(build_qualification_agent(cfg, "p")) == []
    assert _function_tools(build_discovery_agent(cfg, "p")) == []
    assert _function_tools(build_site_people_agent(cfg, "p")) == []
    assert _function_tools(build_discovery_filter_agent(cfg, "p")) == []
    assert _function_tools(build_research_agent(cfg, "p")) == []
    assert _function_tools(build_fact_check_agent(cfg, "p")) == []


def _builders() -> dict[str, Callable[[LLMConfig, str], Agent[Any, Any]]]:
    """Every public ``build_*agent*`` function of the package, found by its name."""
    found: dict[str, Callable[[LLMConfig, str], Agent[Any, Any]]] = {}
    for path in AGENTS_DIR.glob("*.py"):
        module = importlib.import_module(f"leadgen.agents.{path.stem}")
        for name, function in inspect.getmembers(module, inspect.isfunction):
            if (
                function.__module__ == module.__name__
                and name.startswith("build_")
                and "_agent" in name
            ):
                found[f"{path.name}:{name}"] = function
    return found


def _max_items(schema: object) -> Iterator[int]:
    if isinstance(schema, dict):
        if isinstance(limit := schema.get("maxItems"), int):
            yield limit
        for value in schema.values():
            yield from _max_items(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _max_items(value)


def test_no_output_schema_has_a_list_too_long_for_gemini(cfg: LLMConfig) -> None:
    builders = _builders()
    # A module that makes an agent without a builder found here would go unchecked.
    assert {key.split(":")[0] for key in builders} == {
        name for name, text in SOURCES.items() if "ToolOutput(" in text
    }
    for name, build in builders.items():
        longest = max(_max_items(build(cfg, "p").output_json_schema()), default=0)
        assert longest <= MAX_SCHEMA_ITEMS, (
            f"{name}: maxItems {longest} is above {MAX_SCHEMA_ITEMS}. Gemini's limit: "
            'it answers 400 "too many states for serving" to such an output schema. '
            "Check the length in a field_validator instead, as FactChecks does."
        )
