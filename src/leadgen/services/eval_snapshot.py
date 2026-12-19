"""
Record and replay the paid inputs of ``leadgen eval`` (LG-014, R14-10).

Record wraps the live host probe and search client and keeps every answer.
Replay serves those answers back, so prompts and models are compared on the
same evidence with no Tavily spend and no live HTTP probe. The CLI reads and
writes the snapshot file; this module never touches the filesystem, Postgres
or Qdrant.
"""

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Final, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from leadgen.clients.probe import ProbeKind, ProbeResult
from leadgen.clients.tavily import ExtractResult, SearchResult
from leadgen.config.settings import RESEARCH_MAX_PROBE_BODY_BYTES, Settings
from leadgen.domain.errors import SnapshotMissError, UpstreamError
from leadgen.domain.research import ExtractDepth, SearchDepth
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.services.deps import PipelineDeps, Prober, SearchClient
from leadgen.services.enrichment import ENRICHMENT_QUERIES
from leadgen.services.identity import judge_identity

SNAPSHOT_SCHEMA_VERSION: Final[int] = 1
MAX_PROBE_BODY_CHARS: Final[int] = RESEARCH_MAX_PROBE_BODY_BYTES
_ENRICHMENT_ONLY: Final[str] = "eval records enrichment searches only"

type SearchKey = tuple[str, tuple[str, ...]]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class RetrievalFingerprint(_Model):
    """The settings that decide which evidence a run retrieves."""

    enrichment_queries: tuple[tuple[str, bool], ...]
    tavily_search_depth: str
    tavily_include_raw_content: str
    tavily_max_results: int
    tavily_chunks_per_source: int
    tavily_max_chars_per_source: int
    host_probe: bool


class SnapshotProbe(_Model):
    domain: NormalizedDomain
    kind: ProbeKind
    final_domain: NormalizedDomain | None
    status_code: int | None
    body: Annotated[str, Field(max_length=MAX_PROBE_BODY_CHARS)]
    hops: Annotated[int, Field(ge=0)]
    final_url: str | None = None


class SnapshotSearchError(_Model):
    retryable: bool
    status_code: int | None
    error_type: Annotated[str, Field(min_length=1, max_length=100)]


class SnapshotSearch(_Model):
    query: Annotated[str, Field(min_length=1)]
    include_domains: tuple[NormalizedDomain, ...]
    result: SearchResult | None = None
    error: SnapshotSearchError | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> Self:
        if (self.result is None) == (self.error is None):
            raise ValueError("a search holds exactly one of result or error")
        return self


class EvalSnapshot(_Model):
    schema_version: Literal[1]
    recorded_at: AwareDatetime
    fingerprint: RetrievalFingerprint
    probes: list[SnapshotProbe]
    searches: list[SnapshotSearch]
    # The domains the recording run covered, in run order. None for a snapshot
    # recorded before F1 or merged from several.
    selection: tuple[NormalizedDomain, ...] | None = None

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        domains = [p.domain for p in self.probes]
        if len(domains) != len(set(domains)):
            raise ValueError("duplicate probe domain")
        keys = [(s.query, s.include_domains) for s in self.searches]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate search key")
        return self


def fingerprint_of(settings: Settings) -> RetrievalFingerprint:
    queries = settings.pipeline.enrichment_queries_per_domain
    return RetrievalFingerprint(
        enrichment_queries=ENRICHMENT_QUERIES[:queries],
        tavily_search_depth=settings.tavily.search_depth,
        tavily_include_raw_content=settings.tavily.include_raw_content,
        tavily_max_results=settings.tavily.max_results,
        tavily_chunks_per_source=settings.tavily.chunks_per_source,
        tavily_max_chars_per_source=settings.tavily.max_chars_per_source,
        host_probe=settings.pipeline.host_probe,
    )


def fingerprint_mismatch(
    recorded: RetrievalFingerprint, current: RetrievalFingerprint
) -> list[str]:
    """
    Names of the fields that make a replay invalid.

    A replay may run a prefix of the recorded templates (R14-11): the recorded
    answers then cover everything it asks for.
    """
    differing: list[str] = []
    for name in RetrievalFingerprint.model_fields:
        if name == "enrichment_queries":
            wanted = current.enrichment_queries
            if recorded.enrichment_queries[: len(wanted)] != wanted:
                differing.append(name)
        elif getattr(recorded, name) != getattr(current, name):
            differing.append(name)
    return differing


