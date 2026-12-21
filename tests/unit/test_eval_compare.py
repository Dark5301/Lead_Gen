"""LG-017 S1: how steady verdicts are between eval reports."""

import json
from pathlib import Path
from typing import Any

import pytest

import leadgen.cli.commands.eval as eval_command
from leadgen import cli
from leadgen.config.settings import get_settings
from leadgen.services.eval_compare import (
    EvalComparison,
    FlipRate,
    ReportInput,
    compare_reports,
)
from leadgen.services.evaluation import CATEGORY_EXPECTATION, EvalReport

_SAME = "a" * 64
_OTHER = "b" * 64
_SENTINEL = "PRIVATE-REPORT-TEXT"


def _case(
    domain: str,
    status: str = "QUALIFIED",
    score: int | None = 7,
    *,
    category: str = "positive_target",
    sha: str | None = _SAME,
    error_type: str | None = None,
) -> dict[str, Any]:
    expected, expected_error = CATEGORY_EXPECTATION[category]  # type: ignore[index]
    return {
        "domain": domain,
        "category": category,
        "expected": expected,
        "expected_error_type": expected_error,
        "reviewed": True,
        "status": status,
        "error_type": error_type,
        "score": score,
        "quotes_total": 0,
        "quotes_first_party": 0,
        "company_name": None,
        "context_sha256": sha,
    }


def _error(domain: str, **fields: Any) -> dict[str, Any]:
    return _case(domain, "ERROR", None, sha=None, error_type="UpstreamError", **fields)


def _parked(domain: str, error_type: str = "ParkedDomain") -> dict[str, Any]:
    return _case(
        domain, "FAILED", None, category="parked", sha=None, error_type=error_type
    )


def _report(*cases: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "prompt_version": "v4",
        "cases_planned": len(cases),
        "filtered": False,
        "outcomes": list(cases),
        "tavily_credits": 0,
        "llm_requests": 0,
        "source": "replay",
        "llm_model": "openai:model-a",
        "reasoning_effort": "none",
    }
    return fields | overrides


def _compare(*reports: dict[str, Any]) -> EvalComparison:
    return compare_reports(
        [
            ReportInput(
                path=f"r{n}.json", verdict="FAIL", report=EvalReport.model_validate(r)
            )
            for n, r in enumerate(reports, start=1)
        ]
    )


def test_steady_verdicts_have_no_flips() -> None:
    result = _compare(
        _report(_case("a.com", score=7), _case("b.com", "DISQUALIFIED", 3)),
        _report(_case("b.com", "DISQUALIFIED", 5), _case("a.com", score=8)),
    )

    assert result.overall == FlipRate(comparable=2, flips=0, rate=0.0)
    assert result.flips == ()
    assert result.largest_steady_spread is not None
    assert result.largest_steady_spread.spread == 2
    assert result.largest_steady_spread.domains == ("b.com",)


def test_one_flip_among_three_reports() -> None:
    steady = _case("s.com", "DISQUALIFIED", 3, category="directory")

    result = _compare(
        _report(_case("a.com", score=7), _case("b.com"), steady),
        _report(_case("a.com", "DISQUALIFIED", 6), _case("b.com"), steady),
        _report(_case("a.com", score=9), _case("b.com"), steady),
    )

    assert result.overall.flips == 1
    assert result.overall.rate == pytest.approx(1 / 3)
    assert result.by_category == {
        "positive_target": FlipRate(comparable=2, flips=1, rate=0.5),
        "directory": FlipRate(comparable=1, flips=0, rate=0.0),
    }
    (flip,) = result.flips
    assert flip.domain == "a.com"
    assert flip.statuses == ("QUALIFIED", "DISQUALIFIED", "QUALIFIED")
    assert flip.scores == (7, 6, 9)
    # The spread of a flipped case is not counted.
    assert result.largest_steady_spread is not None
    assert result.largest_steady_spread.spread == 0
    assert result.largest_steady_spread.domains == ()


@pytest.mark.parametrize(
    "later",
    [
        _case("a.com", "DISQUALIFIED", 3, sha=_OTHER),
        _case("a.com", "FAILED", None, sha=None, error_type="NoEvidence"),
    ],
    ids=["another-hash", "no-hash"],
)
def test_changed_evidence_is_listed_and_never_a_flip(later: dict[str, Any]) -> None:
    result = _compare(_report(_case("a.com")), _report(later))

    assert result.changed_evidence == ("a.com",)
    assert result.flips == ()
    assert result.overall == FlipRate(comparable=0, flips=0, rate=None)
    assert result.by_category == {}
    assert result.largest_steady_spread is None


