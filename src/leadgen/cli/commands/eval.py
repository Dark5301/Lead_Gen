"""
``leadgen eval``: run the real pipeline against operator-labelled domains.

Writes nothing to Postgres or Qdrant. It spends Tavily and LLM requests, so it is
a pre-outreach check, not something to run in CI. ``--record`` saves the probe and
Tavily answers to one JSON file; ``--replay`` runs on that file again and spends
only LLM requests.

In ``agent`` mode a snapshot holds the finished research of each company instead
(schema 3), so ``--replay`` runs no research at all. ``leadgen eval research``
compares such a snapshot with the answers a person filled in. It is free as well.

``leadgen eval compare`` reads reports that ``run`` printed and says how often
their verdicts differ on the same evidence. It calls no provider and opens no
database.
"""

import argparse
import contextlib
import hashlib
import os
import re
import tomllib
from collections.abc import Iterable, Sequence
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
from leadgen.domain.schemas import NormalizedDomain, RejectionReason
from leadgen.services.deps import build_pipeline_deps, close_pipeline_deps
from leadgen.services.eval_agent_snapshot import (
    AgentRecorder,
    AgentReplay,
    AgentSnapshot,
    agent_fingerprint_of,
    merge_agent_snapshots,
    read_snapshot,
)
from leadgen.services.eval_compare import (
    ComparedCase,
    EvalComparison,
    FlipRate,
    ReportInput,
    compare_reports,
)
from leadgen.services.eval_research import (
    MATCHES,
    ResearchComparison,
    compare_research,
    load_answer_sheet,
)
from leadgen.services.eval_snapshot import (
    EvalSnapshot,
    SnapshotMergeError,
    SnapshotRecorder,
    coverage_gaps,
    fingerprint_mismatch,
    fingerprint_of,
    merge_snapshots,
    recording_deps,
    replay_deps,
)
from leadgen.services.evaluation import (
    CATEGORIES,
    EvalCase,
    EvalReport,
    EvalSet,
    EvalSource,
    EvalVerdict,
    SnapshotRef,
    coverage_lines,
    llm_line,
    load_eval_set,
    research_lines,
    run_eval,
    score,
)
from leadgen.services.evidence import Gather
from leadgen.utils.domains import normalize_domain

_MAX_GAPS_SHOWN: Final[int] = 10
_DEFAULT_LABELS: Final[str] = "eval/labels.toml"
_DEFAULT_ANSWERS: Final[str] = "eval/research_answers.toml"
_PIN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")


class _Output(BaseModel):
    verdict: EvalVerdict
    report: EvalReport


def _print_errors(exc: ValidationError) -> None:
    """Locations and messages only: never the offending input."""
    for error in exc.errors(
        include_url=False, include_input=False, include_context=False
    ):
        location = ".".join(str(part) for part in error["loc"])
        err(f"  {location}: {error['msg']}" if location else f"  {error['msg']}")


def _can_record(path: Path, *, force: bool) -> bool:
    if path.exists() and not force:
        err(f"snapshot {path} exists; use --force")
        return False
    if not path.parent.is_dir():
        err(f"directory {path.parent} does not exist")
        return False
    return True


def _split_pin(spec: str) -> tuple[str, str | None]:
    """``PATH`` or ``PATH@SHA256``: the second form pins the snapshot's digest."""
    path, separator, pin = spec.rpartition("@")
    if separator and path and _PIN.fullmatch(pin):
        return path, pin
    return spec, None


def _read_snapshot(
    spec: str,
) -> tuple[SnapshotRef, EvalSnapshot | AgentSnapshot] | None:
    """One snapshot file with its digest, or None after reporting why not."""
    path_text, pin = _split_pin(spec)
    path = Path(path_text)
    try:
        raw = path.read_bytes()
    except OSError:
        err(f"cannot read snapshot {path}")
        return None
    digest = hashlib.sha256(raw).hexdigest()
    if pin is not None and digest != pin:
        err(f"snapshot {path} has changed: sha256 is {digest}, expected {pin}")
        return None
    try:
        snapshot = read_snapshot(raw)
    except ValidationError as exc:
        err(f"snapshot {path} is invalid:")
        _print_errors(exc)
        return None
    return SnapshotRef(path=path_text, sha256=digest), snapshot


