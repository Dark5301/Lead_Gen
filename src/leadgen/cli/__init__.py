"""
Operator command line: ``leadgen``.

Exit codes: 0 success, 1 the operation failed or was refused, 2 bad usage or
configuration. Output holds ids, counts and error types only, never contact
data.
"""

import argparse
import asyncio
from collections.abc import Sequence

from pydantic import ValidationError

from leadgen.cli.commands import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_USAGE,
    budget,
    contacts,
    err,
    eval,
    index,
    preflight,
)
from leadgen.config.settings import Settings, get_settings
from leadgen.config.telemetry import configure_telemetry
from leadgen.domain.errors import DomainError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="leadgen", description="Operate the lead generation service."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for module in (preflight, contacts, index, budget, eval):
        module.register(commands)
    return parser


def _load_settings() -> Settings | None:
    try:
        return get_settings()
    except ValidationError as exc:
        err("configuration error:")
        for error in exc.errors(
            include_url=False, include_input=False, include_context=False
        ):
            location = ".".join(str(part) for part in error["loc"])
            err(f"  {location}: {error['msg']}")
        return None


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        # argparse exits for --help and usage errors; report the code instead.
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE

    settings = _load_settings()
    if settings is None:
        return EXIT_USAGE

    try:
        configure_telemetry(settings, process="cli")
        code: int = asyncio.run(args.handler(args, settings))
    except KeyboardInterrupt:
        err("interrupted")
        return EXIT_FAILED
    except DomainError as exc:
        # Domain error messages are fixed text without upstream data.
        err(f"error: {exc}")
        return EXIT_FAILED
    except Exception as exc:
        err(f"error: {type(exc).__name__}")
        return EXIT_FAILED
    return code


__all__ = ["EXIT_FAILED", "EXIT_OK", "EXIT_USAGE", "build_parser", "main"]
