"""LG-014 A1 U14-40 and U14-44: Hunter credit math and the /readyz log."""

import logging
from types import SimpleNamespace
from typing import cast

import pytest

from leadgen.api import health
from leadgen.domain.contacts import HUNTER_EMAILS_PER_CREDIT, hunter_search_credits
from leadgen.services.deps import PipelineDeps


@pytest.mark.parametrize(
    ("emails", "credits_"),
    [(0, 0), (1, 1), (3, 1), (10, 1), (11, 2), (25, 3)],
)
def test_hunter_search_credits(emails: int, credits_: int) -> None:
    assert HUNTER_EMAILS_PER_CREDIT == 10
    assert hunter_search_credits(emails) == credits_


def _unreachable_database() -> None:
    raise RuntimeError("postgresql://secret-host")


async def test_a_failed_readiness_check_logs_only_the_exception_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pipeline = cast(
        "PipelineDeps",
        SimpleNamespace(
            settings=SimpleNamespace(api=SimpleNamespace(ready_timeout_s=1.0)),
            session_factory=_unreachable_database,
        ),
    )
    caplog.set_level(logging.WARNING, logger="leadgen.api.health")

    response = await health.readyz(pipeline)

    assert response.status_code == 503
    [record] = [r for r in caplog.records if r.name == "leadgen.api.health"]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "readyz failed: RuntimeError"
    assert record.exc_info is None
    assert "secret-host" not in caplog.text