def test_cases_decided_without_the_model_are_only_counted() -> None:
    result = _compare(
        _report(_parked("p.com"), _parked("q.com")),
        _report(_parked("p.com"), _parked("q.com", "SiteUnreachable")),
    )

    assert result.decided_without_model == 1
    # Failing for another reason means the site changed.
    assert result.changed_evidence == ("q.com",)


def test_an_error_is_listed_as_an_error_not_as_a_flip_or_changed_evidence() -> None:
    result = _compare(
        _report(_case("a.com"), _error("b.com"), _case("c.com")),
        _report(_error("a.com"), _error("b.com"), _case("c.com")),
    )

    assert [(e.domain, e.statuses) for e in result.errors] == [
        ("a.com", ("QUALIFIED", "ERROR")),
        ("b.com", ("ERROR", "ERROR")),
    ]
    assert result.errors[0].scores == (7, None)
    assert result.changed_evidence == ()
    assert result.decided_without_model == 0
    assert result.overall == FlipRate(comparable=1, flips=0, rate=0.0)


def test_cases_missing_from_a_report_are_listed() -> None:
    result = _compare(
        _report(_case("a.com"), _case("old.com")),
        _report(_case("a.com")),
        _report(_case("new.com"), _case("a.com")),
    )

    assert [(c.domain, c.missing_from) for c in result.only_in_some] == [
        ("new.com", (1, 2)),
        ("old.com", (2, 3)),
    ]
    assert result.overall.comparable == 1


def test_the_last_report_decides_the_category() -> None:
    result = _compare(
        _report(_case("a.com"), _case("b.com"), _case("gone.com")),
        _report(_case("a.com", category="too_big"), _case("b.com")),
    )

    assert result.by_category == {
        "positive_target": FlipRate(comparable=1, flips=0, rate=0.0),
        "too_big": FlipRate(comparable=1, flips=0, rate=0.0),
    }
    (change,) = result.category_changes
    assert change.domain == "a.com"
    assert change.categories == ("positive_target", "too_big")


def test_reports_of_different_models_and_prompts_are_compared() -> None:
    result = _compare(
        _report(_case("a.com")),
        _report(
            _case("a.com"),
            prompt_version="v3",
            llm_model=None,
            reasoning_effort=None,
            source="record",
        ),
    )

    assert [r.model_dump() for r in result.reports] == [
        {
            "path": "r1.json",
            "prompt_version": "v4",
            "llm_model": "openai:model-a",
            "reasoning_effort": "none",
            "source": "replay",
            "verdict": "FAIL",
        },
        {
            "path": "r2.json",
            "prompt_version": "v3",
            "llm_model": None,
            "reasoning_effort": None,
            "source": "record",
            "verdict": "FAIL",
        },
    ]


def test_fewer_than_two_reports_cannot_be_compared() -> None:
    with pytest.raises(ValueError, match="at least two"):
        _compare(_report(_case("a.com")))


