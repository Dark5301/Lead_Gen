"""
The Tavily credits of one research (LG-020).

``research.max_credits`` holds for every attempt at one company together, so each
paid call is written down before it is made and corrected afterwards.
"""

from collections.abc import Awaitable, Callable, Sequence

from leadgen.clients.tavily import ExtractResult, SearchResult
from leadgen.domain.errors import UpstreamError
from leadgen.domain.research import (
    ExtractDepth,
    SearchDepth,
    billed,
    extract_credits,
    map_credits,
    search_credits,
)
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.services.deps import SearchClient, billed_extract, billed_map


class Credits:
    """
    What one research may spend, and what it has spent.

    ``on_change`` keeps the figure outside this process, so a retry of the task
    starts with what is left.
    """

    def __init__(
        self,
        limit: int,
        *,
        used: int = 0,
        on_change: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.limit = limit
        self.used = used
        self._on_change = on_change

    @property
    def left(self) -> int:
        return max(self.limit - self.used, 0)

    async def charge(self, amount: int) -> None:
        """Add ``amount``; a negative one gives back what a call did not cost."""
        if amount == 0:
            return
        self.used += amount
        if self._on_change is not None:
            await self._on_change(self.used)


class ChargedTavily:
    """
    Tavily, with every call charged to one research. Never refuses a call: whoever
    makes it checks first what it can cost.
    """

    def __init__(self, inner: SearchClient, credits: Credits) -> None:
        self._inner = inner
        self.credits = credits

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        rule = search_credits(depth)
        # A failed search may be billed as well, so this is never given back.
        await self.credits.charge(rule)
        result = await self._inner.search(
            query, depth=depth, raw=raw, include_domains=include_domains
        )
        await self.credits.charge(billed(rule, result.credits) - rule)
        return result

    async def map(
        self,
        url: str,
        *,
        max_depth: int,
        limit: int,
        select_domains: Sequence[str],
        exclude_paths: Sequence[str],
        timeout_s: float,
        allow_external: bool = False,
    ) -> list[str]:
        most = map_credits(limit)
        await self.credits.charge(most)
        try:
            urls = await self._inner.map(
                url,
                max_depth=max_depth,
                limit=limit,
                select_domains=select_domains,
                exclude_paths=exclude_paths,
                timeout_s=timeout_s,
                allow_external=allow_external,
            )
        except UpstreamError:
            # Billed by result, and there is none.
            await self.credits.charge(-most)
            raise
        await self.credits.charge(billed_map(urls) - most)
        return urls

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        most = extract_credits(len(urls))
        await self.credits.charge(most)
        try:
            result = await self._inner.extract(urls, timeout_s=timeout_s, depth=depth)
        except UpstreamError:
            await self.credits.charge(-most)
            raise
        await self.credits.charge(billed_extract(result) - most)
        return result

    async def aclose(self) -> None:
        """The client belongs to the process, not to one research."""


__all__ = ["ChargedTavily", "Credits"]
