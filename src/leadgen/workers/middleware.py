import logging
from contextvars import Token
from typing import Any

from opentelemetry import context, propagate, trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind, StatusCode
from taskiq import SmartRetryMiddleware, TaskiqMessage, TaskiqMiddleware, TaskiqResult
from taskiq.abc.schedule_source import ScheduleSource

from leadgen.config.settings import WorkerConfig
from leadgen.workers.exceptions import is_retryable

_logger = logging.getLogger(__name__)


def current_attempt(message: TaskiqMessage) -> int:
    return int(message.labels.get("_retries", 0))


def is_last_attempt(message: TaskiqMessage, max_retries: int) -> bool:
    return current_attempt(message) + 1 >= max_retries


class TaskLabelsMiddleware(TaskiqMiddleware):
    def pre_send(self, message: TaskiqMessage) -> TaskiqMessage:
        task = self.broker.find_task(message.task_name)

        if task is None:
            raise ValueError("unknown task")

        for name in ("timeout", "retry_on_error", "max_retries"):
            if name in task.labels:
                message.labels.setdefault(name, task.labels[name])
        return message


class ClassifiedRetryMiddleware(SmartRetryMiddleware):
    def __init__(
        self,
        config: WorkerConfig,
        *,
        schedule_source: ScheduleSource | None = None,
    ) -> None:
        super().__init__(
            default_retry_count=config.max_retries,
            default_delay=config.retry_base_delay_s,
            use_jitter=config.retry_jitter,
            use_delay_exponent=True,
            max_delay_exponent=config.retry_max_delay_s,
            schedule_source=schedule_source,
        )

    async def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        if is_retryable(exception):
            await super().on_error(message, result, exception)


class TraceContextMiddleware(TaskiqMiddleware):
    def __init__(self) -> None:
        super().__init__()
        self._inflight: dict[str, tuple[Span, Token[Context]]] = {}

    def pre_send(self, message: TaskiqMessage) -> TaskiqMessage:
        try:
            carrier: dict[str, str] = {}
            propagate.inject(carrier)
            for key in ("traceparent", "tracestate"):
                if key in carrier:
                    message.labels[key] = carrier[key]
        except Exception:
            _logger.exception(
                "failed to inject trace context for task %s", message.task_name
            )
        return message

    def pre_execute(self, message: TaskiqMessage) -> TaskiqMessage:
        try:
            carrier = {k: v for k, v in message.labels.items() if isinstance(v, str)}
            ctx = propagate.extract(carrier)
            span = trace.get_tracer(__name__).start_span(
                f"taskiq {message.task_name}",
                context=ctx,
                kind=SpanKind.CONSUMER,
                attributes={
                    "messaging.system": "taskiq",
                    "messaging.message.id": message.task_id,
                },
            )
            token = context.attach(trace.set_span_in_context(span, ctx))
            self._inflight[message.task_id] = (span, token)
        except Exception:
            _logger.exception(
                "failed to start trace span for task %s", message.task_name
            )
        return message

    def _finish_span(
        self,
        message: TaskiqMessage,
        exception: BaseException | None = None,
    ) -> None:
        try:
            entry = self._inflight.pop(message.task_id, None)
            if entry is None:
                return
            span, token = entry
            try:
                if exception is not None:
                    span.record_exception(exception)
                    span.set_status(StatusCode.ERROR)
                span.end()
            finally:
                context.detach(token)
        except Exception:
            _logger.exception(
                "failed to finish trace span for task %s", message.task_name
            )

    def post_execute(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
    ) -> None:
        self._finish_span(message)

    def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        self._finish_span(message, exception=exception)
