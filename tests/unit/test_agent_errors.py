import httpx
import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai import models
from pydantic_ai.exceptions import (
    ModelHTTPError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)

from leadgen.agents.deps import QualificationDeps
from leadgen.agents.errors import translate_agent_errors
from leadgen.agents.models import build_chat_model
from leadgen.agents.qualification import (
    build_qualification_agent,
    run_qualification,
)
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import LLMConfig
from leadgen.domain.errors import UpstreamError


@pytest.mark.parametrize(
    ("status", "retryable"), [(429, True), (503, True), (400, False), (401, False)]
)
async def test_model_http_error(status: int, retryable: bool) -> None:
    with pytest.raises(UpstreamError) as ei:
        async with translate_agent_errors():
            raise ModelHTTPError(status_code=status, model_name="m")
    assert ei.value.service == "llm"
    assert ei.value.retryable is retryable
    assert ei.value.status_code == status


@pytest.mark.parametrize(
    "exc", [TimeoutError(), httpx.ConnectError("boom"), httpx.ReadTimeout("slow")]
)
async def test_network_errors_are_retryable(exc: Exception) -> None:
    with pytest.raises(UpstreamError) as ei:
        async with translate_agent_errors():
            raise exc
    assert ei.value.retryable is True
    assert ei.value.status_code is None
    assert ei.value.error_type == type(exc).__name__


@pytest.mark.parametrize(
    "exc", [UnexpectedModelBehavior("bad"), UsageLimitExceeded("limit")]
)
async def test_non_retryable_errors(exc: Exception) -> None:
    with pytest.raises(UpstreamError) as ei:
        async with translate_agent_errors():
            raise exc
    assert ei.value.retryable is False
    assert ei.value.error_type == type(exc).__name__


async def test_unknown_errors_propagate() -> None:
    with pytest.raises(ValueError, match="mine"):
        async with translate_agent_errors():
            raise ValueError("mine")


async def test_dead_port_is_retryable_upstream_error(
    docs: list[SourceDocument],
) -> None:
    cfg = LLMConfig(
        api_key=SecretStr("sk-test"), base_url=HttpUrl("http://127.0.0.1:1")
    )
    deps = QualificationDeps.from_documents(
        domain="example.com", documents=docs, min_source_quotes=1
    )
    agent = build_qualification_agent(cfg, "prompt")
    with models.override_allow_model_requests(True), pytest.raises(UpstreamError) as ei:
        await run_qualification(agent, model=build_chat_model(cfg), cfg=cfg, deps=deps)
    assert ei.value.service == "llm"
    assert ei.value.retryable is True