class SnapshotMergeError(ValueError):
    """Snapshots that cannot be replayed together. Names keys, never page text."""


def _fingerprint_differences(
    first: RetrievalFingerprint, other: RetrievalFingerprint
) -> list[str]:
    return [
        name
        for name in RetrievalFingerprint.model_fields
        if getattr(first, name) != getattr(other, name)
    ]


def merge_snapshots(snapshots: Sequence[EvalSnapshot]) -> EvalSnapshot:
    """
    One snapshot holding every answer of ``snapshots`` (LG-014-F1/S3).

    Every snapshot must have been recorded with the same retrieval settings, and
    no probe or search may appear in two of them: a duplicate is an error, never
    a silent choice between two answers.
    """
    if not snapshots:
        raise SnapshotMergeError("there are no snapshots to combine")
    first = snapshots[0]
    for number, other in enumerate(snapshots[1:], start=2):
        differing = _fingerprint_differences(first.fingerprint, other.fingerprint)
        if differing:
            raise SnapshotMergeError(
                f"snapshot {number} was recorded with other settings: "
                + ", ".join(differing)
            )

    probes: dict[str, SnapshotProbe] = {}
    searches: dict[SearchKey, SnapshotSearch] = {}
    for number, snapshot in enumerate(snapshots, start=1):
        for probe in snapshot.probes:
            if probe.domain in probes:
                raise SnapshotMergeError(
                    f"the probe for {probe.domain} is in more than one snapshot "
                    f"(again in snapshot {number})"
                )
            probes[probe.domain] = probe
        for search in snapshot.searches:
            key = (search.query, search.include_domains)
            if key in searches:
                raise SnapshotMergeError(
                    f"the search {search.query!r} is in more than one snapshot "
                    f"(again in snapshot {number})"
                )
            searches[key] = search

    selection: tuple[NormalizedDomain, ...] | None = None
    if all(s.selection is not None for s in snapshots):
        selection = tuple(
            dict.fromkeys(d for s in snapshots for d in (s.selection or ()))
        )
    return EvalSnapshot(
        schema_version=1,
        recorded_at=max(s.recorded_at for s in snapshots),
        fingerprint=first.fingerprint,
        probes=list(probes.values()),
        searches=list(searches.values()),
        selection=selection,
    )


def _probe_result(probe: SnapshotProbe) -> ProbeResult:
    return ProbeResult(
        kind=probe.kind,
        final_domain=probe.final_domain,
        status_code=probe.status_code,
        body=probe.body,
        hops=probe.hops,
        final_url=probe.final_url,
    )


class _RecordingProbe:
    def __init__(self, inner: Prober, probes: dict[str, SnapshotProbe]) -> None:
        self._inner = inner
        self._probes = probes

    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        result = await self._inner.probe(domain)
        self._probes[domain] = SnapshotProbe(
            domain=domain,
            kind=result.kind,
            final_domain=result.final_domain,
            status_code=result.status_code,
            body=result.body,
            hops=result.hops,
            final_url=result.final_url,
        )
        return result

    async def aclose(self) -> None:
        await self._inner.aclose()


class _RecordingSearch:
    def __init__(
        self, inner: SearchClient, searches: dict[SearchKey, SnapshotSearch]
    ) -> None:
        self._inner = inner
        self._searches = searches

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        if isinstance(query, DiscoveryQuery):
            raise TypeError(_ENRICHMENT_ONLY)
        domains = tuple(include_domains)
        try:
            result = await self._inner.search(
                query, depth=depth, raw=raw, include_domains=include_domains
            )
        except UpstreamError as exc:
            if exc.service == "tavily":
                self._searches[(query, domains)] = SnapshotSearch(
                    query=query,
                    include_domains=domains,
                    error=SnapshotSearchError(
                        retryable=exc.retryable,
                        status_code=exc.status_code,
                        error_type=exc.error_type,
                    ),
                )
            raise
        self._searches[(query, domains)] = SnapshotSearch(
            query=query, include_domains=domains, result=result
        )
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
        raise TypeError(_ENRICHMENT_ONLY)

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        raise TypeError(_ENRICHMENT_ONLY)

    async def aclose(self) -> None:
        await self._inner.aclose()