# --- CLI ---------------------------------------------------------------------


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    for key, value in {
        "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:p@localhost:1/leadgen",
        "LEADGEN_REDIS__URL": "redis://localhost:1/0",
        "LEADGEN_TAVILY__API_KEY": "tvly-test",
        "LEADGEN_LLM__API_KEY": "sk-test",
        "LEADGEN_EMBEDDING__API_KEY": "sk-test",
        "LEADGEN_QDRANT__URL": "http://localhost:1",
        "LEADGEN_QDRANT__API_KEY": "qdrant-test",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()

    async def forbidden(*_a: object, **_k: object) -> None:
        raise AssertionError("eval compare must not build the pipeline")

    monkeypatch.setattr(eval_command, "build_pipeline_deps", forbidden)
    return tmp_path


def _write(path: Path, *cases: dict[str, Any]) -> str:
    # No Batch 2 fields: what a report from before LG-017 looks like.
    verdict = {"verdict": "PASS", "criteria": [], "reasons": []}
    document = {"verdict": verdict, "report": _report(*cases)}
    path.write_text(json.dumps(document), encoding="utf-8")
    return str(path)


def test_compare_prints_json_and_a_table_and_exits_0_with_flips(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _write(
        reports / "a.json",
        _case("flip.com"),
        _error("err.com"),
        _case("moved.com"),
        _parked("p.com"),
        _case("gone.com"),
        _case("s.com", "DISQUALIFIED", 3),
    )
    second = _write(
        reports / "b.json",
        _case("flip.com", "DISQUALIFIED", 6, category="too_big"),
        _case("err.com"),
        _case("moved.com", sha=_OTHER),
        _parked("p.com"),
        _case("s.com", "DISQUALIFIED", 4),
    )

    assert cli.main(["eval", "compare", first, second]) == 0

    captured = capsys.readouterr()
    result = EvalComparison.model_validate_json(captured.out)
    assert [r.path for r in result.reports] == [first, second]
    assert result.overall == FlipRate(comparable=2, flips=1, rate=0.5)
    table = [line.split() for line in captured.err.splitlines()]
    assert ["1", "v4", "openai:model-a", "none", "replay", "PASS", first] in table
    assert ["all", "2", "1", "50%"] in table
    assert ["flip.com", "too_big", "QUALIFIED", "7", "DISQUALIFIED", "6"] in table
    assert ["err.com", "positive_target", "ERROR", "QUALIFIED", "7"] in table
    assert ["moved.com"] in table
    assert ["gone.com", "missing", "from", "2"] in table
    assert ["flip.com", "positive_target", "too_big"] in table
    assert "largest score spread without a flip: 1 (s.com)" in captured.err
    assert "decided without the model: 1" in captured.err


def test_a_flip_shows_its_reasons_next_to_an_older_report(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The first file has none of the LG-017 S2 fields.
    old = _write(reports / "old.json", _case("flip.com"))
    new = _write(
        reports / "new.json",
        _case("flip.com", "DISQUALIFIED", 6)
        | {
            "business_type": "distributor",
            "stated_employees": 900,
            "stated_locations": None,
            "rejection_reasons": ["too_big", "low_score"],
        },
    )

    assert cli.main(["eval", "compare", old, new]) == 0

    captured = capsys.readouterr()
    (flip,) = EvalComparison.model_validate_json(captured.out).flips
    assert flip.rejection_reasons == (None, ("too_big", "low_score"))
    (row,) = [line for line in captured.err.splitlines() if "flip.com" in line]
    assert row.split("  ")[-1].strip() == "DISQUALIFIED 6 (too_big, low_score)"


def test_nothing_comparable_is_not_an_error(
    reports: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _write(reports / "a.json", _case("a.com"))
    second = _write(reports / "b.json", _case("b.com"))

    assert cli.main(["eval", "compare", first, second]) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out)["overall"]["rate"] is None
    assert ["all", "0", "0", "-"] in [x.split() for x in captured.err.splitlines()]


@pytest.mark.parametrize("count", [0, 1])
def test_fewer_than_two_files_exits_2(
    reports: Path, capsys: pytest.CaptureFixture[str], count: int
) -> None:
    paths = [_write(reports / "a.json", _case("a.com"))][:count]

    assert cli.main(["eval", "compare", *paths]) == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("name", ["missing.json", "."])
def test_an_unreadable_file_exits_2(
    reports: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    good = _write(reports / "a.json", _case("a.com"))

    assert cli.main(["eval", "compare", good, name]) == 2

    captured = capsys.readouterr()
    assert f"cannot read report {name}" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    "content",
    [
        _SENTINEL.encode(),
        json.dumps({"schema_version": 2, "body": _SENTINEL}).encode(),
        json.dumps({"verdict": _SENTINEL, "report": {_SENTINEL: 1}}).encode(),
        b"\xff\xfe" + _SENTINEL.encode(),
        b"",
    ],
    ids=["text", "other-json", "wrong-fields", "not-utf8", "empty"],
)
def test_a_file_that_is_not_a_report_exits_2_without_echoing_it(
    reports: Path, capsys: pytest.CaptureFixture[str], content: bytes
) -> None:
    good = _write(reports / "a.json", _case("a.com"))
    bad = reports / "bad.json"
    bad.write_bytes(content)

    assert cli.main(["eval", "compare", good, str(bad)]) == 2

    captured = capsys.readouterr()
    assert f"{bad} is not a report" in captured.err
    assert _SENTINEL not in captured.out + captured.err
    assert captured.out == ""


def test_the_help_describes_compare(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eval", "--help"]) == 0
    assert "compare" in capsys.readouterr().out
    assert cli.main(["eval", "compare", "--help"]) == 0
    assert "two or more" in capsys.readouterr().out
