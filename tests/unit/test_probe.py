"""LG-013 U20: the host identity probe, on a mock transport and a fake resolver."""

import asyncio
import gzip
import logging
import socket
from collections.abc import AsyncIterator, Awaitable, Callable

import httpx
import pytest

from leadgen.clients.probe import HostProbe, ProbeResult, build_host_probe
from leadgen.config.settings import PipelineConfig
from leadgen.services.identity import IdentityFailure, judge_identity
from tests.support.http import on_the_wire

_DOMAIN = "acme.com"
_PUBLIC = "93.184.216.34"

Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


class _Net:
    """A fake network: a resolver and a request log in one."""

    def __init__(
        self,
        handler: Handler,
        *,
        dns: dict[str, list[str] | OSError] | None = None,
        default_dns: list[str] | OSError | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.lookups: list[str] = []
        self._handler = handler
        self._dns = dns or {}
        self._default = [_PUBLIC] if default_dns is None else default_dns

    async def resolve(self, host: str) -> list[str]:
        self.lookups.append(host)
        answer = self._dns.get(host, self._default)
        if isinstance(answer, OSError):
            raise answer
        return answer

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self._handler(request)
        if not isinstance(response, httpx.Response):
            response = await response
        return on_the_wire(response)

    def probe(
        self, *, timeout_s: float = 5.0, max_body_bytes: int = 1_048_576
    ) -> HostProbe:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), follow_redirects=False
        )
        return HostProbe(
            client,
            timeout_s=timeout_s,
            resolver=self.resolve,
            max_body_bytes=max_body_bytes,
        )

    @property
    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]


def _gai(code: int) -> socket.gaierror:
    return socket.gaierror(code, "resolver says no")


def _ok(body: str = "<html>hello</html>", status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body.encode())


def _redirect(location: str, status: int = 301) -> httpx.Response:
    return httpx.Response(status, headers={"Location": location})


async def _probe(net: _Net) -> ProbeResult:
    probe = net.probe()
    try:
        return await probe.probe(_DOMAIN)
    finally:
        await probe.aclose()


async def test_the_apex_over_https_answering_200_is_ok() -> None:
    net = _Net(lambda _r: _ok("<html>hello</html>"))

    result = await _probe(net)

    assert result.kind == "ok"
    assert result.status_code == 200
    assert result.body == "<html>hello</html>"
    assert result.hops == 0
    assert result.final_domain is None
    assert net.urls == ["https://acme.com/"]


async def test_a_same_domain_redirect_chain_is_followed_and_counted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "acme.com":
            return _redirect("https://www.acme.com/")
        if request.url.path == "/":
            return _redirect("/home")
        return _ok("landing")

    net = _Net(handler)

    result = await _probe(net)

    assert result.kind == "ok"
    assert result.body == "landing"
    assert result.final_url == "https://www.acme.com/home"
    assert result.hops == 2
    assert net.urls == [
        "https://acme.com/",
        "https://www.acme.com/",
        "https://www.acme.com/home",
    ]


async def test_a_redirect_to_another_domain_is_reported_and_never_fetched() -> None:
    net = _Net(
        lambda _r: _redirect("https://northwestregisteredagent.com/landing", 302)
    )

    result = await _probe(net)

    assert result.kind == "redirected"
    assert result.final_domain == "northwestregisteredagent.com"
    assert result.body == ""
    assert result.hops == 1
    assert net.urls == ["https://acme.com/"]
    assert "northwestregisteredagent.com" not in net.lookups


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_every_redirect_status_is_treated_as_a_redirect(status: int) -> None:
    net = _Net(lambda _r: _redirect("https://other-site.com/", status))

    result = await _probe(net)

    assert result.kind == "redirected"
    assert result.final_domain == "other-site.com"


async def test_a_relative_redirect_stays_on_the_domain() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return _redirect("/en/")
        return _ok("english")

    result = await _probe(_Net(handler))

    assert result.kind == "ok"
    assert result.body == "english"


