from typing import Final, Literal

import logfire
from fastapi import FastAPI
from logfire import ScrubbingOptions
from sqlalchemy.ext.asyncio import AsyncEngine

from leadgen.config.settings import Settings

_configured: set[str] = set()
PII_SCRUB_PATTERNS: Final[tuple[str, ...]] = (
    "email",
    "full_name",
    "phone",
    "linkedin",
)
_instrumented_engines: set[int] = set()


def configure_telemetry(
    settings: Settings,
    *,
    process: Literal["api", "worker", "scheduler", "cli"],
) -> None:
    if process in _configured:
        return

    if settings.telemetry.logfire_token is None:
        token = None
    else:
        token = settings.telemetry.logfire_token.get_secret_value()

    logfire.configure(
        token=token,
        send_to_logfire=settings.telemetry.send_to_logfire,
        service_name=f"{settings.app.service_name}-{process}",
        environment=settings.app.environment,
        console=False,
        scrubbing=ScrubbingOptions(extra_patterns=PII_SCRUB_PATTERNS),
    )
    logfire.instrument_pydantic_ai(
        include_content=settings.telemetry.capture_llm_content
    )
    # Its spans carry prompts and completions, so it is opt-in with content capture.
    if settings.telemetry.capture_llm_content:
        logfire.instrument_openai()
    logfire.instrument_httpx()
    logfire.instrument_redis()

    _configured.add(process)


def instrument_engine(engine: AsyncEngine) -> None:
    key = id(engine)

    if key in _instrumented_engines:
        return

    # The instrumentation declares sqlalchemy<2.1 and refuses to start on 2.1.
    # No release that logfire accepts lifts that cap yet; drop this when one does.
    logfire.instrument_sqlalchemy(engine=engine.sync_engine, skip_dep_check=True)

    _instrumented_engines.add(key)


def instrument_app(app: FastAPI) -> None:
    logfire.instrument_fastapi(
        app,
        excluded_urls="/healthz,/readyz",
    )
