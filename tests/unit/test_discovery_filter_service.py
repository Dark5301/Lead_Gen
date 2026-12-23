"""LG-017-F1 B2: one filter call as discovery makes it. It always fails open."""

import ast
import asyncio
import logging
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from redis.exceptions import ConnectionError as RedisConnectionError

from leadgen.agents.discovery_filter import (
    DISCOVERY_FILTER_OUTPUT_TOOL,
    CandidateResult,
    DiscoveryCandidate,
    build_discovery_filter_agent,
)
from leadgen.config.settings import LLMConfig, Settings, TavilyConfig
from leadgen.domain.schemas import SectorRunRequest
from leadgen.services import discovery
from leadgen.services.budget import Meter
from leadgen.services.deps import PipelineDeps
from leadgen.workers.names import DISCOVER_TIMEOUT_S
from tests.support.infra import UnlimitedBudget
from tests.support.pipeline import make_deps

REQUEST = SectorRunRequest(mode="sector", sector="Bearings", region="Ohio", keywords=[])
RUN_ID = uuid.uuid4()
CANDIDATES = [
    DiscoveryCandidate(
        domain=domain,
        results=(
            CandidateResult(
                f"https://{domain}/", "SECRET-TITLE", f"SECRET-SNIPPET {domain}"
            ),
        ),
    )
    for domain in ("acme.com", "mart.io")
]

type Respond = Callable[[list[ModelMessage], AgentInfo], Any]


class Budget(UnlimitedBudget):
    def __init__(self, exhausted: bool | Exception = False) -> None:
        super().__init__()
        self.exhausted = exhausted
        self.recorded: list[tuple[Meter, int]] = []

    async def record(self, meter: Meter, amount: int = 1) -> None:
        self.recorded.append((meter, amount))

    async def is_exhausted(self, meter: Meter, need: int = 1) -> bool:
        assert meter == "llm"
        if isinstance(self.exhausted, Exception):
            raise self.exhausted
        return self.exhausted


def _answer(args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(DISCOVERY_FILTER_OUTPUT_TOOL, args)])


