"""LG-011 CLI: exit codes and usage handling, without any service."""

from pathlib import Path

import pytest

from leadgen import cli
from leadgen.config.settings import get_settings

_REQUIRED_ENV = {
    "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:hunter2@localhost:1/leadgen",
    "LEADGEN_REDIS__URL": "redis://localhost:1/0",
    "LEADGEN_TAVILY__API_KEY": "tvly-test",
    "LEADGEN_LLM__API_KEY": "sk-test",
    "LEADGEN_EMBEDDING__API_KEY": "sk-test",
    "LEADGEN_QDRANT__URL": "http://localhost:1",
    "LEADGEN_QDRANT__API_KEY": "qdrant-test",
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    get_settings.cache_clear()


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["preflight", "--help"],
        ["contacts", "backfill", "--help"],
        ["index", "drop", "--help"],
        ["budget", "halt", "--help"],
    ],
)
def test_help_needs_no_configuration(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(argv) == 0
    assert "usage: leadgen" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["nope"],
        ["budget", "halt"],
        ["budget", "halt", "--meter", "gold"],
        ["index", "adopt", "--collection", "qualified_leads"],
        ["index", "reindex", "--target", "Bad-Name"],
        ["index", "drop", "--collection", "old_one"],
        ["contacts", "backfill", "--limit", "0"],
        ["contacts", "backfill", "--limit", "5001"],
        ["contacts", "backfill", "--min-score", "11"],
        ["contacts", "backfill", "--run-id", "not-a-uuid"],
    ],
)
def test_bad_usage_exits_2(argv: list[str]) -> None:
    assert cli.main(argv) == 2


def test_missing_configuration_exits_2_and_shows_no_values(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LEADGEN_POSTGRES__DSN", "mysql://u:hunter2@db/x")

    assert cli.main(["budget", "show"]) == 2

    output = capsys.readouterr()
    assert "configuration error" in output.err
    assert "redis: Field required" in output.err
    assert "hunter2" not in output.out + output.err


def test_unreachable_service_exits_1_with_the_error_type_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure(monkeypatch)

    assert cli.main(["budget", "show"]) == 1

    output = capsys.readouterr()
    assert output.err.startswith("error: ")
    assert "localhost" not in output.err
    get_settings.cache_clear()


def test_drop_requires_the_name_twice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _configure(monkeypatch)

    code = cli.main(
        ["index", "drop", "--collection", "old_one", "--confirm", "old_two"]
    )

    assert code == 2
    assert "--confirm" in capsys.readouterr().err
    get_settings.cache_clear()


@pytest.mark.parametrize("limit", ["1", "5000"])
def test_backfill_limit_bounds_are_accepted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], limit: str
) -> None:
    _configure(monkeypatch)

    # Refused for being disabled, so the limit itself was parsed.
    assert cli.main(["contacts", "backfill", "--limit", limit, "--yes"]) == 2

    assert "contacts are disabled" in capsys.readouterr().err
    get_settings.cache_clear()