def _read_snapshots(
    specs: list[str],
) -> tuple[EvalSnapshot | AgentSnapshot, list[SnapshotRef]] | None:
    """The combined snapshot and its parts, or None after reporting why not."""
    refs: list[SnapshotRef] = []
    pages: list[EvalSnapshot] = []
    agent: list[AgentSnapshot] = []
    for spec in specs:
        loaded = _read_snapshot(spec)
        if loaded is None:
            return None
        ref, part = loaded
        refs.append(ref)
        if isinstance(part, AgentSnapshot):
            agent.append(part)
        else:
            pages.append(part)

    if pages and agent:
        err(
            "snapshots cannot be combined: schema 2 (pages mode) and "
            "schema 3 (agent mode) do not mix"
        )
        return None
    try:
        if agent:
            merged, replaced = merge_agent_snapshots(agent)
            if replaced:
                err(
                    "research that was cut short is replaced by a later snapshot: "
                    + ", ".join(replaced)
                )
            return merged, refs
        return (pages[0] if len(pages) == 1 else merge_snapshots(pages)), refs
    except SnapshotMergeError as exc:
        err(f"snapshots cannot be combined: {exc}")
        return None


async def _load_snapshots(
    specs: list[str], settings: Settings, domains: list[NormalizedDomain]
) -> tuple[EvalSnapshot | AgentSnapshot, list[SnapshotRef]] | None:
    """What to replay ``domains`` on, or None after reporting why that won't work."""
    loaded = _read_snapshots(specs)
    if loaded is None:
        return None
    snapshot, refs = loaded

    recorded_in = "agent" if isinstance(snapshot, AgentSnapshot) else "pages"
    if recorded_in != settings.research.mode:
        err(
            f"the snapshot was recorded in {recorded_in} mode, but research.mode is "
            f"{settings.research.mode}"
        )
        return None
    if isinstance(snapshot, AgentSnapshot):
        gaps = AgentReplay(snapshot).gaps(domains)
    else:
        differing = fingerprint_mismatch(snapshot.fingerprint, fingerprint_of(settings))
        if differing:
            err("snapshot does not match settings: " + ", ".join(differing))
            return None
        gaps = await coverage_gaps(snapshot, domains, settings)
    if gaps:
        if len(refs) == 1:
            err(f"snapshot {refs[0].path} does not cover the selected cases:")
        else:
            err("the snapshots do not cover the selected cases:")
        for gap in gaps[:_MAX_GAPS_SHOWN]:
            err(f"  {gap}")
        if len(gaps) > _MAX_GAPS_SHOWN:
            err(f"  ... and {len(gaps) - _MAX_GAPS_SHOWN} more")
        return None

    return snapshot, refs


def _select_domains(eval_set: EvalSet, requested: list[str]) -> list[EvalCase] | None:
    """The cases for ``--domain`` values, or None after reporting why not."""
    wanted: set[str] = set()
    for number, raw in enumerate(requested, start=1):
        normalized = normalize_domain(raw)
        if normalized is None:
            err(f"--domain value {number} is not a valid domain")
            return None
        wanted.add(normalized)
    unknown = sorted(wanted - {case.domain for case in eval_set.cases})
    if unknown:
        err("--domain is not in the labels file: " + ", ".join(unknown))
        return None
    return [case for case in eval_set.cases if case.domain in wanted]


