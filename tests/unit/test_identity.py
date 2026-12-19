import pytest

from leadgen.clients.probe import ProbeKind, ProbeResult
from leadgen.services.identity import IdentityFailure, judge_identity

_PARKED_BODY = "<p>This domain is for sale</p><p>Related searches</p>"


def _result(
    kind: ProbeKind,
    *,
    final_domain: str | None = None,
    body: str = "",
    status: int | None = None,
) -> ProbeResult:
    return ProbeResult(
        kind=kind, final_domain=final_domain, status_code=status, body=body, hops=0
    )


def test_cross_domain_redirect_is_domain_redirected() -> None:
    failure = judge_identity(
        "companyname.com",
        _result("redirected", final_domain="northwestregisteredagent.com"),
    )
    assert failure == IdentityFailure(
        "DomainRedirected", "redirects to northwestregisteredagent.com"
    )


@pytest.mark.parametrize("host", ["sedoparking.com", "hugedomains.com", "dan.com"])
def test_redirect_to_parking_registrable_domain_is_parked(host: str) -> None:
    failure = judge_identity("example.com", _result("redirected", final_domain=host))
    assert failure == IdentityFailure(
        "ParkedDomain", f"redirects to parking host {host}"
    )


def test_ok_with_parked_body_is_parked() -> None:
    failure = judge_identity(
        "example.com", _result("ok", body=_PARKED_BODY, status=200)
    )
    assert failure == IdentityFailure("ParkedDomain", "parked or for-sale page")


def test_ok_with_one_phrase_passes() -> None:
    body = "<p>We sell hosting plans.</p><p>Related searches</p>"
    assert judge_identity("example.com", _result("ok", body=body, status=200)) is None


def test_ok_with_an_empty_body_passes() -> None:
    """A compressed response reaches the judge as ok with no body (P1)."""
    assert judge_identity("example.com", _result("ok", body="", status=200)) is None


def test_ok_with_ordinary_body_passes() -> None:
    assert (
        judge_identity("example.com", _result("ok", body="<h1>Acme</h1>", status=200))
        is None
    )


def test_unresolvable() -> None:
    failure = judge_identity("example.com", _result("unresolvable"))
    assert failure == IdentityFailure(
        "DomainUnresolvable", "no DNS record for apex or www"
    )


def test_unsafe() -> None:
    failure = judge_identity("example.com", _result("unsafe"))
    assert failure == IdentityFailure(
        "UnsafeAddress", "resolves to a non-public address"
    )


def test_unreachable_fails_open() -> None:
    assert judge_identity("example.com", _result("unreachable")) is None


def test_every_probe_kind_is_handled() -> None:
    kinds: tuple[ProbeKind, ...] = (
        "ok",
        "redirected",
        "unresolvable",
        "unsafe",
        "unreachable",
    )
    for kind in kinds:
        judge_identity("example.com", _result(kind, final_domain="other.com"))


# --- LG-016: a larger body must not change which sites count as parked ----------


@pytest.mark.parametrize(
    ("padding", "parked"), [("x " * 30_000, True), ("x " * 32_768, False)]
)
def test_only_the_first_64_kib_decide_whether_a_site_is_parked(
    padding: str, parked: bool
) -> None:
    result = _result("ok", body=padding + _PARKED_BODY, status=200)

    failure = judge_identity("example.com", result)

    assert (failure is not None) is parked


def test_the_64_kib_are_bytes_not_characters() -> None:
    result = _result("ok", body="\u00e9 " * 22_000 + _PARKED_BODY, status=200)

    assert judge_identity("example.com", result) is None
