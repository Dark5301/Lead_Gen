import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI
from taskiq import AsyncBroker

from leadgen.api.errors import register_exception_handlers
from leadgen.api.health import router as health_router
from leadgen.api.middleware import MaxBodySizeMiddleware
from leadgen.api.v1.router import router as v1_router
from leadgen.config.settings import Settings, get_settings
from leadgen.config.telemetry import (
    configure_telemetry,
    instrument_app,
    instrument_engine,
)
from leadgen.services.deps import PipelineDeps, build_pipeline_deps, close_pipeline_deps
from leadgen.workers.broker import build_broker, register_tasks

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    pipeline_factory: Callable[..., Awaitable[PipelineDeps]] = build_pipeline_deps,
    broker_factory: Callable[[Settings], AsyncBroker] = build_broker,
) -> FastAPI:
    resolved = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_telemetry(resolved, process="api")
        pipeline = await pipeline_factory(resolved, on_engine=instrument_engine)
        broker: AsyncBroker | None = None
        try:
            broker = broker_factory(resolved)
            register_tasks(broker, resolved)
            await broker.startup()
            app.state.pipeline = pipeline
            app.state.broker = broker
            yield
        finally:
            if broker is not None:
                try:
                    await broker.shutdown()
                except Exception:
                    logger.exception("failed to shut down broker")
            try:
                await close_pipeline_deps(pipeline)
            except Exception:
                logger.exception("failed to close pipeline deps")

    openapi_url = None if resolved.app.environment == "production" else "/openapi.json"
    app = FastAPI(lifespan=lifespan, openapi_url=openapi_url)

    app.add_middleware(
        MaxBodySizeMiddleware, max_body_bytes=resolved.api.max_body_bytes
    )
    register_exception_handlers(app)
    app.include_router(v1_router)
    app.include_router(health_router)
    instrument_app(app)

    return app