def _write_snapshot(path: Path, snapshot: EvalSnapshot | AgentSnapshot) -> str:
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

    requested: list[str] = args.domain or []
    if requested:
        if args.category is not None or args.limit is not None:
            err("--domain cannot be combined with --category or --limit")
            return EXIT_USAGE
        picked = _select_domains(eval_set, requested)
        if picked is None:
            return EXIT_USAGE
        cases = picked
    else:
        cases = eval_set.select(category=args.category, limit=args.limit)
    if not cases:
        err("no cases selected")
        return EXIT_USAGE
    # --domain always marks the run filtered, even if it names every case.
    filtered = bool(requested) or len(cases) != len(eval_set.cases)

    if args.force and args.record is None:
        err("--force only applies with --record")
        return EXIT_USAGE

    dump_dir: Path | None = None
    if args.dump_rejections is not None:
        dump_dir = Path(args.dump_rejections)
        try:
            dump_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            err(f"cannot create the rejection dump directory {dump_dir}")
            return EXIT_USAGE

    source: EvalSource = "live"
    record_path: Path | None = None
    snapshot: EvalSnapshot | AgentSnapshot | None = None
    refs: list[SnapshotRef] = []
    if args.record is not None:
        source = "record"
        record_path = Path(args.record)
        if not _can_record(record_path, force=args.force):
            return EXIT_USAGE
    elif args.replay is not None:
        source = "replay"
        loaded = await _load_snapshots(
            args.replay, settings, [case.domain for case in cases]
        )
        if loaded is None:
            return EXIT_USAGE
        snapshot, refs = loaded

    version = settings.qualification.prompt_version
    effort = settings.llm.reasoning_effort or "default"
    err(
        f"running {len(cases)} cases with prompt {version} "
        f"model {settings.llm.model} effort {effort} source {source}"
    )
    if settings.research.mode == "agent":
        researcher = settings.research.model or settings.llm.model
        err(f"research by agent with model {researcher}")

    recorder = SnapshotRecorder()
    agent_recorder: AgentRecorder | None = None
    gather: Gather | None = None
    deps = await build_pipeline_deps(settings, prepare_store=False)
    try:
        run_deps = deps
        if isinstance(snapshot, AgentSnapshot):
            gather = AgentReplay(snapshot).gather
        elif record_path is not None and settings.research.mode == "agent":
            agent_recorder = AgentRecorder(deps)
            gather = agent_recorder.gather
        elif record_path is not None:
            run_deps = recording_deps(deps, recorder)
        elif snapshot is not None:
            run_deps = replay_deps(deps, snapshot)
        report = await run_eval(
            run_deps,
            cases,
            filtered=filtered,
            source=source,
            snapshot_sha256=refs[0].sha256 if len(refs) == 1 else None,
            snapshots=refs,
            selected_domains=[case.domain for case in cases] if filtered else None,
            dump_dir=dump_dir,
            gather=gather,
        )
    finally:
        await close_pipeline_deps(deps)

    if dump_dir is not None:
        # Counts only: the dumps hold page text and stay in their directory.
        rejected = sum(outcome.grounding_error for outcome in report.outcomes)
        err(f"rejection dumps written: {rejected} in {dump_dir}")

    write_failed = False
    if record_path is not None:
        # An aborted run is saved too: its searches have already been paid for.
        selection = [case.domain for case in cases]
        recorded: EvalSnapshot | AgentSnapshot
        if agent_recorder is not None:
            recorded = agent_recorder.build(
                fingerprint=agent_fingerprint_of(settings),
                recorded_at=datetime.now(UTC),
                selection=selection,
            )
            kept = agent_recorder.counts()
        else:
            recorded = recorder.build(
                fingerprint=fingerprint_of(settings),
                recorded_at=datetime.now(UTC),
                selection=selection,
            )
            kept = recorder.counts()
        try:
            digest = _write_snapshot(record_path, recorded)
        except OSError:
            # Still print the report below: the run itself cost money.
            err(f"cannot write snapshot {record_path}")
            write_failed = True
        else:
            counts = " ".join(f"{k}={n}" for k, n in kept.items())
            err(f"wrote snapshot {record_path} {counts} sha256={digest}")

    # Stdout stays one JSON document; the same numbers are in the report.
    for line in (*coverage_lines(report), *research_lines(report)):
        err(line)
    err(llm_line(report))
    verdict = score(report)
    out(_Output(verdict=verdict, report=report).model_dump_json(indent=2))
    if write_failed:
        return EXIT_FAILED
    return EXIT_OK if verdict.verdict == "PASS" else EXIT_FAILED


