"""
Read a robots.txt file as RFC 9309 says (LG-020). Pure: no I/O.

The standard library's parser is not enough: it does not know which of two matching
rules is the more specific one, reads a group named "bot" as one for "TavilyBot",
and misses the first line of a file that starts with a byte order mark.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlsplit

# Our own user agent, and the one that Tavily opens pages with.
ROBOTS_AGENTS: Final[tuple[str, ...]] = ("leadgen-probe", "TavilyBot")

_ANY: Final = "*"
_AGENT_RE: Final = re.compile(r"[A-Za-z_-]+")
_ESCAPE_RE: Final = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED: Final[frozenset[str]] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)


def _normalize(path: str) -> str:
    """One spelling per path: the same octets are always written the same way."""

    def unescape(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else match.group(0).upper()

    ascii_only = "".join(
        char if char.isascii() else "".join(f"%{b:02X}" for b in char.encode())
        for char in path
    )
    return _ESCAPE_RE.sub(unescape, ascii_only)


@dataclass(frozen=True, slots=True)
class _Rule:
    allow: bool
    pattern: str

    def matches(self, path: str) -> bool:
        """``*`` is any text and a final ``$`` the end; otherwise a prefix."""
        pattern = self.pattern
        anchored = pattern.endswith("$")
        first, *rest = pattern.removesuffix("$").split("*")
        if not path.startswith(first):
            return False
        position = len(first)
        if not rest:
            return not anchored or position == len(path)
        *middle, last = rest
        # The earliest place for each part leaves the most room for the others.
        for part in middle:
            found = path.find(part, position)
            if found == -1:
                return False
            position = found + len(part)
        if anchored:
            return len(path) - len(last) >= position and path.endswith(last)
        return path.find(last, position) != -1


@dataclass(frozen=True, slots=True)
class RobotsRules:
    """The rules of one host. Without any rule every page is allowed."""

    _groups: dict[str, tuple[_Rule, ...]] = field(default_factory=dict, repr=False)

    def _allows(self, agent: str, path: str) -> bool:
        rules = self._groups.get(agent.lower())
        if rules is None:
            rules = self._groups.get(_ANY, ())
        matching = [rule for rule in rules if rule.matches(path)]
        # The longest pattern is the most specific one; "allow" wins a tie.
        best = max(matching, key=lambda r: (len(r.pattern), r.allow), default=None)
        return best is None or best.allow

    def allows(self, url: str, agents: Iterable[str] = ROBOTS_AGENTS) -> bool:
        """Whether every one of ``agents`` may read the page at ``url``."""
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        path = parts.path or "/"
        if path == "/robots.txt":
            return True
        path = _normalize(f"{path}?{parts.query}" if parts.query else path)
        return all(self._allows(agent, path) for agent in agents)


def _agent_of(value: str) -> str | None:
    if value.startswith(_ANY):
        return _ANY
    found = _AGENT_RE.match(value)
    return found.group(0).lower() if found else None


def parse_robots(text: str) -> RobotsRules:
    """The rules in ``text``. A line that makes no sense is skipped."""
    groups: dict[str, list[_Rule]] = {}
    agents: list[str] = []
    naming = False
    for line in text.removeprefix("\ufeff").splitlines():
        name, colon, value = line.partition("#")[0].partition(":")
        if not colon:
            continue
        name, value = name.strip().lower(), value.strip()
        if name == "user-agent":
            if not naming:
                agents = []
            naming = True
            if (agent := _agent_of(value)) is not None:
                agents.append(agent)
                # A group without rules still counts: it allows everything.
                groups.setdefault(agent, [])
        elif name in ("allow", "disallow"):
            naming = False
            if not value:
                continue
            rule = _Rule(allow=name == "allow", pattern=_normalize(value))
            for agent in agents:
                groups[agent].append(rule)
    return RobotsRules({agent: tuple(rules) for agent, rules in groups.items()})


__all__ = ["ROBOTS_AGENTS", "RobotsRules", "parse_robots"]
