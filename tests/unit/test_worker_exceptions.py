import asyncio
import uuid

import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from leadgen.domain.errors import DomainError, LeadNotFoundError, UpstreamError
from leadgen.domain.schemas import SeedRunRequest
from leadgen.workers.exceptions import TerminalTaskError, is_retryable


def _make_validation_error() -> ValidationError:
    try:
        SeedRunRequest.model_validate({})
    except ValidationError as exc:
        return exc
    raise AssertionError("expected ValidationError")


def test_terminal_task_error_hides_cause_message() -> None:
    cause = ValueError("sensitive api key leak")
    err = TerminalTaskError("qualification", "ValueError")
    err.__cause__ = cause

    assert err.stage == "qualification"
    assert err.error_type == "ValueError"
    assert str(err) == "terminal task failure in qualification: ValueError"
    assert "sensitive api key leak" not in str(err)


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            UpstreamError(
                service="tavily",
                retryable=True,
                status_code=503,
                error_type="ServiceUnavailable",
            ),
            True,
        ),
        (
            UpstreamError(
                service="llm",
                retryable=False,
                status_code=400,
                error_type="BadRequest",
            ),
            False,
        ),
        (OperationalError("SELECT 1", {}, RuntimeError("conn reset")), True),
        (
            DBAPIError(
                "SELECT 1",
                {},
                RuntimeError("closed"),
                connection_invalidated=True,
            ),
            True,
        ),
        (
            DBAPIError(
                "SELECT 1",
                {},
                RuntimeError("syntax"),
                connection_invalidated=False,
            ),
            False,
        ),
        (IntegrityError("INSERT", {}, RuntimeError("duplicate")), False),
        (TimeoutError("timed out"), True),
        (RedisConnectionError("redis down"), True),
        (TerminalTaskError("indexing", "RuntimeError"), False),
        (DomainError("domain error"), False),
        (LeadNotFoundError(uuid.uuid4()), False),
        (_make_validation_error(), False),
        (RuntimeError("boom"), False),
        (ValueError("bad input"), False),
        (asyncio.CancelledError(), False),
    ],
)
def test_is_retryable_truth_table(exc: BaseException, expected: bool) -> None:
    assert is_retryable(exc) is expected
