"""
``leadgen eval``: run the real pipeline against operator-labelled domains.

Writes nothing to Postgres or Qdrant. It spends Tavily and LLM requests, so it is
a pre-outreach check, not something to run in CI.
"""

import argparse
import tomllib
from pathlib import Path

from pydantic import BaseModel, ValidationError

from leadgen.cli.commands import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_USAGE,
    Subparsers,
    err,
    out,
)
from leadgen.config.settings import Settings
from leadgen.services.deps import build_pipeline_deps, close_pipeline_deps
from leadgen.services.evaluation import (
    CATEGORIES,
    EvalReport,
    EvalVerdict,
    load_eval_set,
    run_eval,
    score,
)


class _Output(BaseModel):
    verdict: EvalVerdict
    report: EvalReport


async def run(args: argparse.Namespace, settings: Settings) -> int:
    path = Path(args.labels)
    try:
        eval_set = load_eval_set(path)
    except OSError:
        err(f"cannot read labels file {path}")
        return EXIT_USAGE
    except tomllib.TOMLDecodeError:
        err(f"labels file {path} is not valid TOML")
        return EXIT_USAGE
    except ValidationError as exc:
        err(f"labels file {path} is invalid:")
        for error in exc.errors(
            include_url=False, include_input=False, include_context=False
        ):
            location = ".".join(str(part) for part in error["loc"])
            err(f"  {location}: {error['msg']}")
        return EXIT_USAGE

    cases = eval_set.select(category=args.category, limit=args.limit)
    if not cases:
        err("no cases selected")
        return EXIT_USAGE
    filtered = len(cases) != len(eval_set.cases)
    version = settings.qualification.prompt_version
    err(f"running {len(cases)} cases with prompt {version}")

    deps = await build_pipeline_deps(settings, prepare_store=False)
    try:
        report = await run_eval(deps, cases, filtered=filtered)
    finally:
        await close_pipeline_deps(deps)

    verdict = score(report)
    out(_Output(verdict=verdict, report=report).model_dump_json(indent=2))
    return EXIT_OK if verdict.verdict == "PASS" else EXIT_FAILED


def register(commands: Subparsers) -> None:
    parser = commands.add_parser(
        "eval", help="score the real pipeline on labelled domains (spends API credits)"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    runner = actions.add_parser("run", help="run the labelled cases and print a report")
    runner.add_argument("--labels", required=True, help="path to the labels TOML file")
    runner.add_argument("--category", choices=CATEGORIES, default=None)
    runner.add_argument("--limit", type=int, default=None)
    runner.set_defaults(handler=run)
