from dataclasses import dataclass
from typing import Literal

from leadgen.clients.probe import ProbeResult
from leadgen.domain.schemas import NormalizedDomain
from leadgen.utils.parking import PARKING_CHECK_BYTES, PARKING_DOMAINS, looks_parked


@dataclass(frozen=True, slots=True)
class IdentityFailure:
    error_type: Literal[
        "DomainRedirected", "ParkedDomain", "DomainUnresolvable", "UnsafeAddress"
    ]
    message: str


def _parking_text(body: str) -> str:
    """The first PARKING_CHECK_BYTES of the page, whatever more was read."""
    head = body.encode("utf-8")[:PARKING_CHECK_BYTES]
    return head.decode("utf-8", errors="replace")


def judge_identity(
    domain: NormalizedDomain, result: ProbeResult
) -> IdentityFailure | None:
    """
    Decide whether the host still is the company the lead names.

    Network failures (``unreachable``) and a page that is up and not parked both
    return None: the lead proceeds, because a probe that cannot reach a host
    says nothing about who owns it.
    """
    match result.kind:
        case "redirected":
            if result.final_domain in PARKING_DOMAINS:
                return IdentityFailure(
                    "ParkedDomain",
                    f"redirects to parking host {result.final_domain}",
                )
            return IdentityFailure(
                "DomainRedirected", f"redirects to {result.final_domain}"
            )
        case "ok" if looks_parked(_parking_text(result.body)):
            return IdentityFailure("ParkedDomain", "parked or for-sale page")
        case "unresolvable":
            return IdentityFailure(
                "DomainUnresolvable", "no DNS record for apex or www"
            )
        case "unsafe":
            return IdentityFailure("UnsafeAddress", "resolves to a non-public address")
        case _:
            return None
