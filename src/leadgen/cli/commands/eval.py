"""
``leadgen eval``: run the real pipeline against operator-labelled domains.

Writes nothing to Postgres or Qdrant. It spends Tavily and LLM requests, so it is
a pre-outreach check, not something to run in CI. ``--record`` saves the probe and
search answers to one JSON file; ``--replay`` runs on that file again and spends
only LLM requests.
"""

import argparse
import contextlib
import hashlib
import os
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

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
from leadgen.domain.schemas import NormalizedDomain
from leadgen.services.deps import build_pipeline_deps, close_pipeline_deps
from leadgen.services.eval_snapshot import (
    EvalSnapshot,
    SnapshotRecorder,
    coverage_gaps,
    fingerprint_mismatch,
    fingerprint_of,
    recording_deps,
    replay_deps,
)
from leadgen.services.evaluation import (
    CATEGORIES,
    EvalReport,
    EvalSource,
    EvalVerdict,
    load_eval_set,
    run_eval,
    score,
)

_MAX_GAPS_SHOWN: Final[int] = 10


class _Output(BaseModel):
    verdict: EvalVerdict
    report: EvalReport


def _print_errors(exc: ValidationError) -> None:
    """Locations and messages only: never the offending input."""
    for error in exc.errors(
        include_url=False, include_input=False, include_context=False
    ):
        location = ".".join(str(part) for part in error["loc"])
        err(f"  {location}: {error['msg']}")


def _can_record(path: Path, *, force: bool) -> bool:
    if path.exists() and not force:
        err(f"snapshot {path} exists; use --force")
        return False
    if not path.parent.is_dir():
        err(f"directory {path.parent} does not exist")
        return False
    return True


def _load_snapshot(
    path: Path, settings: Settings, domains: list[NormalizedDomain]
) -> tuple[EvalSnapshot, str] | None:
    """The snapshot and its digest, or None after reporting why it is unusable."""
    try:
        raw = path.read_bytes()
    except OSError:
        err(f"cannot read snapshot {path}")
        return None
    try:
        snapshot = EvalSnapshot.model_validate_json(raw)
    except ValidationError as exc:
        err(f"snapshot {path} is invalid:")
        _print_errors(exc)
        return None

    current = fingerprint_of(settings)
    differing = fingerprint_mismatch(snapshot.fingerprint, current)
    if differing:
        err("snapshot does not match settings: " + ", ".join(differing))
        return None

    gaps = coverage_gaps(snapshot, domains, current)
    if gaps:
        err(f"snapshot {path} does not cover the selected cases:")
        for gap in gaps[:_MAX_GAPS_SHOWN]:
            err(f"  {gap}")
        if len(gaps) > _MAX_GAPS_SHOWN:
            err(f"  ... and {len(gaps) - _MAX_GAPS_SHOWN} more")
        return None

    return snapshot, hashlib.sha256(raw).hexdigest()


def _write_snapshot(path: Path, snapshot: EvalSnapshot) -> str:
    """Replace ``path`` atomically and return the digest of what was written."""
    data = snapshot.model_dump_json(indent=2).encode("utf-8")
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
    return hashlib.sha256(data).hexdigest()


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
        _print_errors(exc)
        return EXIT_USAGE

    cases = eval_set.select(category=args.category, limit=args.limit)
    if not cases:
        err("no cases selected")
        return EXIT_USAGE
    filtered = len(cases) != len(eval_set.cases)

    if args.force and args.record is None:
        err("--force only applies with --record")
        return EXIT_USAGE

    source: EvalSource = "live"
    record_path: Path | None = None
    snapshot: EvalSnapshot | None = None
    snapshot_sha256: str | None = None
    if args.record is not None:
        source = "record"
        record_path = Path(args.record)
        if not _can_record(record_path, force=args.force):
            return EXIT_USAGE
    elif args.replay is not None:
        source = "replay"
        loaded = _load_snapshot(
            Path(args.replay), settings, [case.domain for case in cases]
        )
        if loaded is None:
            return EXIT_USAGE
        snapshot, snapshot_sha256 = loaded

    version = settings.qualification.prompt_version
    effort = settings.llm.reasoning_effort or "default"
    err(
        f"running {len(cases)} cases with prompt {version} "
        f"model {settings.llm.model} effort {effort} source {source}"
    )

    recorder = SnapshotRecorder()
    deps = await build_pipeline_deps(settings, prepare_store=False)
    try:
        run_deps = deps
        if record_path is not None:
            run_deps = recording_deps(deps, recorder)
        elif snapshot is not None:
            run_deps = replay_deps(deps, snapshot)
        report = await run_eval(
            run_deps,
            cases,
            filtered=filtered,
            source=source,
            snapshot_sha256=snapshot_sha256,
        )
    finally:
        await close_pipeline_deps(deps)

    write_failed = False
    if record_path is not None:
        # An aborted run is saved too: its searches have already been paid for.
        recorded = recorder.build(
            fingerprint=fingerprint_of(settings), recorded_at=datetime.now(UTC)
        )
        try:
            digest = _write_snapshot(record_path, recorded)
        except OSError:
            # Still print the report below: the run itself cost money.
            err(f"cannot write snapshot {record_path}")
            write_failed = True
        else:
            probes, searches = recorder.counts()
            err(
                f"wrote snapshot {record_path} probes={probes} "
                f"searches={searches} sha256={digest}"
            )

    verdict = score(report)
    out(_Output(verdict=verdict, report=report).model_dump_json(indent=2))
    if write_failed:
        return EXIT_FAILED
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
    mode = runner.add_mutually_exclusive_group()
    mode.add_argument(
        "--record",
        metavar="PATH",
        default=None,
        help="run live and save probe + search results to PATH",
    )
    mode.add_argument(
        "--replay",
        metavar="PATH",
        default=None,
        help="run on a saved snapshot: no Tavily, no live probe",
    )
    runner.add_argument(
        "--force",
        action="store_true",
        help="with --record: overwrite an existing snapshot",
    )
    runner.set_defaults(handler=run)
