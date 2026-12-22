import json
import logging
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from leadgen.clients.contacts.hunter import (
    HunterContactClient,
    build_contact_clients,
)
from leadgen.config.settings import ContactsConfig
from leadgen.domain.contacts import ContactVerificationStatus
from leadgen.domain.errors import UpstreamError
from leadgen.domain.personas import CONTACT_PERSONA

_KEY = "hunter-secret-key-123"
_EMAIL = "jane.doe@example.com"

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler) -> HunterContactClient:
    return HunterContactClient(
        api_key=_KEY,
        base_url="https://api.hunter.io/v2",
        timeout_s=5.0,
        max_concurrency=2,
        candidate_limit=10,
        transport=httpx.MockTransport(handler),
    )


def _search_payload() -> dict[str, object]:
    return {
        "data": {
            "emails": [
                {
                    "value": "Jane.Doe@Example.com",
                    "type": "personal",
                    "confidence": 95,
                    "first_name": "Jane",
                    "last_name": "Doe",
                    "position": "CEO",
                    "linkedin": "https://www.linkedin.com/in/janedoe",
                    "phone_number": "+1 (415) 555-0100",
                },
                {
                    "value": "info@example.com",
                    "type": "generic",
                    "confidence": 99,
                    "first_name": None,
                    "last_name": None,
                    "position": None,
                },
                {
                    "value": "no.title@example.com",
                    "type": "personal",
                    "confidence": 90,
                    "first_name": "No",
                    "last_name": "Title",
                    "position": None,
                },
                {
                    "value": "bad phone@example.com",
                    "type": "personal",
                    "confidence": 90,
                    "first_name": "Bad",
                    "last_name": "Phone",
                    "position": "COO",
                },
                {
                    "value": "odd@example.com",
                    "type": "personal",
                    "confidence": 250,
                    "first_name": "Odd",
                    "last_name": "Fields",
                    "position": "Owner",
                    "linkedin": "http://evil.example/in/x",
                    "phone_number": "12345",
                },
            ]
        }
    }


async def test_find_candidates_sends_locked_params_and_header_only_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_search_payload())

    client = _client(handler)
    persona = CONTACT_PERSONA
    result = await client.find_candidates("example.com", persona=persona)
    await client.aclose()

    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/v2/domain-search"
    assert dict(request.url.params) == {
        "domain": "example.com",
        "type": "personal",
        "seniority": persona.provider_seniority,
        "department": persona.provider_departments,
        "limit": "10",
    }
    assert request.headers["X-API-KEY"] == _KEY
    assert _KEY not in str(request.url)

    emails = [c.email for c in result.candidates]
    assert emails == ["jane.doe@example.com", "odd@example.com"]
    jane = result.candidates[0]
    assert jane.full_name == "Jane Doe"
    assert jane.phone == "+14155550100"
    assert jane.linkedin_url == "https://www.linkedin.com/in/janedoe"
    assert jane.provider_confidence == 95
    odd = result.candidates[1]
    assert odd.phone is None
    assert odd.linkedin_url is None
    assert odd.provider_confidence is None


