import asyncio
import logging
import math
import re
from dataclasses import dataclass
from typing import Annotated, Any, Final

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from leadgen.clients.contacts._otel import contacts_span, suppress_http_spans
from leadgen.config.settings import ContactsConfig
from leadgen.domain.contacts import (
    HUNTER_QUOTA_EXHAUSTED,
    HUNTER_RATE_LIMITED,
    ContactVerificationStatus,
    hunter_search_credits,
)
from leadgen.domain.errors import UpstreamError
from leadgen.domain.personas import PersonaSpec
from leadgen.domain.schemas import (
    CONFIDENCE_MAX,
    E164_PATTERN,
    LINKEDIN_PATTERN,
    ContactCandidate,
    NormalizedDomain,
)
from leadgen.utils.emails import normalize_email

_IN_PROGRESS_STATUS: Final[frozenset[int]] = frozenset({202, 222})
_TIMEOUT_MARGIN_S: Final[float] = 5.0
_RETRYABLE_SERVER_STATUS: Final[frozenset[int]] = frozenset({500, 502, 503, 504})
_PHONE_NOISE: Final[re.Pattern[str]] = re.compile(r"[\s().-]")
_E164: Final[re.Pattern[str]] = re.compile(E164_PATTERN)
_LINKEDIN: Final[re.Pattern[str]] = re.compile(LINKEDIN_PATTERN)

_VERIFICATION_MAP: Final[dict[str, ContactVerificationStatus]] = {
    "valid": ContactVerificationStatus.VALID,
    "accept_all": ContactVerificationStatus.CATCH_ALL,
    "invalid": ContactVerificationStatus.INVALID,
    "unknown": ContactVerificationStatus.UNKNOWN,
    "webmail": ContactVerificationStatus.INVALID,
    "disposable": ContactVerificationStatus.INVALID,
}


