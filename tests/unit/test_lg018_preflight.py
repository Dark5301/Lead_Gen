"""LG-018 B3: preflight --only, the retry probe and the two embeddings."""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai import models

from leadgen import cli
from leadgen.cli.commands import preflight
from leadgen.config.settings import Settings, get_settings
from tests.support.chat import Json, serve_chat, tool_answer

_ENV = {
    "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:hunter2@localhost:1/leadgen",
    "LEADGEN_REDIS__URL": "redis://localhost:1/0",
    "LEADGEN_TAVILY__API_KEY": "tvly-test",
    "LEADGEN_LLM__API_KEY": "sk-llm-secret",
    "LEADGEN_LLM__MODEL": "openai:gemini-helium",
    "LEADGEN_LLM__BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "LEADGEN_LLM__TEMPERATURE": "null",
    "LEADGEN_LLM__REASONING_EFFORT": "high",
    "LEADGEN_LLM__REQUEST_TIMEOUT_S": "300",
    "LEADGEN_EMBEDDING__API_KEY": "sk-embed-secret",
    "LEADGEN_EMBEDDING__DIMENSION": "64",
    "LEADGEN_QDRANT__URL": "http://localhost:1",
    "LEADGEN_QDRANT__API_KEY": "qdrant-test",
}
_OK = tool_answer("submit_probe", '{"ok": true}', signature="SIGNATURE")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    for key, value in _ENV.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Which services a run opened; every one of them fails."""
    names: list[str] = []

    def refuse(name: str) -> Any:
        def build(*_args: object, **_kwargs: object) -> Any:
            names.append(name)
            raise ConnectionError(name)

        return build

    for name in ("database", "redis_client", "vector_store", "build_embedder"):
        monkeypatch.setattr(preflight, name, refuse(name))
    return names


# --- --only ----------------------------------------------------------------------


def test_only_chat_opens_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
    opened: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    serve_chat(monkeypatch, [_OK] * 3)

    assert cli.main(["preflight", "--only", "chat"]) == 0

    assert opened == []
    assert capsys.readouterr().out.splitlines() == [
        "host  llm: generativelanguage.googleapis.com",
        "host  embedding: api.openai.com",
        "ok    chat: model=openai:gemini-helium effort=high tool_call=ok retry=ok",
    ]


def test_only_is_repeatable_and_keeps_the_usual_order(
    opened: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["preflight", "--only", "redis", "--only", "postgres"]) == 1

    assert opened == ["database", "redis_client"]
    assert [line.split()[:2] for line in capsys.readouterr().out.splitlines()[2:]] == [
        ["FAIL", "postgres:"],
        ["FAIL", "redis:"],
    ]


def test_without_only_every_check_runs(
    monkeypatch: pytest.MonkeyPatch, opened: list[str]
) -> None:
    bodies = serve_chat(monkeypatch, [_OK] * 3)

    assert cli.main(["preflight"]) == 1

    assert opened == ["database", "redis_client", "build_embedder", "vector_store"]
    assert len(bodies) == 3


@pytest.mark.parametrize(
    "argv",
    [
        ["--only", "chat", "--skip-chat"],
        ["--only", "redis", "--only", "chat", "--skip-chat"],
        ["--only", "tavily"],
        ["--only"],
    ],
)
def test_bad_combinations_are_refused(opened: list[str], argv: list[str]) -> None:
    assert cli.main(["preflight", *argv]) == 2
    assert opened == []


def test_skip_chat_with_another_check_is_fine(opened: list[str]) -> None:
    assert cli.main(["preflight", "--only", "redis", "--skip-chat"]) == 1
    assert opened == ["redis_client"]


# --- chat: a retry works ----------------------------------------------------------


def _chat(
    monkeypatch: pytest.MonkeyPatch, answers: Sequence[Json | int]
) -> tuple[int, list[Json]]:
    bodies = serve_chat(monkeypatch, answers)
    return cli.main(["preflight", "--only", "chat"]), bodies


def test_the_retry_probe_sends_the_rejected_answer_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, (probe, first, second) = _chat(monkeypatch, [_OK] * 3)

    assert code == 0
    assert probe["max_completion_tokens"] == first["max_completion_tokens"] == 50_064
    assert first["tool_choice"] == "required"
    assert "SIGNATURE" not in json.dumps(first)
    assert "SIGNATURE" in json.dumps(second["messages"])


_TEXT: Json = {
    **_OK,
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "PRIVATE-PROVIDER-DETAIL"},
        }
    ],
}


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        ([400], "ToolCallRejected (status=400)"),
        ([_OK, _OK, 400], "RetryRejected (status=400)"),
        ([_OK, _OK, 503], "ModelHTTPError (status=503)"),
        ([_OK, 400], "ModelHTTPError (status=400)"),
        ([_OK, _OK, _TEXT], "UnexpectedModelBehavior (status=None)"),
    ],
    ids=["probe", "retry", "unavailable", "first-answer", "no-second-call"],
)
def test_a_failure_is_named_without_the_provider_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answers: list[Json | int],
    reason: str,
) -> None:
    code, bodies = _chat(monkeypatch, answers)

    assert code == 1
    assert len(bodies) == len(answers) <= 3
    output = capsys.readouterr()
    assert output.out.splitlines()[-1] == f"FAIL  chat: llm upstream error: {reason}"
    assert "PRIVATE-PROVIDER-DETAIL" not in output.out + output.err


# --- embeddings: two texts, two vectors, in order -----------------------------------


class _Embedder:
    def __init__(self, pair: list[list[float]], alone: list[float]) -> None:
        self.pair = pair
        self.alone = alone
        self.calls: list[list[str]] = []
        self.closed = False

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return self.pair if len(texts) == 2 else [self.alone]

    async def aclose(self) -> None:
        self.closed = True


_A, _B = [1.0, 0.0] * 32, [0.0, 1.0] * 32
# The same text does not give exactly the same numbers twice.
_NEAR_B = [0.01, 0.99] * 32


@pytest.mark.parametrize(
    ("pair", "alone", "calls", "line"),
    [
        ([_A, _B], _NEAR_B, 2, "ok    embeddings: model="),
        ([_B, _A], _NEAR_B, 2, "FAIL  embeddings: embeddings upstream error: Order"),
        ([_A, _B], [0.5] * 64, 2, "FAIL  embeddings: embeddings upstream error: Order"),
        ([_A, _A], _A, 1, "FAIL  embeddings: embeddings upstream error: Identical"),
    ],
    ids=["in-order", "swapped", "undecided", "merged"],
)
def test_the_embeddings_check_proves_the_order(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pair: list[list[float]],
    alone: list[float],
    calls: int,
    line: str,
) -> None:
    fake = _Embedder(pair, alone)
    monkeypatch.setattr(preflight, "build_embedder", lambda _cfg: fake)

    code = cli.main(["preflight", "--only", "embeddings"])

    assert code == (0 if line.startswith("ok") else 1)
    assert capsys.readouterr().out.splitlines()[-1].startswith(line)
    assert len(fake.calls) == calls
    assert len(set(fake.calls[0])) == 2
    assert fake.calls[1:] in ([], [fake.calls[0][1:]])
    assert fake.closed


def test_the_settings_of_this_file_are_valid() -> None:
    assert Settings(_env_file=None).llm.reasoning_effort == "high"