async def test_a_subdomain_is_the_same_domain() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "acme.com":
            return _redirect("https://shop.acme.com/")
        return _ok("shop")

    result = await _probe(_Net(handler))

    assert result.kind == "ok"
    assert result.body == "shop"


async def test_five_hops_are_allowed_and_six_are_not() -> None:
    def chain(length: int) -> Handler:
        def handler(request: httpx.Request) -> httpx.Response:
            step = int(request.url.path.strip("/") or "0")
            if step < length:
                return _redirect(f"/{step + 1}")
            return _ok("end")

        return handler

    five = await _probe(_Net(chain(5)))
    six = await _probe(_Net(chain(6)))

    assert (five.kind, five.hops) == ("ok", 5)
    assert six.kind == "unreachable"


async def test_a_redirect_loop_ends_as_unreachable() -> None:
    result = await _probe(_Net(lambda _r: _redirect("/")))

    assert result.kind == "unreachable"


@pytest.mark.parametrize(
    "location", ["https://acme.com:8443/", "http://acme.com:8080/x", "ftp://acme.com/"]
)
async def test_a_non_default_port_or_scheme_in_a_location_is_unreachable(
    location: str,
) -> None:
    net = _Net(lambda _r: _redirect(location))

    result = await _probe(net)

    assert result.kind == "unreachable"
    assert not any(
        ":8443" in u or ":8080" in u or u.startswith("ftp") for u in net.urls
    )


async def test_explicit_default_ports_are_fine() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return _redirect("https://acme.com:443/x")
        return _ok("fine")

    result = await _probe(_Net(handler))

    assert result.kind == "ok"


@pytest.mark.parametrize(
    "address",
    ["10.0.0.5", "127.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "fc00::1"],
)
async def test_a_non_public_address_is_unsafe_and_nothing_is_requested(
    address: str,
) -> None:
    net = _Net(lambda _r: _ok(), default_dns=[address])

    result = await _probe(net)

    assert result.kind == "unsafe"
    assert net.requests == []


async def test_one_non_public_address_among_public_ones_is_unsafe() -> None:
    net = _Net(lambda _r: _ok(), default_dns=[_PUBLIC, "10.0.0.5"])

    result = await _probe(net)

    assert result.kind == "unsafe"
    assert net.requests == []


async def test_a_same_domain_redirect_to_a_private_host_is_unsafe() -> None:
    net = _Net(
        lambda _r: _redirect("https://internal.acme.com/"),
        dns={"internal.acme.com": ["10.1.2.3"]},
    )

    result = await _probe(net)

    assert result.kind == "unsafe"
    assert net.urls == ["https://acme.com/"]


async def test_no_such_name_on_every_candidate_is_unresolvable() -> None:
    net = _Net(lambda _r: _ok(), default_dns=_gai(socket.EAI_NONAME))

    result = await _probe(net)

    assert result.kind == "unresolvable"
    assert net.requests == []
    assert {"acme.com", "www.acme.com"} <= set(net.lookups)


async def test_a_temporary_dns_failure_is_unreachable_not_unresolvable() -> None:
    net = _Net(lambda _r: _ok(), default_dns=_gai(socket.EAI_AGAIN))

    result = await _probe(net)

    assert result.kind == "unreachable"


async def test_a_mix_of_no_name_and_temporary_failure_is_unreachable() -> None:
    net = _Net(
        lambda _r: _ok(),
        dns={
            "acme.com": _gai(socket.EAI_NONAME),
            "www.acme.com": _gai(socket.EAI_AGAIN),
        },
    )

    result = await _probe(net)

    assert result.kind == "unreachable"


async def test_an_apex_that_does_not_resolve_falls_back_to_www() -> None:
    net = _Net(
        lambda _r: _ok("www site"),
        dns={"acme.com": _gai(socket.EAI_NONAME)},
    )

    result = await _probe(net)

    assert result.kind == "ok"
    assert result.body == "www site"
    assert net.urls == ["https://www.acme.com/"]


async def test_a_failed_https_apex_falls_back_to_the_next_candidate() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "acme.com" and request.url.scheme == "https":
            raise httpx.ConnectError("refused")
        return _ok("via fallback")

    net = _Net(handler)

    result = await _probe(net)

    assert result.kind == "ok"
    assert net.urls == ["https://acme.com/", "https://www.acme.com/"]


async def test_plain_http_is_the_last_resort() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            raise httpx.ConnectError("no tls")
        return _ok("plain")

    net = _Net(handler)

    result = await _probe(net)

    assert result.kind == "ok"
    assert result.body == "plain"
    assert net.urls == [
        "https://acme.com/",
        "https://www.acme.com/",
        "http://acme.com/",
    ]


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("x"), httpx.ReadTimeout("x"), httpx.RemoteProtocolError("x")],
)
async def test_transport_errors_are_unreachable(error: httpx.TransportError) -> None:
    def handler(_r: httpx.Request) -> httpx.Response:
        raise error

    net = _Net(handler)

    result = await _probe(net)

    assert result.kind == "unreachable"
    assert len(net.requests) == 3, "each candidate is tried exactly once"


