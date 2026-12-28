"""
Taskiq broker wiring and task registration.

Run worker:
    taskiq worker leadgen.workers.broker:broker --ack-type when_executed --max-async-tasks ${LEADGEN_WORKER__MAX_ASYNC_TASKS} --workers 1

Run scheduler (exactly one instance):
    taskiq scheduler leadgen.workers.scheduler:scheduler
"""  # noqa: E501

from typing import TYPE_CHECKING, Any, Final

from taskiq import AsyncBroker
from taskiq_redis import RedisStreamBroker

from leadgen.config.settings import Settings, get_settings
from leadgen.workers.lifecycle import register_lifecycle
from leadgen.workers.middleware import (
    ClassifiedRetryMiddleware,
    TaskLabelsMiddleware,
    TraceContextMiddleware,
)
from leadgen.workers.names import (
    CONTACTS_TIMEOUT_S,
    DISCOVER_TIMEOUT_S,
    INDEX_TIMEOUT_S,
    PURGE_CRON,
    PURGE_TIMEOUT_S,
    QUALIFY_TIMEOUT_S,
    RESEARCH_AGAIN_TIMEOUT_S,
    SWEEP_TIMEOUT_S,
    TASK_CONTACTS,
    TASK_DISCOVER,
    TASK_INDEX,
    TASK_PURGE,
    TASK_QUALIFY,
    TASK_RESEARCH_AGAIN,
    TASK_SWEEP,
    sweep_cron,
)
from leadgen.workers.schedule_source import LeadgenScheduleSource
from leadgen.workers.tasks.contacts import enrich_contacts_task
from leadgen.workers.tasks.discovery import discover_run_task
from leadgen.workers.tasks.indexing import index_lead_task
from leadgen.workers.tasks.purge import purge_contacts_task
from leadgen.workers.tasks.qualification import enrich_and_qualify_task
from leadgen.workers.tasks.research_again import research_again_task
from leadgen.workers.tasks.sweeper import sweep_stale

# redis-py defaults to a 5 s socket timeout, shorter than a blocking XREADGROUP.
# The socket must outlast the block, but never be unbounded: a half-open TCP
# connection would otherwise hang the read forever.
XREAD_SOCKET_MARGIN_S: Final[float] = 5.0


def build_broker(settings: Settings) -> AsyncBroker:
    redis_url = settings.redis.url.get_secret_value()
    schedule_source = LeadgenScheduleSource(url=redis_url)

    # No result backend: nothing in src/ reads task results, so Taskiq falls back
    # to DummyResultBackend and Redis never holds a pickled result (R13, F3).
    new_broker = RedisStreamBroker(
        url=redis_url,
        queue_name=settings.worker.queue_name,
        consumer_group_name=settings.worker.consumer_group,
        idle_timeout=settings.worker.stream_idle_timeout_s * 1000,
        xread_block=settings.worker.xread_block_ms,
        socket_timeout=settings.worker.xread_block_ms / 1000 + XREAD_SOCKET_MARGIN_S,
        maxlen=settings.worker.stream_maxlen,
        approximate=True,
    ).with_middlewares(
        TaskLabelsMiddleware(),
        TraceContextMiddleware(),
        ClassifiedRetryMiddleware(
            settings.worker,
            schedule_source=schedule_source,
        ),
    )
    new_broker.state.schedule_source = schedule_source
    return new_broker


def register_tasks(broker: AsyncBroker, settings: Settings | None = None) -> None:
    cfg = settings if settings is not None else get_settings()

    broker.register_task(
        discover_run_task,
        task_name=TASK_DISCOVER,
        retry_on_error=True,
        max_retries=cfg.worker.max_retries,
        timeout=DISCOVER_TIMEOUT_S,
    )
    broker.register_task(
        enrich_and_qualify_task,
        task_name=TASK_QUALIFY,
        retry_on_error=True,
        max_retries=cfg.worker.max_retries,
        timeout=QUALIFY_TIMEOUT_S,
    )
    broker.register_task(
        research_again_task,
        task_name=TASK_RESEARCH_AGAIN,
        retry_on_error=True,
        max_retries=cfg.worker.max_retries,
        timeout=RESEARCH_AGAIN_TIMEOUT_S,
    )
    broker.register_task(
        index_lead_task,
        task_name=TASK_INDEX,
        retry_on_error=True,
        max_retries=cfg.worker.max_retries,
        timeout=INDEX_TIMEOUT_S,
    )
    broker.register_task(
        enrich_contacts_task,
        task_name=TASK_CONTACTS,
        retry_on_error=True,
        max_retries=cfg.worker.max_retries,
        timeout=CONTACTS_TIMEOUT_S,
    )
    broker.register_task(
        sweep_stale,
        task_name=TASK_SWEEP,
        retry_on_error=False,
        max_retries=cfg.worker.max_retries,
        timeout=SWEEP_TIMEOUT_S,
        schedule=[{"cron": sweep_cron(cfg.sweeper.interval_minutes)}],
    )
    broker.register_task(
        purge_contacts_task,
        task_name=TASK_PURGE,
        retry_on_error=False,
        max_retries=cfg.worker.max_retries,
        timeout=PURGE_TIMEOUT_S,
        schedule=[{"cron": PURGE_CRON}],
    )

    register_lifecycle(broker)


if TYPE_CHECKING:
    broker: AsyncBroker


def __getattr__(name: str) -> Any:
    if name == "broker":
        settings = get_settings()
        built = build_broker(settings)
        register_tasks(built, settings)
        globals()["broker"] = built
        return built
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
