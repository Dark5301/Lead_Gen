import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Final, Literal

from opentelemetry import trace
from opentelemetry.instrumentation.utils import (
    is_http_instrumentation_enabled,
    suppress_http_instrumentation,
    suppress_instrumentation,
)
from opentelemetry.trace import Span, StatusCode

AllowedAttribute = Literal[
    "contacts.provider",
    "contacts.candidate_count",
    "contacts.verification_status",
    "contacts.error_type",
    "contacts.duration_ms",
    "http.response.status_code",
]

ALLOWED_ATTRIBUTES: Final[frozenset[str]] = frozenset(
    {
        "contacts.provider",
        "contacts.candidate_count",
        "contacts.verification_status",
        "contacts.error_type",
        "contacts.duration_ms",
        "http.response.status_code",
    }
)

_PROVIDER: Final[str] = "hunter"


@contextmanager
def suppress_http_spans() -> Generator[None]:
    """
    Stop OpenTelemetry from recording HTTP spans for calls made inside the block.

    The contacts provider URL can carry an email address in its query string,
    so no HTTP span may be created for these requests.
    """
    with suppress_instrumentation(), suppress_http_instrumentation():
        yield


def _verify_suppression_works() -> None:
    with suppress_http_spans():
        if is_http_instrumentation_enabled():
            raise RuntimeError("OpenTelemetry HTTP suppression is not effective")
    if not is_http_instrumentation_enabled():
        raise RuntimeError("OpenTelemetry HTTP suppression did not reset")


_verify_suppression_works()


class ContactsSpan:
    """Writes only allowlisted, non-personal attributes onto one span."""

    def __init__(self, span: Span) -> None:
        self._span = span

    def set(self, key: AllowedAttribute, value: int | str) -> None:
        if key not in ALLOWED_ATTRIBUTES:
            raise ValueError("span attribute is not allowlisted")
        self._span.set_attribute(key, value)


@contextmanager
def contacts_span(operation: Literal["find", "verify"]) -> Generator[ContactsSpan]:
    """
    Open the span ``contacts.find`` or ``contacts.verify``.

    Exceptions are not recorded on the span (their text could hold personal
    data); only the exception class name is kept.
    """
    started = time.monotonic()
    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span(
        f"contacts.{operation}",
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        recorder = ContactsSpan(span)
        recorder.set("contacts.provider", _PROVIDER)
        try:
            yield recorder
        except BaseException as exc:
            span.set_status(StatusCode.ERROR)
            recorder.set("contacts.error_type", type(exc).__name__)
            raise
        finally:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            recorder.set("contacts.duration_ms", elapsed_ms)


__all__ = [
    "ALLOWED_ATTRIBUTES",
    "AllowedAttribute",
    "ContactsSpan",
    "contacts_span",
    "suppress_http_spans",
]
