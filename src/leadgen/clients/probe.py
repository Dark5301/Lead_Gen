"""
Host identity probe (LG-013, R16).

Before any paid call, look at what the lead's own domain serves: does it
resolve, to a public address, without sending visitors to another site?

Every GET goes to a public hostname the lead named, and the body is never
stored or forwarded. A redirect to another registrable domain is reported,
never followed. Network trouble is "unreachable", which callers treat as
fail-open. The three URLs tried (https apex, https www, http apex) are
fallbacks, each tried once; Taskiq stays the only retry layer.

Residual risk, accepted: DNS rebinding between the address check and the
connection. The probe only sends GETs and keeps nothing it reads.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import urljoin, urlsplit

import httpx

from leadgen.config.settings import PipelineConfig
from leadgen.domain.schemas import NormalizedDomain
from leadgen.utils.domains import normalize_domain

type Resolver = Callable[[str], Awaitable[list[str]]]

ProbeKind = Literal["ok", "redirected", "unresolvable", "unsafe", "unreachable"]

_USER_AGENT: Final[str] = "Mozilla/5.0 (compatible; leadgen-probe/1.0)"
_IDENTITY_ENCODINGS: Final[frozenset[str]] = frozenset({"", "identity"})
_ALLOWED_PORTS: Final[frozenset[int]] = frozenset({80, 443})
_REDIRECT_STATUS: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True, slots=True)
class ProbeResult:
    kind: ProbeKind
    final_domain: NormalizedDomain | None  # set for "redirected"
    status_code: int | None  # set for "ok"
    body: str  # at most 64 KiB, decoded; "" unless "ok"
    hops: int  # redirect responses seen


def _result(kind: ProbeKind, hops: int = 0) -> ProbeResult:
    return ProbeResult(
        kind=kind, final_domain=None, status_code=None, body="", hops=hops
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
    MAX_BODY_BYTES: Final = 65_536

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        timeout_s: float,
        resolver: Resolver | None = None,
    ) -> None:
        self._client = client
        self._timeout_s = timeout_s
        self._resolver: Resolver = resolver or _system_resolver

    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        try:
            async with asyncio.timeout(self._timeout_s):
                return await self._probe(domain)
        except TimeoutError:
            return _result("unreachable")

    async def _probe(self, domain: NormalizedDomain) -> ProbeResult:
        candidates = (
            f"https://{domain}/",
            f"https://www.{domain}/",
            f"http://{domain}/",
        )
        outcomes: list[ProbeResult] = []
        for url in candidates:
            outcome = await self._follow(url, domain)
            if outcome.kind in ("ok", "redirected", "unsafe"):
                return outcome
            outcomes.append(outcome)
        if all(outcome.kind == "unresolvable" for outcome in outcomes):
            return _result("unresolvable")
        return _result("unreachable")

    async def _follow(self, start: str, domain: NormalizedDomain) -> ProbeResult:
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
                            return _result("unreachable", hops)
                        if final is None:
                            return _result("unreachable", hops)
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
                            return _result("unreachable", hops)
                        url = target
                        continue
                    body = await self._read_body(response)
                    return ProbeResult(
                        kind="ok",
                        final_domain=None,
                        status_code=response.status_code,
                        body=body,
                        hops=hops,
                    )
            except httpx.HTTPError, httpx.InvalidURL:
                return _result("unreachable", hops)

    async def _check_target(self, url: str) -> ProbeResult | None:
        """None when the URL may be fetched; otherwise the result to return."""
        try:
            parts = urlsplit(url)
            port = parts.port
            host = parts.hostname
        except ValueError:
            return _result("unreachable")
        if parts.scheme not in ("http", "https") or not host:
            return _result("unreachable")
        if port is not None and port not in _ALLOWED_PORTS:
            return _result("unreachable")
        try:
            addresses = await self._resolver(host)
        except socket.gaierror as exc:
            if exc.errno == socket.EAI_NONAME:
                return _result("unresolvable")
            return _result("unreachable")
        except OSError:
            return _result("unreachable")
        if not addresses:
            return _result("unreachable")
        try:
            public = all(ipaddress.ip_address(a).is_global for a in addresses)
        except ValueError:
            return _result("unreachable")
        return None if public else _result("unsafe")

    async def _read_body(self, response: httpx.Response) -> str:
        # httpx inflates any declared Content-Encoding, a whole chunk at a time,
        # whatever we asked for. Read raw bytes; an encoded body is not evidence.
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if encoding not in _IDENTITY_ENCODINGS:
            return ""
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_raw():
            chunks.append(chunk)
            size += len(chunk)
            if size >= self.MAX_BODY_BYTES:
                break
        return b"".join(chunks)[: self.MAX_BODY_BYTES].decode("utf-8", errors="replace")

    async def aclose(self) -> None:
        await self._client.aclose()


def build_host_probe(cfg: PipelineConfig) -> HostProbe | None:
    """Build the probe, or None when ``host_probe`` is turned off."""
    if not cfg.host_probe:
        return None
    client = httpx.AsyncClient(
        follow_redirects=False,
        max_redirects=0,
        timeout=httpx.Timeout(10.0, connect=5.0),
        headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "identity"},
    )
    return HostProbe(client, timeout_s=cfg.host_probe_timeout_s)


__all__ = [
    "HostProbe",
    "ProbeKind",
    "ProbeResult",
    "Resolver",
    "build_host_probe",
]
