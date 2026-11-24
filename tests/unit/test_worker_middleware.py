from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from taskiq import (
    BrokerMessage,
    InMemoryBroker,
    NoResultError,
    TaskiqMessage,
    TaskiqResult,
)
from taskiq.abc.schedule_source import ScheduleSource

from leadgen.config.settings import WorkerConfig
from leadgen.domain.errors import UpstreamError
from leadgen.workers.exceptions import TerminalTaskError
from leadgen.workers.middleware import (
    ClassifiedRetryMiddleware,
    TaskLabelsMiddleware,
    TraceContextMiddleware,
    current_attempt,
    is_last_attempt,
)


def _make_message(
    *,
    task_name: str = "leadgen.enrich_and_qualify",
    labels: dict[str, Any] | None = None,
) -> TaskiqMessage:
    return TaskiqMessage(
        task_id="msg-1",
        task_name=task_name,
        labels=labels if labels is not None else {},
        args=["00000000-0000-0000-0000-000000000001"],
        kwargs={},
    )


def _make_result() -> TaskiqResult[Any]:
    return TaskiqResult(
        is_err=True,
        return_value=None,
        execution_time=0.01,
    )


def test_attempt_helpers() -> None:
    assert current_attempt(_make_message()) == 0
    assert current_attempt(_make_message(labels={"_retries": "2"})) == 2
    assert is_last_attempt(_make_message(labels={"_retries": 3}), 5) is False
    assert is_last_attempt(_make_message(labels={"_retries": 4}), 5) is True


async def test_classified_retry_middleware_retries_only_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = InMemoryBroker()

    async def _noop(subject_id: str) -> None:
        return None

    broker.register_task(_noop, task_name="leadgen.enrich_and_qualify")

    kicked: list[BrokerMessage] = []

    async def _capture_kick(message: BrokerMessage) -> None:
        kicked.append(message)

    monkeypatch.setattr(broker, "kick", _capture_kick)

    mw = ClassifiedRetryMiddleware(
        WorkerConfig(
            max_retries=5,
            retry_base_delay_s=1.0,
            retry_max_delay_s=30.0,
            retry_jitter=False,
        )
    )
    mw.set_broker(broker)

    msg = _make_message(labels={"retry_on_error": True, "max_retries": 5})
    result = _make_result()
    await mw.on_error(msg, result, TimeoutError("boom"))
    assert len(kicked) == 1
    assert isinstance(result.error, NoResultError)

    kicked.clear()
    non_retryable_result = _make_result()
    await mw.on_error(
        _make_message(labels={"retry_on_error": True, "max_retries": 5}),
        non_retryable_result,
        TerminalTaskError("qualification", "ValueError"),
    )
    await mw.on_error(
        _make_message(labels={"retry_on_error": True, "max_retries": 5}),
        non_retryable_result,
        UpstreamError(
            service="llm",
            retryable=False,
            status_code=400,
            error_type="BadRequest",
        ),
    )
    assert kicked == []


def test_trace_context_middleware_propagates_and_records_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        trace,
        "get_tracer",
        lambda *args, **kwargs: provider.get_tracer(*args, **kwargs),
    )

    mw = TraceContextMiddleware()
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("api.request") as parent:
        msg = _make_message()
        mw.pre_send(msg)
        assert "traceparent" in msg.labels

    mw.pre_execute(msg)
    active_span_ctx = trace.get_current_span().get_span_context()
    assert active_span_ctx.trace_id == parent.get_span_context().trace_id
    mw.post_execute(msg, _make_result())

    err_msg = _make_message(task_name="leadgen.index_lead")
    err_msg.task_id = "msg-2"
    mw.pre_execute(err_msg)
    mw.on_error(err_msg, _make_result(), RuntimeError("qdrant down"))

    spans = exporter.get_finished_spans()
    consumer_spans = [s for s in spans if s.kind == SpanKind.CONSUMER]
    assert len(consumer_spans) == 2

    ok_span, err_span = consumer_spans
    assert ok_span.name == "taskiq leadgen.enrich_and_qualify"
    assert ok_span.parent is not None
    assert ok_span.parent.span_id == parent.get_span_context().span_id
    assert ok_span.attributes is not None
    assert ok_span.attributes["messaging.system"] == "taskiq"
    assert ok_span.attributes["messaging.message.id"] == "msg-1"

    assert err_span.status.status_code == StatusCode.ERROR
    assert any(event.name == "exception" for event in err_span.events)


def test_trace_context_middleware_never_raises_on_propagation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("broken propagator")

    monkeypatch.setattr(propagate, "inject", _boom)
    monkeypatch.setattr(propagate, "extract", _boom)

    mw = TraceContextMiddleware()
    msg = _make_message()
    assert mw.pre_send(msg) is msg
    assert mw.pre_execute(msg) is msg
    mw.post_execute(msg, _make_result())
    mw.on_error(msg, _make_result(), RuntimeError("task failed"))


def test_task_labels_middleware_merges_labels_and_rejects_unknown_task() -> None:
    broker = InMemoryBroker()

    async def _noop(subject_id: str) -> None:
        return None

    broker.register_task(
        _noop,
        task_name="leadgen.enrich_and_qualify",
        timeout=600,
        retry_on_error=True,
        max_retries=5,
    )
    mw = TaskLabelsMiddleware()
    mw.set_broker(broker)

    merged = mw.pre_send(_make_message())
    assert merged.labels == {
        "timeout": 600,
        "retry_on_error": True,
        "max_retries": 5,
    }

    kept = mw.pre_send(_make_message(labels={"timeout": 5}))
    assert kept.labels["timeout"] == 5

    with pytest.raises(ValueError, match="unknown task"):
        mw.pre_send(_make_message(task_name="leadgen.missing"))


class _FakeScheduleSource(ScheduleSource):
    def __init__(self) -> None:
        self.added: list[Any] = []

    async def get_schedules(self) -> list[Any]:
        return list(self.added)

    async def add_schedule(self, schedule: Any) -> None:
        self.added.append(schedule)


async def test_classified_retry_middleware_schedules_delayed_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = InMemoryBroker()

    async def _noop(subject_id: str) -> None:
        return None

    broker.register_task(_noop, task_name="leadgen.enrich_and_qualify")

    kicked: list[BrokerMessage] = []

    async def _capture_kick(message: BrokerMessage) -> None:
        kicked.append(message)

    monkeypatch.setattr(broker, "kick", _capture_kick)

    source = _FakeScheduleSource()
    mw = ClassifiedRetryMiddleware(
        WorkerConfig(
            max_retries=5,
            retry_base_delay_s=1.0,
            retry_max_delay_s=30.0,
            retry_jitter=False,
        ),
        schedule_source=source,
    )
    mw.set_broker(broker)

    before = datetime.now(UTC)
    await mw.on_error(
        _make_message(labels={"retry_on_error": True, "max_retries": 5}),
        _make_result(),
        TimeoutError("boom"),
    )

    assert kicked == []
    assert len(source.added) == 1
    scheduled = source.added[0]
    assert scheduled.task_name == "leadgen.enrich_and_qualify"
    delay = scheduled.time - before
    assert timedelta(seconds=0.5) < delay <= timedelta(seconds=5)