class _EmailVerifierLogFilter(logging.Filter):
    """
    Drop httpx's INFO request line for the verifier endpoint.

    That URL carries the email address in its query string.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return "email-verifier" not in record.getMessage()


def _install_httpx_log_filter() -> None:
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, _EmailVerifierLogFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(_EmailVerifierLogFilter())


class HunterEmail(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    value: Annotated[str, Field(repr=False)]
    type: str | None = None
    confidence: int | None = None
    first_name: Annotated[str | None, Field(repr=False)] = None
    last_name: Annotated[str | None, Field(repr=False)] = None
    position: Annotated[str | None, Field(repr=False)] = None
    linkedin: Annotated[str | None, Field(repr=False)] = None
    phone_number: Annotated[str | None, Field(repr=False)] = None


class HunterVerification(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    status: str | None = None
    email: Annotated[str | None, Field(repr=False)] = None


class _DomainSearchData(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    emails: Annotated[list[HunterEmail], Field(repr=False)]


class _DomainSearchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    data: _DomainSearchData


class _VerifierResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    data: HunterVerification


class _Quota(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    remaining: Annotated[float, Field(ge=0)]


class _Quotas(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    # One pool for everything; an account without it has a quota for searches.
    credits: _Quota | None = None
    searches: _Quota | None = None


class _AccountData(BaseModel):
    """The rest of the answer names the owner of the account; it is not read."""

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    requests: _Quotas


class _AccountResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    data: _AccountData


def _upstream(
    *, retryable: bool, status_code: int | None, error_type: str
) -> UpstreamError:
    return UpstreamError(
        service="contacts",
        retryable=retryable,
        status_code=status_code,
        error_type=error_type,
    )


def _check_status(response: httpx.Response) -> None:
    """
    Map a non-200 Hunter response to an UpstreamError.

    Hunter uses 403 for its rate limit and 429 for an exhausted plan quota,
    which is why those two differ from the usual HTTP meaning.
    """
    status = response.status_code
    if status == httpx.codes.OK:
        return
    if status == httpx.codes.UNAUTHORIZED:
        raise _upstream(
            retryable=False, status_code=status, error_type="Unauthorized"
        ) from None
    if status == httpx.codes.FORBIDDEN:
        raise _upstream(
            retryable=True, status_code=status, error_type=HUNTER_RATE_LIMITED
        ) from None
    if status == httpx.codes.TOO_MANY_REQUESTS:
        raise _upstream(
            retryable=False, status_code=status, error_type=HUNTER_QUOTA_EXHAUSTED
        ) from None
    raise _upstream(
        retryable=status in _RETRYABLE_SERVER_STATUS,
        status_code=status,
        error_type="HttpStatusError",
    ) from None


def _malformed(status_code: int) -> UpstreamError:
    return _upstream(
        retryable=False, status_code=status_code, error_type="MalformedResponse"
    )


def _billed(response: httpx.Response, emails: int) -> int:
    """
    Credits the request consumed. Hunter reports them in X-Credits-Used (0 for a
    free repeat search in the same billing period); without a usable header,
    fall back to 1 credit per 1-10 emails returned.
    """
    raw = response.headers.get("x-credits-used")
    if raw is not None:
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if math.isfinite(value) and value >= 0:
            return math.ceil(value)
    return hunter_search_credits(emails)


def _clean_phone(raw: str | None) -> str | None:
    if raw is None:
        return None
    candidate = _PHONE_NOISE.sub("", raw)
    return candidate if _E164.fullmatch(candidate) else None


def _clean_linkedin(raw: str | None) -> str | None:
    if raw is None:
        return None
    candidate = raw.strip()
    return candidate if _LINKEDIN.fullmatch(candidate) else None


def _clean_confidence(raw: int | None) -> int | None:
    if raw is None or not 0 <= raw <= CONFIDENCE_MAX:
        return None
    return raw


def _to_candidate(item: HunterEmail) -> ContactCandidate | None:
    if item.type == "generic":
        return None
    email = normalize_email(item.value)
    if email is None:
        return None
    full_name = " ".join(
        part for part in (item.first_name, item.last_name) if part
    ).strip()
    title = (item.position or "").strip()
    if not full_name or not title:
        return None
    try:
        return ContactCandidate(
            full_name=full_name,
            title=title,
            email=email,
            phone=_clean_phone(item.phone_number),
            linkedin_url=_clean_linkedin(item.linkedin),
            provider_confidence=_clean_confidence(item.confidence),
        )
    except ValidationError:
        return None


@dataclass(frozen=True, slots=True)
class CandidateSearch:
    """The result of one domain search, with what Hunter billed for it."""

    candidates: list[ContactCandidate]
    # Credits: X-Credits-Used, else 1 per 1-10 emails returned before filtering.
    billed: int


class HunterContactClient:
    """
    Hunter.io client: finds decision-maker candidates and verifies emails.

    Makes no retries; the worker layer decides whether to retry. Every failure
    is raised as UpstreamError with a fixed message (no response text, no URL).
    """

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout_s: float,
        max_concurrency: int,
        candidate_limit: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._candidate_limit = candidate_limit
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=False,
            headers={"X-API-KEY": api_key},
            transport=transport,
        )
        _install_httpx_log_filter()

    async def _get(self, path: str, params: dict[str, Any]) -> httpx.Response:
        async with self._semaphore:
            try:
                async with asyncio.timeout(self._timeout_s + _TIMEOUT_MARGIN_S):
                    with suppress_http_spans():
                        return await self._client.get(path, params=params)
            except httpx.TimeoutException, TimeoutError:
                raise _upstream(
                    retryable=True, status_code=None, error_type="Timeout"
                ) from None
            except httpx.TransportError:
                raise _upstream(
                    retryable=True, status_code=None, error_type="TransportError"
                ) from None

    async def find_candidates(
        self,
        domain: NormalizedDomain,
        *,
        persona: PersonaSpec,
    ) -> CandidateSearch:
        with contacts_span("find") as span:
            response = await self._get(
                "domain-search",
                {
                    "domain": domain,
                    "type": "personal",
                    "seniority": persona.provider_seniority,
                    "department": persona.provider_departments,
                    "limit": self._candidate_limit,
                },
            )
            span.set("http.response.status_code", response.status_code)
            _check_status(response)
            try:
                parsed = _DomainSearchResponse.model_validate_json(response.content)
            except ValidationError:
                raise _malformed(response.status_code) from None
            candidates = [
                candidate
                for item in parsed.data.emails
                if (candidate := _to_candidate(item)) is not None
            ]
            span.set("contacts.candidate_count", len(candidates))
            return CandidateSearch(
                candidates=candidates,
                billed=_billed(response, len(parsed.data.emails)),
            )

    async def verify(self, email: str) -> ContactVerificationStatus:
        with contacts_span("verify") as span:
            response = await self._get("email-verifier", {"email": email})
            span.set("http.response.status_code", response.status_code)
            if response.status_code in _IN_PROGRESS_STATUS:
                status = ContactVerificationStatus.UNKNOWN
            else:
                _check_status(response)
                try:
                    parsed = _VerifierResponse.model_validate_json(response.content)
                except ValidationError:
                    raise _malformed(response.status_code) from None
                status = _VERIFICATION_MAP.get(
                    parsed.data.status or "", ContactVerificationStatus.UNKNOWN
                )
            span.set("contacts.verification_status", status.value)
            return status

    async def credits_left(self) -> float:
        """What the account has left this month. The call is free."""
        response = await self._get("account", {})
        _check_status(response)
        try:
            parsed = _AccountResponse.model_validate_json(response.content)
        except ValidationError:
            raise _malformed(response.status_code) from None
        quota = parsed.data.requests.credits or parsed.data.requests.searches
        if quota is None:
            raise _malformed(response.status_code) from None
        return quota.remaining

    async def aclose(self) -> None:
        await self._client.aclose()


@dataclass(frozen=True, slots=True)
class ContactClients:
    enricher: HunterContactClient
    verifier: HunterContactClient | None


def build_contact_clients(cfg: ContactsConfig) -> ContactClients | None:
    """
    Build the Hunter client, or return None when contacts are disabled.

    The verifier is None when ``verifier="none"``.
    """
    if not cfg.enabled:
        return None
    if cfg.hunter_api_key is None:
        raise RuntimeError("contacts.hunter_api_key is required when enabled")
    client = HunterContactClient(
        api_key=cfg.hunter_api_key.get_secret_value(),
        base_url=str(cfg.base_url),
        timeout_s=cfg.timeout_s,
        max_concurrency=cfg.max_concurrency,
        candidate_limit=cfg.candidate_limit,
    )
    return ContactClients(
        enricher=client,
        verifier=client if cfg.verifier == "hunter" else None,
    )


__all__ = [
    "ContactClients",
    "HunterContactClient",
    "HunterEmail",
    "HunterVerification",
    "build_contact_clients",
]
