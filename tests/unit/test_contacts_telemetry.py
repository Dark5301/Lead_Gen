from collections.abc import Iterator

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from leadgen.clients.contacts._otel import (
    ALLOWED_ATTRIBUTES,
    contacts_span,
    suppress_http_spans,
)
from leadgen.clients.contacts.hunter import HunterContactClient
from leadgen.domain.personas import CONTACT_PERSONA

_EMAIL = "seeded.person@example.com"
_NAME = "Seeded Person"


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: provider.get_tracer("t"))
    yield memory
    provider.shutdown()


def _dump(spans: tuple[ReadableSpan, ...]) -> str:
    parts: list[str] = []
    for span in spans:
        parts.append(span.name)
        parts.extend(f"{k}={v!r}" for k, v in (span.attributes or {}).items())
        for event in span.events:
            parts.append(event.name)
            parts.extend(f"{k}={v!r}" for k, v in (event.attributes or {}).items())
    return "\n".join(parts)


def _instrumented_client(
    exporter: InMemorySpanExporter,
) -> HunterContactClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("email-verifier"):
            return httpx.Response(200, json={"data": {"status": "valid"}})
        return httpx.Response(
            200,
            json={
                "data": {
                    "emails": [
                        {
                            "value": _EMAIL,
                            "type": "personal",
                            "confidence": 90,
                            "first_name": "Seeded",
                            "last_name": "Person",
                            "position": "CEO",
                        }
                    ]
                }
            },
        )

    client = HunterContactClient(
        api_key="k" * 20,
        base_url="https://api.hunter.io/v2",
        timeout_s=5.0,
        max_concurrency=1,
        candidate_limit=5,
        transport=httpx.MockTransport(handler),
    )
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    HTTPXClientInstrumentor().instrument_client(
        client._client,
        tracer_provider=provider,
    )
    return client


async def test_http_spans_are_suppressed_for_contact_calls(
    exporter: InMemorySpanExporter,
) -> None:
    client = _instrumented_client(exporter)
    await client.verify(_EMAIL)
    found = await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()

    assert [c.email for c in found.candidates] == [_EMAIL]
    spans = exporter.get_finished_spans()
    assert {s.name for s in spans} == {"contacts.verify", "contacts.find"}
    dump = _dump(spans)
    assert _EMAIL not in dump
    assert _NAME not in dump
    assert "seeded" not in dump.lower()
    for span in spans:
        assert set(span.attributes or {}) <= ALLOWED_ATTRIBUTES


async def test_without_suppression_the_same_setup_leaks_the_email(
    exporter: InMemorySpanExporter,
) -> None:
    client = _instrumented_client(exporter)
    await client._client.get("email-verifier", params={"email": _EMAIL})
    await client.aclose()

    dump = _dump(exporter.get_finished_spans())
    assert _EMAIL.replace("@", "%40") in dump or _EMAIL in dump


async def test_suppression_resets_after_the_block() -> None:
    from opentelemetry.instrumentation.utils import is_http_instrumentation_enabled

    assert is_http_instrumentation_enabled()
    with suppress_http_spans():
        assert not is_http_instrumentation_enabled()
    assert is_http_instrumentation_enabled()


async def test_error_span_keeps_only_the_exception_class(
    exporter: InMemorySpanExporter,
) -> None:
    with pytest.raises(RuntimeError), contacts_span("find"):
        raise RuntimeError(f"boom {_EMAIL}")

    (span,) = exporter.get_finished_spans()
    assert span.attributes is not None
    assert span.attributes["contacts.error_type"] == "RuntimeError"
    assert _EMAIL not in _dump((span,))
    assert not span.events


def test_span_rejects_non_allowlisted_attributes(
    exporter: InMemorySpanExporter,
) -> None:
    with (
        contacts_span("verify") as span,
        pytest.raises(ValueError, match="allowlisted"),
    ):
        span.set("email", _EMAIL)  # type: ignore[arg-type]