async def test_other_status_codes_are_ok_with_their_code() -> None:
    for status in (403, 404, 500):

        def handler(_r: httpx.Request, code: int = status) -> httpx.Response:
            return _ok("nope", code)

        result = await _probe(_Net(handler))

        assert (result.kind, result.status_code) == ("ok", status)


async def test_a_redirect_without_a_location_is_just_a_response() -> None:
    result = await _probe(_Net(lambda _r: httpx.Response(301, content=b"moved")))

    assert result.kind == "ok"
    assert result.status_code == 301


async def test_the_body_is_capped_at_the_configured_limit() -> None:
    net = _Net(lambda _r: _ok("x" * 1_200_000))

    assert len((await _probe(net)).body) == 1_048_576
    probe = net.probe(max_body_bytes=100_000)
    try:
        assert len((await probe.probe(_DOMAIN)).body) == 100_000
    finally:
        await probe.aclose()


class _Chunks(httpx.AsyncByteStream):
    """Sends some chunks, then stalls or breaks."""

    def __init__(self, chunks: list[bytes], error: Exception | None = None) -> None:
        self._chunks = chunks
        self._error = error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error
        await asyncio.sleep(30)


@pytest.mark.parametrize("error", [None, httpx.ReadError("reset")])
async def test_trouble_after_the_first_64_kib_keeps_the_page(
    error: Exception | None,
) -> None:
    body = [b"a" * 40_000, b"b" * 40_000]
    net = _Net(lambda _r: httpx.Response(200, stream=_Chunks(body, error)))
    probe = net.probe(timeout_s=1.2)
    try:
        result = await asyncio.wait_for(probe.probe(_DOMAIN), timeout=5)
    finally:
        await probe.aclose()

    assert result.kind == "ok"
    assert len(result.body) == 80_000
    assert net.urls == ["https://acme.com/"]


async def test_trouble_before_the_first_64_kib_is_still_unreachable() -> None:
    net = _Net(
        lambda _r: httpx.Response(
            200, stream=_Chunks([b"a" * 40_000], httpx.ReadError("reset"))
        )
    )

    result = await _probe(net)

    assert (result.kind, result.body, result.final_url) == ("unreachable", "", None)
    assert len(net.requests) == 3


async def test_a_body_that_is_not_utf8_is_decoded_with_replacement() -> None:
    result = await _probe(_Net(lambda _r: httpx.Response(200, content=b"caf\xe9 ok")))

    assert result.kind == "ok"
    assert result.body == "caf� ok"


async def test_the_total_timeout_makes_it_unreachable() -> None:
    async def slow(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return _ok()

    net = _Net(slow)
    probe = net.probe(timeout_s=0.05)
    try:
        result = await asyncio.wait_for(probe.probe(_DOMAIN), timeout=5)
    finally:
        await probe.aclose()

    assert result.kind == "unreachable"


# --- the log of an unreachable homepage --------------------------------------------


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "leadgen.clients.probe" and r.levelno >= logging.WARNING
    ]


