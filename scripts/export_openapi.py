"""
Write the API's OpenAPI document for the frontend contract tests.

    uv run python scripts/export_openapi.py          # rewrite the snapshot
    uv run python scripts/export_openapi.py --check  # fail if it is stale

Needs no database, broker or real credential: the app is only described.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final
from unittest.mock import patch

from leadgen.config.settings import AppConfig, Settings
from leadgen.main import create_app

SNAPSHOT_PATH: Final[Path] = (
    Path(__file__).resolve().parents[1]
    / "frontend"
    / "tests"
    / "fixtures"
    / "openapi.json"
)


def _placeholder_settings() -> Settings:
    data: dict[str, Any] = {
        "app": AppConfig(),
        "postgres": {"dsn": "postgresql+asyncpg://openapi@localhost/openapi"},
        "redis": {"url": "redis://localhost"},
        "tavily": {"api_key": "placeholder"},
        "llm": {"api_key": "placeholder"},
        "embedding": {"api_key": "placeholder"},
        "qdrant": {"url": "http://localhost", "api_key": "placeholder"},
    }
    return Settings(_env_file=None, **data)


def build_openapi() -> dict[str, Any]:
    # Describing the app must not instrument it.
    with patch("leadgen.main.instrument_app"):
        app = create_app(_placeholder_settings())
    return app.openapi()


def render_openapi() -> str:
    return json.dumps(build_openapi(), indent=2, sort_keys=True) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export the OpenAPI snapshot.")
    parser.add_argument("--check", action="store_true", help="only compare")
    parser.add_argument("--output", type=Path, default=SNAPSHOT_PATH)
    args = parser.parse_args(argv)

    rendered = render_openapi()
    if args.check:
        current = (
            args.output.read_text(encoding="utf-8") if args.output.exists() else ""
        )
        if current != rendered:
            sys.stderr.write("OpenAPI snapshot is stale; re-run without --check.\n")
            return 1
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
