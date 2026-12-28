"""
Which pages we may read (LG-020): the robots.txt of every host we open.

One instance per process. It keeps the parsed rules of a host for a day and never
its file, and logs nothing but counts.
"""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Final, Literal, Protocol
from urllib.parse import urlsplit

from leadgen.clients.probe import RobotsAnswer, RobotsKind
from leadgen.utils.robots import RobotsRules, parse_robots

type RobotsVerdict = Literal["allowed", "disallowed", "no_answer"]

RULES_TTL_S: Final[float] = 24 * 3600.0
# A host that did not answer may answer soon: only long enough that one research
# does not wait for it again and again.
NO_ANSWER_TTL_S: Final[float] = 600.0
MAX_HOSTS: Final[int] = 5_000


class RobotsFetcher(Protocol):
    async def robots(self, host: str) -> RobotsAnswer: ...


@dataclass(frozen=True, slots=True)
class HostRules:
    """What one host answered, ready to use."""

    kind: RobotsKind
    rules: RobotsRules

    def verdict(self, url: str) -> RobotsVerdict:
        match self.kind:
            case "rules" | "no_rules":
                return "allowed" if self.rules.allows(url) else "disallowed"
            case "no_answer" | "unresolvable" | "unsafe":
                return "no_answer"


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return ""


class RobotsGate:
    def __init__(
        self,
        fetcher: RobotsFetcher,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetcher = fetcher
        self._clock = clock
        self._known: OrderedDict[str, tuple[float, HostRules]] = OrderedDict()

    async def host(self, host: str) -> HostRules:
        """The rules of ``host``, fetched at most once a day when it answers."""
        now = self._clock()
        known = self._known.get(host)
        if known is not None and known[0] > now:
            return known[1]
        answer = await self._fetcher.robots(host)
        rules = HostRules(answer.kind, parse_robots(answer.text))
        ttl = RULES_TTL_S if answer.kind in ("rules", "no_rules") else NO_ANSWER_TTL_S
        self._known[host] = (now + ttl, rules)
        self._known.move_to_end(host)
        while len(self._known) > MAX_HOSTS:
            self._known.popitem(last=False)
        return rules

    async def check(self, urls: Iterable[str]) -> dict[str, RobotsVerdict]:
        """
        The verdict for every page, each by the file of its own host.

        All hosts are asked at the same time, so this takes no longer than the
        slowest of them.
        """
        hosts = {url: _host(url) for url in urls}
        names = sorted({host for host in hosts.values() if host})
        rules = dict(
            zip(names, await asyncio.gather(*map(self.host, names)), strict=True)
        )
        return {
            url: rules[host].verdict(url) if host else "no_answer"
            for url, host in hosts.items()
        }


__all__ = [
    "MAX_HOSTS",
    "NO_ANSWER_TTL_S",
    "RULES_TTL_S",
    "HostRules",
    "RobotsFetcher",
    "RobotsGate",
    "RobotsVerdict",
]