async def test_an_unreachable_homepage_logs_the_error_type_of_each_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            raise httpx.ConnectTimeout("secret provider text")
        if request.url.path == "/":
            return _redirect("/start?token=secret")
        raise httpx.ReadError("secret provider text")

    net = _Net(handler, dns={"www.acme.com": _gai(socket.EAI_AGAIN)})

    assert (await _probe(net)).kind == "unreachable"

    assert _warnings(caplog) == [
        "homepage unreachable domain=acme.com errors=https://acme.com/ ConnectTimeout, "
        "https://www.acme.com/ gaierror, http://acme.com/ ReadError"
    ]
    # httpx logs its own requests; the worker keeps those off.
    ours = "".join(r.getMessage() for r in caplog.records if r.name != "httpx")
    assert "secret" not in ours


async def test_time_that_runs_out_is_logged_for_the_addresses_tried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def slow(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return _ok()

    probe = _Net(slow).probe(timeout_s=0.05)
    try:
        await probe.probe(_DOMAIN)
    finally:
        await probe.aclose()

    assert _warnings(caplog) == [
        "homepage unreachable domain=acme.com errors=https://acme.com/ TimeoutError"
    ]


@pytest.mark.parametrize("dns", [None, _gai(socket.EAI_NONAME), ["10.0.0.5"]])
async def test_other_answers_log_no_warning(
    caplog: pytest.LogCaptureFixture, dns: list[str] | OSError | None
) -> None:
    await _probe(_Net(lambda _r: _ok("nope", 500), default_dns=dns))

    assert _warnings(caplog) == []


# --- one page of the company -------------------------------------------------------


async def _visit(net: _Net, url: str) -> ProbeResult:
    probe = net.probe()
    try:
        return await probe.visit(url, _DOMAIN)
    finally:
        await probe.aclose()


async def test_a_visit_tries_one_address_and_reads_no_body() -> None:
    wire = _Wire(b"x" * 100)
    net = _Net(lambda _r: httpx.Response(200, stream=wire))

    result = await _visit(net, "https://acme.com/orders?page=2")

    assert (result.kind, result.status_code, result.body) == ("ok", 200, "")
    assert result.final_url == "https://acme.com/orders?page=2"
    assert net.urls == ["https://acme.com/orders?page=2"]
    assert wire.reads == 0


async def test_a_visit_never_follows_to_a_private_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    net = _Net(
        lambda _r: _redirect("https://intern.acme.com/orders"),
        dns={"intern.acme.com": ["10.0.0.5"]},
    )

    assert (await _visit(net, "https://acme.com/orders")).kind == "unsafe"
    assert net.urls == ["https://acme.com/orders"]
    assert _warnings(caplog) == []


async def test_a_visit_has_a_short_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(_r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return _ok()

    monkeypatch.setattr(HostProbe, "PAGE_TIMEOUT_S", 0.05)

    result = await asyncio.wait_for(
        _visit(_Net(slow), "https://acme.com/orders"), timeout=5
    )

    assert (result.kind, result.error_type) == ("unreachable", "TimeoutError")


async def test_an_ip_literal_redirect_target_is_unreachable_and_not_fetched() -> None:
    net = _Net(lambda _r: _redirect("http://203.0.113.9/"))

    result = await _probe(net)

    assert result.kind == "unreachable"
    assert net.urls == [
        "https://acme.com/",
        "https://www.acme.com/",
        "http://acme.com/",
    ]


@pytest.mark.parametrize("location", ["http://[bad/", "https://[::1/x", "http://[/"])
async def test_a_malformed_location_is_unreachable_and_raises_nothing(
    location: str,
) -> None:
    net = _Net(lambda _r: _redirect(location, 302))

    result = await _probe(net)

    assert result.kind == "unreachable"
    assert result.final_domain is None
    # Every candidate was tried once; nothing was fetched at the bad target.
    assert net.urls == [
        "https://acme.com/",
        "https://www.acme.com/",
        "http://acme.com/",
    ]


# --- bodies that declare a Content-Encoding (P1) ---


class _Wire(httpx.AsyncByteStream):
    """Wire bytes handed over in one chunk, counting how often they are read."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.size = len(data)
        self.reads = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.reads += 1
        yield self._data


def _encoded(wire: _Wire, encoding: str) -> httpx.Response:
    return httpx.Response(200, headers={"Content-Encoding": encoding}, stream=wire)


def _gzip_bomb() -> bytes:
    """A real one: 8 MiB of zeros, gzipped twice, about 100 bytes on the wire."""
    inner = gzip.compress(bytes(8 * 1024 * 1024), compresslevel=9)
    return gzip.compress(inner, compresslevel=9)


async def test_a_gzip_bomb_is_neither_read_nor_inflated() -> None:
    wire = _Wire(_gzip_bomb())
    assert wire.size < 1024, "the fixture really is a bomb"
    net = _Net(lambda _r: _encoded(wire, "gzip, gzip"))

    result = await _probe(net)

    assert result == ProbeResult(
        kind="ok",
        final_domain=None,
        status_code=200,
        body="",
        hops=0,
        final_url="https://acme.com/",
    )
    assert wire.reads == 0, "an encoded body is not even pulled off the wire"
    assert net.urls == ["https://acme.com/"]


@pytest.mark.parametrize(
    "encoding",
    ["gzip", "gzip, gzip", " GZip ", "deflate", "br", "zstd", "identity, gzip"],
)
async def test_any_declared_content_encoding_gives_an_empty_body(
    encoding: str,
) -> None:
    wire = _Wire(gzip.compress(b"<h1>Acme</h1>"))
    net = _Net(lambda _r: _encoded(wire, encoding))

    result = await _probe(net)

    assert (result.kind, result.status_code, result.body) == ("ok", 200, "")
    assert wire.reads == 0


@pytest.mark.parametrize("encoding", ["identity", "Identity", ""])
async def test_an_identity_content_encoding_is_read_as_it_is(encoding: str) -> None:
    wire = _Wire(b"<h1>Acme</h1>")
    net = _Net(lambda _r: _encoded(wire, encoding))

    result = await _probe(net)

    assert (result.kind, result.body) == ("ok", "<h1>Acme</h1>")


async def test_a_plain_parked_page_still_resolves_to_parked_domain() -> None:
    body = "<h1>This domain is for sale</h1><p>Related searches</p>"

    result = await _probe(_Net(lambda _r: _ok(body)))

    assert (result.kind, result.body) == ("ok", body)
    assert judge_identity(_DOMAIN, result) == IdentityFailure(
        "ParkedDomain", "parked or for-sale page"
    )


async def test_a_compressed_parked_page_is_not_evidence_and_fails_open() -> None:
    """The accepted trade-off: a page that ignores identity proves nothing."""
    body = "<h1>This domain is for sale</h1><p>Related searches</p>"
    wire = _Wire(gzip.compress(body.encode()))

    result = await _probe(_Net(lambda _r: _encoded(wire, "gzip")))

    assert result.kind == "ok"
    assert judge_identity(_DOMAIN, result) is None


# --- the factory ---


def test_the_probe_is_not_built_when_switched_off() -> None:
    assert build_host_probe(PipelineConfig(host_probe=False)) is None


async def test_the_real_client_asks_for_an_uncompressed_body() -> None:
    probe = build_host_probe(PipelineConfig())
    assert probe is not None
    try:
        request = probe._client.build_request("GET", "https://acme.com/")
        assert request.headers["Accept-Encoding"] == "identity"
        assert request.headers["User-Agent"] == (
            "Mozilla/5.0 (compatible; leadgen-probe/1.0)"
        )
    finally:
        await probe.aclose()


async def test_the_real_client_never_follows_redirects_and_names_itself() -> None:
    probe = build_host_probe(PipelineConfig(host_probe_timeout_s=7))
    assert probe is not None
    try:
        client = probe._client
        assert client.follow_redirects is False
        assert client.max_redirects == 0
        assert (
            client.headers["User-Agent"]
            == "Mozilla/5.0 (compatible; leadgen-probe/1.0)"
        )
        assert client.timeout == httpx.Timeout(10.0, connect=5.0)
        assert probe._timeout_s == 7
    finally:
        await probe.aclose()
