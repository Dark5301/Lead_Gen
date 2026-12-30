"""
Host identity probe (LG-013, R16).

Before any paid call, look at what the lead's own domain serves: does it
resolve, to a public address, without sending visitors to another site?

Every GET goes to a public hostname the lead named. The body is returned to the
caller, which checks it for parking and reads it as the homepage (LG-016); it is
never logged. A redirect to another registrable domain is reported,
never followed. Network trouble is "unreachable", which callers treat as
fail-open. The three URLs tried (https apex, https www, http apex) are
fallbacks, each tried once; Taskiq stays the only retry layer.

The same client reads robots.txt files (LG-020), with the same address check at
every hop. Those alone follow a redirect to another site, as RFC 9309 says. Their
text goes to ``utils.robots`` only: never to a model or a log.

It also visits single pages of the company (LG-020-F4), to learn whether the site
still serves them. The body of such a page is not read.

Residual risk, accepted: DNS rebinding between the address check and the
connection. The probe only sends GETs.
"""

import asyncio
import contextlib
import ipaddress
import logging
import socket
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final, Literal
from urllib.parse import urljoin, urlsplit

import httpx

from leadgen.config.settings import PipelineConfig
from leadgen.domain.schemas import NormalizedDomain
from leadgen.utils.domains import normalize_domain
from leadgen.utils.parking import PARKING_CHECK_BYTES

type Resolver = Callable[[str], Awaitable[list[str]]]

ProbeKind = Literal["ok", "redirected", "unresolvable", "unsafe", "unreachable"]

_USER_AGENT: Final[str] = "Mozilla/5.0 (compatible; leadgen-probe/1.0)"
_IDENTITY_ENCODINGS: Final[frozenset[str]] = frozenset({"", "identity"})
_ALLOWED_PORTS: Final[frozenset[int]] = frozenset({80, 443})
_DEFLATE_ENCODINGS: Final[frozenset[str]] = frozenset({"gzip", "x-gzip", "deflate"})
# zlib finds out by itself whether the data has a gzip or a zlib header.
_ANY_ZLIB_HEADER: Final[int] = zlib.MAX_WBITS | 32
_REDIRECT_STATUS: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})

_logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProbeResult:
    kind: ProbeKind
    final_domain: NormalizedDomain | None  # set for "redirected"
    status_code: int | None  # set for "ok"
    body: str  # at most the configured limit, decoded; "" unless "ok"
    hops: int  # redirect responses seen
    final_url: str | None = None  # set for "ok": the URL that served the body
    # Why one address gave no answer: a type or a word of ours, never a message.
    error_type: str | None = None


RobotsKind = Literal["rules", "no_rules", "no_answer", "unresolvable", "unsafe"]


@dataclass(frozen=True, slots=True)
class RobotsAnswer:
    """What a host said when asked for its robots.txt."""

    kind: RobotsKind
    text: str = field(default="", repr=False)  # only for "rules"


def _result(
    kind: ProbeKind, hops: int = 0, *, error_type: str | None = None
) -> ProbeResult:
    return ProbeResult(
        kind=kind,
        final_domain=None,
        status_code=None,
        body="",
        hops=hops,
        error_type=error_type,
    )


async def _system_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in addresses:
            addresses.append(address)
    return addresses


