import ast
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