def _read_report(path_text: str) -> ReportInput | None:
    """One printed report, or None after reporting why not."""
    try:
        raw = Path(path_text).read_bytes()
    except OSError:
        err(f"cannot read report {path_text}")
        return None
    try:
        output = _Output.model_validate_json(raw)
    except ValidationError:
        # The path only: the file may hold anything.
        err(f"{path_text} is not a report of this version's eval run")
        return None
    return ReportInput(
        path=path_text, verdict=output.verdict.verdict, report=output.report
    )


def _table(rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return [
        "  " + "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _rate_row(name: str, rate: FlipRate) -> tuple[str, ...]:
    share = "-" if rate.rate is None else f"{rate.rate:.0%}"
    return name, str(rate.comparable), str(rate.flips), share


def _verdict_text(
    status: str, score: int | None, reasons: tuple[RejectionReason, ...] | None
) -> str:
    text = status if score is None else f"{status} {score}"
    return f"{text} ({', '.join(reasons)})" if reasons else text


def _case_rows(cases: Iterable[ComparedCase]) -> list[tuple[str, ...]]:
    return [
        (
            case.domain,
            case.category,
            *(
                _verdict_text(*verdict)
                for verdict in zip(
                    case.statuses, case.scores, case.rejection_reasons, strict=True
                )
            ),
        )
        for case in cases
    ]


def _comparison_lines(result: EvalComparison) -> list[str]:
    lines = ["reports:"]
    lines += _table(
        [
            ("#", "prompt", "model", "effort", "source", "verdict", "path"),
            *(
                (
                    str(number),
                    report.prompt_version,
                    report.llm_model or "-",
                    report.reasoning_effort or "-",
                    report.source,
                    report.verdict,
                    report.path,
                )
                for number, report in enumerate(result.reports, start=1)
            ),
        ]
    )
    lines.append("same evidence:")
    lines += _table(
        [
            ("category", "comparable", "flips", "rate"),
            *(_rate_row(name, rate) for name, rate in result.by_category.items()),
            _rate_row("all", result.overall),
        ]
    )
    sections: list[tuple[str, list[tuple[str, ...]]]] = [
        ("flips:", _case_rows(result.flips)),
        ("ERROR in at least one report:", _case_rows(result.errors)),
        ("changed evidence:", [(d,) for d in result.changed_evidence]),
        (
            "only in some reports:",
            [
                (c.domain, "missing from " + ", ".join(map(str, c.missing_from)))
                for c in result.only_in_some
            ],
        ),
        (
            "category differs:",
            [
                (c.domain, *(k or "-" for k in c.categories))
                for c in result.category_changes
            ],
        ),
    ]
    for heading, rows in sections:
        if rows:
            lines += [heading, *_table(rows)]
    spread = result.largest_steady_spread
    if spread is not None:
        names = f" ({', '.join(spread.domains)})" if spread.domains else ""
        lines.append(f"largest score spread without a flip: {spread.spread}{names}")
    lines.append(f"decided without the model: {result.decided_without_model}")
    return lines


async def compare(args: argparse.Namespace, settings: Settings) -> int:
    paths: list[str] = args.reports
    if len(paths) < 2:
        err("eval compare needs at least two reports")
        return EXIT_USAGE
    inputs: list[ReportInput] = []
    for path in paths:
        loaded = _read_report(path)
        if loaded is None:
            return EXIT_USAGE
        inputs.append(loaded)

    result = compare_reports(inputs)
    for line in _comparison_lines(result):
        err(line)
    out(result.model_dump_json(indent=2))
    return EXIT_OK


def _research_lines(result: ResearchComparison) -> list[str]:
    lines = [f"compared with the answers: {result.companies} companies"]
    lines += _table(
        [
            ("piece", *(name.replace("_", " ") for name in MATCHES)),
            *(
                (piece, *(str(counts[name]) for name in MATCHES))
                for piece, counts in result.by_piece.items()
            ),
        ]
    )
    if result.skipped:
        lines.append("not compared:")
        lines += _table([(c.domain, c.reason) for c in result.skipped])
    return lines


async def research(args: argparse.Namespace, settings: Settings) -> int:
    """Compare recorded research with the answer sheet. Calls nobody."""
    labels, answers = Path(args.labels), Path(args.answers)
    try:
        eval_set = load_eval_set(labels)
        sheet = load_answer_sheet(answers)
    except OSError as exc:
        err(f"cannot read {exc.filename}")
        return EXIT_USAGE
    except tomllib.TOMLDecodeError:
        err("the labels file or the answer sheet is not valid TOML")
        return EXIT_USAGE
    except ValidationError as exc:
        err("the labels file or the answer sheet is invalid:")
        _print_errors(exc)
        return EXIT_USAGE
    unknown = sheet.unknown({case.domain for case in eval_set.cases})
    if unknown:
        err("the answer sheet has companies that are not in the labels file:")
        err("  " + ", ".join(unknown))
        return EXIT_USAGE

    loaded = _read_snapshots(args.replay)
    if loaded is None:
        return EXIT_USAGE
    snapshot, _ = loaded
    if not isinstance(snapshot, AgentSnapshot):
        err("eval research needs a snapshot of agent mode (schema 3)")
        return EXIT_USAGE

    result = compare_research(sheet, snapshot)
    for line in _research_lines(result):
        err(line)
    out(result.model_dump_json(indent=2))
    return EXIT_OK


def register(commands: Subparsers) -> None:
    parser = commands.add_parser(
        "eval",
        help=(
            "score the real pipeline on labelled domains (run spends API credits; "
            "compare is free)"
        ),
    )
    actions = parser.add_subparsers(dest="action", required=True)
    runner = actions.add_parser("run", help="run the labelled cases and print a report")
    runner.add_argument("--labels", required=True, help="path to the labels TOML file")
    runner.add_argument("--category", choices=CATEGORIES, default=None)
    runner.add_argument("--limit", type=int, default=None)
    runner.add_argument(
        "--domain",
        metavar="DOMAIN",
        action="append",
        default=None,
        help="run only this labelled domain (repeatable); never scored",
    )
    mode = runner.add_mutually_exclusive_group()
    mode.add_argument(
        "--record",
        metavar="PATH",
        default=None,
        help="run live and save probe + Tavily answers to PATH",
    )
    mode.add_argument(
        "--replay",
        metavar="PATH[@SHA256]",
        action="append",
        default=None,
        help=(
            "run on a saved snapshot: no Tavily, no live probe. Repeatable: the "
            "snapshots are combined. PATH@SHA256 also checks the file's digest"
        ),
    )
    runner.add_argument(
        "--force",
        action="store_true",
        help="with --record: overwrite an existing snapshot",
    )
    runner.add_argument(
        "--dump-rejections",
        metavar="DIR",
        default=None,
        help=(
            "write DIR/<domain>.json for each answer the output validation "
            "rejected: the submitted quotes next to the text they were checked "
            "against (holds page text; never goes into the report)"
        ),
    )
    runner.set_defaults(handler=run)

    comparer = actions.add_parser(
        "compare",
        help="how often verdicts differ between reports on the same evidence (free)",
    )
    comparer.add_argument(
        "reports",
        metavar="REPORT",
        nargs="+",
        help="a JSON report printed by eval run; give two or more",
    )
    comparer.set_defaults(handler=compare)

    researched = actions.add_parser(
        "research",
        help="compare recorded research with the answers a person filled in (free)",
    )
    researched.add_argument(
        "--replay",
        metavar="PATH[@SHA256]",
        action="append",
        required=True,
        help="a snapshot recorded in agent mode (repeatable: they are combined)",
    )
    researched.add_argument("--labels", default=_DEFAULT_LABELS)
    researched.add_argument("--answers", default=_DEFAULT_ANSWERS)
    researched.set_defaults(handler=research)