class HostProbe:
    MAX_HOPS: Final = 5
    DEFAULT_BODY_BYTES: Final = 1_048_576
    # The part of the total time kept back, so a slow body cannot use it all up.
    BODY_MARGIN_S: Final = 1.0
    # For all the addresses tried for one robots.txt, together.
    ROBOTS_TIMEOUT_S: Final = 20.0
    ROBOTS_MAX_BYTES: Final = 500 * 1024
    # For one visit to one page, redirects included.
    PAGE_TIMEOUT_S: Final = 10.0

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout_s: float,
        resolver: Resolver | None = None,
        max_body_bytes: int = DEFAULT_BODY_BYTES,
    ) -> None:
        self._client = client
        self._max_body_bytes = max_body_bytes
        self._timeout_s = timeout_s
        self._resolver: Resolver = resolver or _system_resolver

    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        body_deadline = (
            asyncio.get_running_loop().time() + self._timeout_s - self.BODY_MARGIN_S
        )
        errors: dict[str, str] = {}
        try:
            async with asyncio.timeout(self._timeout_s):
                result = await self._probe(domain, body_deadline, errors)
        except TimeoutError:
            result = _result("unreachable")
        if result.kind == "unreachable":
            _logger.warning(
                "homepage unreachable domain=%s errors=%s",
                domain,
                ", ".join(f"{url} {error}" for url, error in errors.items()),
            )
        return result

    async def visit(self, url: str, domain: NormalizedDomain) -> ProbeResult:
        """
        What a page of ``domain`` answers now, without its body.

        Addresses are checked and redirects followed as for the homepage, but only
        this one address is tried.
        """
        try:
            async with asyncio.timeout(self.PAGE_TIMEOUT_S):
                return await self._follow(url, domain, None)
        except TimeoutError:
            return _result("unreachable", error_type="TimeoutError")

    async def _probe(
        self, domain: NormalizedDomain, body_deadline: float, errors: dict[str, str]
    ) -> ProbeResult:
        """``errors`` gets the error type of each address that was tried."""
        candidates = (
            f"https://{domain}/",
            f"https://www.{domain}/",
            f"http://{domain}/",
        )
        outcomes: list[ProbeResult] = []
        for url in candidates:
            # Stays when the total time runs out during this address.
            errors[url] = "TimeoutError"
            outcome = await self._follow(url, domain, body_deadline)
            errors[url] = outcome.error_type or outcome.kind
            if outcome.kind in ("ok", "redirected", "unsafe"):
                return outcome
            outcomes.append(outcome)
        if all(outcome.kind == "unresolvable" for outcome in outcomes):
            return _result("unresolvable")
        return _result("unreachable")

    async def robots(self, host: str) -> RobotsAnswer:
        """
        The robots.txt of ``host``. Never raises for network trouble.

        A company's domain is tried at the same three addresses as its homepage,
        any other host over https and http. The first real answer counts.
        """
        starts: tuple[str, ...]
        if normalize_domain(host) == host:
            starts = (f"https://{host}", f"https://www.{host}", f"http://{host}")
        else:
            starts = (f"https://{host}", f"http://{host}")
        kinds: list[RobotsKind] = []
        try:
            async with asyncio.timeout(self.ROBOTS_TIMEOUT_S):
                for start in starts:
                    answer = await self._robots_at(f"{start}/robots.txt")
                    if answer.kind in ("rules", "no_rules", "unsafe"):
                        return answer
                    kinds.append(answer.kind)
        except TimeoutError:
            return RobotsAnswer("no_answer")
        if all(kind == "unresolvable" for kind in kinds):
            return RobotsAnswer("unresolvable")
        return RobotsAnswer("no_answer")

    async def _robots_at(self, url: str) -> RobotsAnswer:
        for _ in range(self.MAX_HOPS + 1):
            checked = await self._check_target(url)
            if checked is not None:
                match checked.kind:
                    case "unresolvable" | "unsafe":
                        return RobotsAnswer(checked.kind)
                    case _:
                        return RobotsAnswer("no_answer")
            try:
                async with self._client.stream("GET", url) as response:
                    status = response.status_code
                    location = response.headers.get("location")
                    if status in _REDIRECT_STATUS and location:
                        url = urljoin(url, location)
                        continue
                    if 200 <= status < 300:
                        text = await self._read_robots(response)
                        if text is None:
                            return RobotsAnswer("no_answer")
                        return RobotsAnswer("rules", text)
                    # RFC 9309: "unavailable" (4xx) means there are no rules,
                    # "unreachable" (5xx) means nothing may be read for now.
                    if status < 500:
                        return RobotsAnswer("no_rules")
                    return RobotsAnswer("no_answer")
            except httpx.HTTPError, httpx.InvalidURL, ValueError:
                return RobotsAnswer("no_answer")
        # RFC 9309: after five redirects the file counts as unavailable.
        return RobotsAnswer("no_rules")

    async def _read_robots(self, response: httpx.Response) -> str | None:
        """
        The start of the file, or None when it cannot be read.

        Raw bytes, as for a page: a compressed file is opened here, up to the same
        limit. An unread file must not look like one without rules.
        """
        limit = self.ROBOTS_MAX_BYTES
        body = bytearray()
        async for chunk in response.aiter_raw():
            body += chunk
            if len(body) >= limit:
                break
        data = bytes(body[:limit])
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if encoding in _DEFLATE_ENCODINGS:
            try:
                data = zlib.decompressobj(_ANY_ZLIB_HEADER).decompress(data, limit)
            except zlib.error:
                return None
        elif encoding not in _IDENTITY_ENCODINGS:
            return None
        return data.decode("utf-8", errors="replace")

    async def _follow(
        self, start: str, domain: NormalizedDomain, body_deadline: float | None
    ) -> ProbeResult:
        """Without a ``body_deadline`` the body is not read."""
        url = start
        hops = 0
        while True:
            checked = await self._check_target(url)
            if checked is not None:
                return checked
            try:
                async with self._client.stream("GET", url) as response:
                    location = response.headers.get("location")
                    if response.status_code in _REDIRECT_STATUS and location:
                        hops += 1
                        try:
                            target = urljoin(url, location)
                            final = normalize_domain(target)
                        except ValueError:
                            return _result(
                                "unreachable", hops, error_type="BadRedirect"
                            )
                        if final is None:
                            return _result(
                                "unreachable", hops, error_type="BadRedirect"
                            )
                        if final != domain:
                            # Never fetched: it is another site's business.
                            return ProbeResult(
                                kind="redirected",
                                final_domain=final,
                                status_code=None,
                                body="",
                                hops=hops,
                            )
                        if hops > self.MAX_HOPS:
                            return _result(
                                "unreachable", hops, error_type="TooManyRedirects"
                            )
                        url = target
                        continue
                    body = (
                        ""
                        if body_deadline is None
                        else await self._read_body(response, body_deadline)
                    )
                    return ProbeResult(
                        kind="ok",
                        final_domain=None,
                        status_code=response.status_code,
                        body=body,
                        hops=hops,
                        final_url=url,
                    )
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                return _result("unreachable", hops, error_type=type(exc).__name__)

    async def _check_target(self, url: str) -> ProbeResult | None:
        """None when the URL may be fetched; otherwise the result to return."""
        try:
            parts = urlsplit(url)
            port = parts.port
            host = parts.hostname
        except ValueError:
            return _result("unreachable", error_type="BadAddress")
        if parts.scheme not in ("http", "https") or not host:
            return _result("unreachable", error_type="BadAddress")
        if port is not None and port not in _ALLOWED_PORTS:
            return _result("unreachable", error_type="BadAddress")
        try:
            addresses = await self._resolver(host)
        except socket.gaierror as exc:
            error_type = type(exc).__name__
            if exc.errno == socket.EAI_NONAME:
                return _result("unresolvable", error_type=error_type)
            return _result("unreachable", error_type=error_type)
        except OSError as exc:
            return _result("unreachable", error_type=type(exc).__name__)
        if not addresses:
            return _result("unreachable", error_type="NoAddress")
        try:
            public = all(ipaddress.ip_address(a).is_global for a in addresses)
        except ValueError:
            return _result("unreachable", error_type="BadAddress")
        return None if public else _result("unsafe")

    async def _read_body(self, response: httpx.Response, deadline: float) -> str:
        """
        Up to the body limit, decoded.

        Only the first PARKING_CHECK_BYTES must arrive. Trouble after them ends
        the reading and keeps what came, so a slow or broken large page gives
        the same kind of result as before the limit was raised.
        """
        # httpx inflates any declared Content-Encoding, a whole chunk at a time,
        # whatever we asked for. Read raw bytes; an encoded body is not evidence.
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if encoding not in _IDENTITY_ENCODINGS:
            return ""
        limit = self._max_body_bytes
        required = min(PARKING_CHECK_BYTES, limit)
        chunks = response.aiter_raw()
        body = bytearray()
        async for chunk in chunks:
            body += chunk
            if len(body) >= required:
                break
        if required <= len(body) < limit:
            with contextlib.suppress(TimeoutError, httpx.HTTPError):
                async with asyncio.timeout_at(deadline):
                    async for chunk in chunks:
                        body += chunk
                        if len(body) >= limit:
                            break
        return bytes(body[:limit]).decode("utf-8", errors="replace")

    async def aclose(self) -> None:
        await self._client.aclose()


def build_host_probe(
    cfg: PipelineConfig, *, max_body_bytes: int = HostProbe.DEFAULT_BODY_BYTES
) -> HostProbe | None:
    """Build the probe, or None when ``host_probe`` is turned off."""
    if not cfg.host_probe:
        return None
    client = httpx.AsyncClient(
        follow_redirects=False,
        max_redirects=0,
        timeout=httpx.Timeout(10.0, connect=5.0),
        headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "identity"},
    )
    return HostProbe(
        client, timeout_s=cfg.host_probe_timeout_s, max_body_bytes=max_body_bytes
    )


__all__ = [
    "HostProbe",
    "ProbeKind",
    "ProbeResult",
    "Resolver",
    "RobotsAnswer",
    "RobotsKind",
    "build_host_probe",
]