class SnapshotRecorder:
    """Keeps the latest answer for every probed domain and every search."""

    def __init__(self) -> None:
        self._probes: dict[str, SnapshotProbe] = {}
        self._searches: dict[SearchKey, SnapshotSearch] = {}

    def wrap_probe(self, inner: Prober) -> Prober:
        return _RecordingProbe(inner, self._probes)

    def wrap_search(self, inner: SearchClient) -> SearchClient:
        return _RecordingSearch(inner, self._searches)

    def build(
        self,
        *,
        fingerprint: RetrievalFingerprint,
        recorded_at: datetime,
        selection: Sequence[NormalizedDomain] | None = None,
    ) -> EvalSnapshot:
        return EvalSnapshot(
            schema_version=1,
            recorded_at=recorded_at,
            fingerprint=fingerprint,
            probes=list(self._probes.values()),
            searches=list(self._searches.values()),
            selection=None if selection is None else tuple(selection),
        )

    def counts(self) -> tuple[int, int]:
        """``(probes, searches)`` recorded so far."""
        return len(self._probes), len(self._searches)


class ReplayProbe:
    def __init__(self, snapshot: EvalSnapshot) -> None:
        self._probes = {p.domain: p for p in snapshot.probes}

    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        recorded = self._probes.get(domain)
        if recorded is None:
            raise SnapshotMissError("probe", domain)
        return _probe_result(recorded)

    async def aclose(self) -> None:
        return None


class ReplaySearchClient:
    def __init__(self, snapshot: EvalSnapshot) -> None:
        self._searches: dict[SearchKey, SnapshotSearch] = {
            (s.query, s.include_domains): s for s in snapshot.searches
        }

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        if isinstance(query, DiscoveryQuery):
            raise TypeError(_ENRICHMENT_ONLY)
        recorded = self._searches.get((query, tuple(include_domains)))
        if recorded is not None:
            if recorded.result is not None:
                return recorded.result
            if recorded.error is not None:
                raise UpstreamError(
                    service="tavily",
                    retryable=recorded.error.retryable,
                    status_code=recorded.error.status_code,
                    error_type=recorded.error.error_type,
                )
        raise SnapshotMissError("search", query)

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
        raise TypeError(_ENRICHMENT_ONLY)

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        raise TypeError(_ENRICHMENT_ONLY)

    async def aclose(self) -> None:
        return None


def recording_deps(deps: PipelineDeps, recorder: SnapshotRecorder) -> PipelineDeps:
    """
    ``deps`` with its probe and search client recorded.

    The copy shares the original's resources: close the original only.
    """
    return dataclasses.replace(
        deps,
        search_client=recorder.wrap_search(deps.search_client),
        host_probe=(
            None if deps.host_probe is None else recorder.wrap_probe(deps.host_probe)
        ),
    )


def replay_deps(deps: PipelineDeps, snapshot: EvalSnapshot) -> PipelineDeps:
    """
    ``deps`` with its probe and search client served from ``snapshot``.

    The copy shares the original's resources: close the original only.
    """
    return dataclasses.replace(
        deps,
        search_client=ReplaySearchClient(snapshot),
        host_probe=ReplayProbe(snapshot) if snapshot.fingerprint.host_probe else None,
    )


def coverage_gaps(
    snapshot: EvalSnapshot,
    domains: Sequence[NormalizedDomain],
    current: RetrievalFingerprint,
) -> list[str]:
    """What a replay of ``domains`` would ask for and the snapshot lacks."""
    probes = {p.domain: p for p in snapshot.probes}
    searches = {(s.query, s.include_domains) for s in snapshot.searches}
    gaps: list[str] = []
    for domain in domains:
        if current.host_probe:
            probe = probes.get(domain)
            if probe is None:
                gaps.append(f"probe:{domain}")
            elif judge_identity(domain, _probe_result(probe)) is not None:
                # The assessment ends at the identity check, before any search.
                continue
        for template, site_only in current.enrichment_queries:
            query = template.format(domain=domain)
            if (query, (domain,) if site_only else ()) not in searches:
                gaps.append(f"search:{query}")
    return gaps


__all__ = [
    "MAX_PROBE_BODY_CHARS",
    "SNAPSHOT_SCHEMA_VERSION",
    "EvalSnapshot",
    "ReplayProbe",
    "ReplaySearchClient",
    "RetrievalFingerprint",
    "SearchKey",
    "SnapshotMergeError",
    "SnapshotProbe",
    "SnapshotRecorder",
    "SnapshotSearch",
    "SnapshotSearchError",
    "coverage_gaps",
    "fingerprint_mismatch",
    "fingerprint_of",
    "merge_snapshots",
    "recording_deps",
    "replay_deps",
]