async def test_the_contact_search_sends_the_small_business_request() -> None:
    """LG-017-F1: the request every run size now sends, written out."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_search_payload())

    client = _client(handler)
    await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()

    assert dict(seen[0].url.params) == {
        "domain": "example.com",
        "type": "personal",
        "seniority": "executive",
        "department": "executive,management,operations",
        "limit": "10",
    }


@pytest.mark.parametrize(
    ("provider_status", "expected"),
    [
        ("valid", ContactVerificationStatus.VALID),
        ("accept_all", ContactVerificationStatus.CATCH_ALL),
        ("invalid", ContactVerificationStatus.INVALID),
        ("unknown", ContactVerificationStatus.UNKNOWN),
        ("webmail", ContactVerificationStatus.INVALID),
        ("disposable", ContactVerificationStatus.INVALID),
        ("something-new", ContactVerificationStatus.UNKNOWN),
    ],
)
async def test_verify_maps_provider_statuses(
    provider_status: str, expected: ContactVerificationStatus
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": {"status": provider_status}})

    client = _client(handler)
    assert await client.verify(_EMAIL) is expected
    await client.aclose()
    assert seen[0].url.path == "/v2/email-verifier"
    assert dict(seen[0].url.params) == {"email": _EMAIL}
    assert seen[0].headers["X-API-KEY"] == _KEY
    assert _KEY not in str(seen[0].url)


@pytest.mark.parametrize("status", [202, 222])
async def test_verify_in_progress_is_unknown(status: int) -> None:
    client = _client(lambda _r: httpx.Response(status, json={}))
    assert await client.verify(_EMAIL) is ContactVerificationStatus.UNKNOWN
    await client.aclose()


@pytest.mark.parametrize(
    ("status", "retryable", "error_type"),
    [
        (400, False, "HttpStatusError"),
        (401, False, "Unauthorized"),
        (403, True, "RateLimited"),
        (404, False, "HttpStatusError"),
        (429, False, "QuotaExhausted"),
        (500, True, "HttpStatusError"),
        (502, True, "HttpStatusError"),
        (503, True, "HttpStatusError"),
        (504, True, "HttpStatusError"),
        (418, False, "HttpStatusError"),
        (501, False, "HttpStatusError"),
        (302, False, "HttpStatusError"),
    ],
)
async def test_status_matrix(status: int, retryable: bool, error_type: str) -> None:
    body = {"errors": [{"details": f"leak {_EMAIL} Jane Doe"}]}
    client = _client(lambda _r: httpx.Response(status, json=body))
    with pytest.raises(UpstreamError) as info:
        await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()

    exc = info.value
    assert exc.service == "contacts"
    assert exc.retryable is retryable
    assert exc.status_code == status
    assert exc.error_type == error_type
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert _EMAIL not in str(exc)
    assert "Jane" not in str(exc)


async def test_verify_status_errors_are_classified_too() -> None:
    client = _client(lambda _r: httpx.Response(429, json={}))
    with pytest.raises(UpstreamError) as info:
        await client.verify(_EMAIL)
    await client.aclose()
    assert info.value.retryable is False
    assert info.value.error_type == "QuotaExhausted"
    assert _EMAIL not in str(info.value)
    assert info.value.__cause__ is None


async def test_verify_rate_limit_is_retryable() -> None:
    client = _client(lambda _r: httpx.Response(403, json={}))
    with pytest.raises(UpstreamError) as info:
        await client.verify(_EMAIL)
    await client.aclose()
    assert info.value.retryable is True
    assert info.value.error_type == "RateLimited"
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


async def test_transport_error_is_retryable_and_leaks_nothing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed for {request.url}")

    client = _client(handler)
    with pytest.raises(UpstreamError) as info:
        await client.verify(_EMAIL)
    await client.aclose()
    exc = info.value
    assert (exc.retryable, exc.status_code, exc.error_type) == (
        True,
        None,
        "TransportError",
    )
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    assert _EMAIL not in str(exc)


async def test_timeout_is_retryable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = _client(handler)
    with pytest.raises(UpstreamError) as info:
        await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()
    assert info.value.retryable is True
    assert info.value.error_type == "Timeout"
    assert info.value.__cause__ is None


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        json.dumps({"data": {}}).encode(),
        json.dumps({"data": {"emails": "nope"}}).encode(),
    ],
)
async def test_malformed_search_payload_is_terminal(content: bytes) -> None:
    client = _client(lambda _r: httpx.Response(200, content=content))
    with pytest.raises(UpstreamError) as info:
        await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()
    exc = info.value
    assert exc.retryable is False
    assert exc.error_type == "MalformedResponse"
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True


async def test_malformed_verifier_payload_is_terminal() -> None:
    client = _client(lambda _r: httpx.Response(200, content=b"{}"))
    with pytest.raises(UpstreamError) as info:
        await client.verify(_EMAIL)
    await client.aclose()
    assert info.value.retryable is False
    assert info.value.error_type == "MalformedResponse"


async def test_exact_error_message_format_has_no_payload_text() -> None:
    client = _client(lambda _r: httpx.Response(503, json={"x": _EMAIL}))
    with pytest.raises(UpstreamError) as info:
        await client.verify(_EMAIL)
    await client.aclose()
    assert str(info.value) == str(
        UpstreamError(
            service="contacts",
            retryable=True,
            status_code=503,
            error_type="HttpStatusError",
        )
    )


def test_httpx_logger_drops_verifier_urls_only() -> None:
    client = _client(lambda _r: httpx.Response(200, json={}))
    httpx_logger = logging.getLogger("httpx")
    verifier = logging.LogRecord(
        "httpx",
        logging.INFO,
        __file__,
        1,
        'HTTP Request: GET https://api.hunter.io/v2/email-verifier?email=%s "OK"',
        (_EMAIL,),
        None,
    )
    other = logging.LogRecord(
        "httpx", logging.INFO, __file__, 1, "HTTP Request: GET other", (), None
    )
    assert not httpx_logger.filter(verifier)
    assert httpx_logger.filter(other) is other
    del client


def test_build_contact_clients_disabled_returns_none() -> None:
    assert build_contact_clients(ContactsConfig()) is None


async def test_build_contact_clients_verifier_modes() -> None:
    cfg = ContactsConfig(enabled=True, hunter_api_key=SecretStr(_KEY))
    both = build_contact_clients(cfg)
    assert both is not None
    assert both.verifier is both.enricher
    await both.enricher.aclose()

    cfg_none = ContactsConfig(
        enabled=True, hunter_api_key=SecretStr(_KEY), verifier="none"
    )
    only = build_contact_clients(cfg_none)
    assert only is not None
    assert only.verifier is None
    await only.enricher.aclose()


# --- LG-013 U29, as amended by LG-014 A1: 1 credit per 1-10 emails ---


async def test_billed_counts_every_email_including_dropped_ones() -> None:
    client = _client(lambda _r: httpx.Response(200, json=_search_payload()))

    result = await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()

    # Five emails came back; only two survive the client's own filtering.
    # Without a usable header, 1-10 emails cost one credit.
    assert len(result.candidates) == 2
    assert result.billed == 1


async def test_billed_is_zero_when_no_emails_come_back() -> None:
    client = _client(lambda _r: httpx.Response(200, json={"data": {"emails": []}}))

    result = await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()

    assert result.candidates == []
    assert result.billed == 0


# --- LG-014 U14-41: X-Credits-Used ---


@pytest.mark.parametrize(
    ("header", "billed"),
    [("0", 0), ("1", 1), ("1.0", 1), ("0.5", 1), ("3", 3)],
)
async def test_billed_follows_the_credits_header(header: str, billed: int) -> None:
    client = _client(
        lambda _r: httpx.Response(
            200, json=_search_payload(), headers={"X-Credits-Used": header}
        )
    )

    result = await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()

    assert result.billed == billed


@pytest.mark.parametrize("header", ["abc", "nan", "inf", "-1", ""])
async def test_an_unusable_credits_header_falls_back_to_the_email_count(
    header: str,
) -> None:
    client = _client(
        lambda _r: httpx.Response(
            200, json=_search_payload(), headers={"X-Credits-Used": header}
        )
    )

    result = await client.find_candidates("example.com", persona=CONTACT_PERSONA)
    await client.aclose()

    assert result.billed == 1