def _drop_mart(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    evidence = "SECRET-SNIPPET mart.io"
    return _answer(
        {
            "drops": [
                {
                    "candidate_index": 1,
                    "reason": "not_a_distributor",
                    "evidence": evidence,
                }
            ]
        }
    )


def _unavailable(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    raise ModelHTTPError(503, "m", "SECRET-BODY")


def _unusable(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return _answer({"drops": "SECRET-ANSWER"})


def _unusable_then_unavailable() -> Respond:
    calls = 0

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            return _unusable(messages, info)
        return _unavailable(messages, info)

    return respond


async def _hang(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    await asyncio.sleep(30)
    raise AssertionError("not reached")


def _crash(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    raise KeyError("SECRET-KEY")


def _deps(
    cfg: LLMConfig, respond: Respond, budget: Budget, *, agent: bool = True
) -> PipelineDeps:
    return make_deps(
        Settings.model_construct(llm=cfg),
        cast("Any", None),
        model=FunctionModel(respond),
        budget=budget,
        discovery_filter_agent=(
            build_discovery_filter_agent(cfg, "prompt") if agent else None
        ),
    )


def _state() -> discovery._SectorSearch:
    return discovery._SectorSearch(run_id=RUN_ID, plans=2)


@pytest.fixture(autouse=True)
def _capture(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)


def _own(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name == discovery.__name__
    ]


async def test_a_drop_is_marked_counted_and_logged(
    cfg: LLMConfig, caplog: pytest.LogCaptureFixture
) -> None:
    budget, state = Budget(), _state()

    dropped = await discovery._drop_unfit(
        _deps(cfg, _drop_mart, budget), REQUEST, state, CANDIDATES
    )

    assert dropped == 1
    assert state.dropped == {"mart.io": "not_a_distributor"}
    assert state.seen == {"mart.io"}
    assert state.filter_failed == 0
    assert budget.recorded == [("llm", 1)]
    assert _own(caplog) == [
        (
            logging.INFO,
            f"discovery candidate dropped run_id={RUN_ID} domain=mart.io "
            "reason=not_a_distributor",
        )
    ]
    assert "SECRET" not in caplog.text


@pytest.mark.parametrize(
    ("respond", "reason", "recorded"),
    [
        (_unavailable, "ModelHTTPError", 1),
        (_hang, "TimeoutError", 1),
        (_unusable, "UnexpectedModelBehavior", 3),
        (_unusable_then_unavailable(), "ModelHTTPError", 1),
        (_crash, "KeyError", 1),
    ],
    ids=["http", "timeout", "unusable", "unusable-then-http", "unexpected"],
)
async def test_a_failed_call_keeps_everything_and_is_counted(
    cfg: LLMConfig,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    respond: Respond,
    reason: str,
    recorded: int,
) -> None:
    if reason == "TimeoutError":
        monkeypatch.setattr(discovery, "DISCOVERY_FILTER_TIMEOUT_S", 0.05)
    budget, state = Budget(), _state()

    dropped = await discovery._drop_unfit(
        _deps(cfg, respond, budget), REQUEST, state, CANDIDATES
    )

    assert dropped == 0
    assert state.dropped == {}
    assert state.seen == set()
    assert state.filter_failed == 1
    assert budget.recorded == [("llm", recorded)]
    assert _own(caplog) == [_skipped(reason)]
    assert "SECRET" not in caplog.text


def _skipped(reason: str) -> tuple[int, str]:
    return (
        logging.WARNING,
        f"discovery filter skipped run_id={RUN_ID} round=2 reason={reason}",
    )


@pytest.mark.parametrize(
    ("exhausted", "agent", "reason"),
    [
        (True, True, "budget"),
        (RedisConnectionError("SECRET-HOST"), True, "redis"),
        (False, False, "no_agent"),
    ],
)
async def test_a_call_never_made_keeps_everything_and_costs_nothing(
    cfg: LLMConfig,
    caplog: pytest.LogCaptureFixture,
    exhausted: bool | Exception,
    agent: bool,
    reason: str,
) -> None:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise AssertionError("the model must not be called")

    budget, state = Budget(exhausted), _state()

    dropped = await discovery._drop_unfit(
        _deps(cfg, respond, budget, agent=agent), REQUEST, state, CANDIDATES
    )

    assert dropped == 0
    assert state.filter_failed == 1
    assert budget.recorded == []
    assert _own(caplog) == [_skipped(reason)]
    assert "SECRET" not in caplog.text


async def test_waiting_for_the_semaphore_is_inside_the_timeout_and_free(
    cfg: LLMConfig, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discovery, "DISCOVERY_FILTER_TIMEOUT_S", 0.05)
    budget, state = Budget(), _state()
    deps = _deps(cfg, _drop_mart, budget)

    async with deps.llm_semaphore, deps.llm_semaphore:
        assert await discovery._drop_unfit(deps, REQUEST, state, CANDIDATES) == 0

    assert budget.recorded == []
    assert _own(caplog) == [_skipped("TimeoutError")]


async def test_nothing_to_judge_makes_no_call_and_is_no_failure(
    cfg: LLMConfig, caplog: pytest.LogCaptureFixture
) -> None:
    budget, state = Budget(RedisConnectionError()), _state()

    assert (
        await discovery._drop_unfit(_deps(cfg, _crash, budget), REQUEST, state, []) == 0
    )

    assert state.filter_failed == 0
    assert budget.recorded == []
    assert _own(caplog) == []


async def test_a_cancellation_propagates_and_is_counted(cfg: LLMConfig) -> None:
    budget, state = Budget(), _state()
    deps = _deps(cfg, _hang, budget)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await discovery._drop_unfit(deps, REQUEST, state, CANDIDATES)

    # The outer timeout, not the filter's own: this was no failed-open round.
    assert state.filter_failed == 0
    assert budget.recorded == [("llm", 1)]


@pytest.mark.parametrize("request_timeout_s", [120.0, 300.0])
def test_a_run_with_the_filter_fits_the_task_timeout(request_timeout_s: float) -> None:
    cfg = LLMConfig(api_key=SecretStr("test-key"), request_timeout_s=request_timeout_s)
    planning = (1 + cfg.agent_retries) * cfg.request_timeout_s
    search = TavilyConfig.model_fields["timeout_s"].default + 5
    slow_first_round = planning + search + discovery.DISCOVERY_FILTER_TIMEOUT_S
    # Whatever the first round took, the last follow-up starts before the cutoff.
    # A first round slower than the cutoff is never followed by another one.
    late_follow_up = (
        discovery.DISCOVERY_FOLLOWUP_CUTOFF_S
        + discovery.DISCOVERY_FOLLOWUP_ROUND_TIMEOUT_S
    )

    assert discovery.DISCOVERY_FILTER_TIMEOUT_S == 150.0
    assert max(slow_first_round, late_follow_up) < DISCOVER_TIMEOUT_S


def test_discovery_logs_only_ids_domains_counts_and_reasons() -> None:
    allowed = {
        "state.run_id",
        "state.plans",
        "verdict",
        "domain",
        "reason",
        "len(state.new)",
        "len(state.known) - len(state.new)",
        "state.searches",
        "state.searches_failed",
        "stop",
        "state.dropped_for('not_a_distributor')",
        "state.dropped_for('outside_region')",
        "state.filter_failed",
    }
    logged = [
        ast.unparse(arg)
        for node in ast.walk(ast.parse(Path(discovery.__file__).read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and ast.unparse(node.func.value) == "_logger"
        for arg in node.args[1:]
    ]
    assert logged
    assert set(logged) <= allowed
