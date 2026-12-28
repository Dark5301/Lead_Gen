"""
Record and replay the paid inputs of ``leadgen eval`` (LG-014, R14-10).

Record wraps the live host probe and Tavily client and keeps every answer.
Replay serves those answers back, so prompts and models are compared on the
same evidence with no Tavily spend and no live HTTP probe. The CLI reads and
writes the snapshot file; this module never touches the filesystem, Postgres
or Qdrant.
"""

import dataclasses
from collections.abc import Callable, Hashable, Iterable, Sequence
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
from leadgen.services.identity import judge_identity
from leadgen.services.research import (
    EXTRACT_DEPTH,
    FALLBACK_SEARCH_DEPTH,
    ResearchTrace,
    research_company,
)

# Version 2 (LG-016) records Map and Extract calls and the larger homepage body.
SNAPSHOT_SCHEMA_VERSION: Final[int] = 2
MAX_PROBE_BODY_CHARS: Final[int] = RESEARCH_MAX_PROBE_BODY_BYTES
_RESEARCH_ONLY: Final[str] = "eval records company research only"

type SearchKey = tuple[str, tuple[str, ...], SearchDepth, bool]
type MapKey = tuple[str, int, int, tuple[str, ...], tuple[str, ...], bool]
type ExtractKey = tuple[tuple[str, ...], ExtractDepth]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class RetrievalFingerprint(_Model):
    """The settings that decide which evidence a run retrieves and keeps."""

    host_probe: bool
    probe_body_max_bytes: int
    max_pages: int
    map_threshold: int
    map_limit: int
    map_depth: int
    extract_depth: ExtractDepth
    fallback_min_documents: int
    fallback_search_depth: SearchDepth
    tavily_max_results: int
    tavily_include_raw_content: str
    trim_head_chars: int
    trim_window_chars: int
    trim_max_chars_per_page: int


class SnapshotProbe(_Model):
    domain: NormalizedDomain
    kind: ProbeKind
    final_domain: NormalizedDomain | None
    status_code: int | None
    body: Annotated[str, Field(max_length=MAX_PROBE_BODY_CHARS)]
    hops: Annotated[int, Field(ge=0)]
    final_url: str | None = None


class SnapshotError(_Model):
    """A recorded Tavily failure."""

    retryable: bool
    status_code: int | None
    error_type: Annotated[str, Field(min_length=1, max_length=100)]


class _Call(_Model):
    """One recorded Tavily call: what was asked, and the answer or the error."""

    error: SnapshotError | None = None

    def answered(self) -> bool:
        raise NotImplementedError

    @model_validator(mode="after")
    def exactly_one(self) -> Self:
        if self.answered() == (self.error is not None):
            raise ValueError("a call holds exactly one of result or error")
        return self


class SnapshotSearch(_Call):
    query: Annotated[str, Field(min_length=1)]
    include_domains: tuple[NormalizedDomain, ...]
    depth: SearchDepth
    raw: bool
    result: SearchResult | None = None

    def answered(self) -> bool:
        return self.result is not None

    @property
    def key(self) -> SearchKey:
        return self.query, self.include_domains, self.depth, self.raw


class SnapshotMap(_Call):
    url: Annotated[str, Field(min_length=1)]
    max_depth: int
    limit: int
    select_domains: tuple[str, ...]
    exclude_paths: tuple[str, ...]
    allow_external: bool
    result: tuple[str, ...] | None = None

    def answered(self) -> bool:
        return self.result is not None

    @property
    def key(self) -> MapKey:
        return (
            self.url,
            self.max_depth,
            self.limit,
            self.select_domains,
            self.exclude_paths,
            self.allow_external,
        )


class SnapshotExtract(_Call):
    urls: Annotated[tuple[str, ...], Field(min_length=1)]
    depth: ExtractDepth
    result: ExtractResult | None = None

    def answered(self) -> bool:
        return self.result is not None

    @property
    def key(self) -> ExtractKey:
        return self.urls, self.depth


class EvalSnapshot(_Model):
    schema_version: Literal[2]
    recorded_at: AwareDatetime
    fingerprint: RetrievalFingerprint
    probes: list[SnapshotProbe]
    maps: list[SnapshotMap]
    extracts: list[SnapshotExtract]
    searches: list[SnapshotSearch]
    # The domains the recording run covered, in run order. None when unknown.
    selection: tuple[NormalizedDomain, ...] | None = None

    @model_validator(mode="before")
    @classmethod
    def known_version(cls, data: object) -> object:
        # Checked first: an old file would otherwise fail on every field.
        if isinstance(data, dict):
            version = data.get("schema_version")
            if version != SNAPSHOT_SCHEMA_VERSION:
                raise ValueError(
                    f"this version reads snapshot schema {SNAPSHOT_SCHEMA_VERSION} "
                    "only; re-record with the LG-016 research"
                )
        return data

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        domains = [p.domain for p in self.probes]
        if len(domains) != len(set(domains)):
            raise ValueError("duplicate probe domain")
        if len({m.key for m in self.maps}) != len(self.maps):
            raise ValueError("duplicate map key")
        if len({e.key for e in self.extracts}) != len(self.extracts):
            raise ValueError("duplicate extract key")
        if len({s.key for s in self.searches}) != len(self.searches):
            raise ValueError("duplicate search key")
        return self


def fingerprint_of(settings: Settings) -> RetrievalFingerprint:
    research = settings.research
    return RetrievalFingerprint(
        host_probe=settings.pipeline.host_probe,
        probe_body_max_bytes=research.probe_body_max_bytes,
        max_pages=research.max_pages,
        map_threshold=research.map_threshold,
        map_limit=research.map_limit,
        map_depth=research.map_depth,
        extract_depth=EXTRACT_DEPTH,
        fallback_min_documents=research.fallback_min_documents,
        fallback_search_depth=FALLBACK_SEARCH_DEPTH,
        tavily_max_results=settings.tavily.max_results,
        tavily_include_raw_content=settings.tavily.include_raw_content,
        trim_head_chars=research.trim_head_chars,
        trim_window_chars=research.trim_window_chars,
        trim_max_chars_per_page=research.trim_max_chars_per_page,
    )


def fingerprint_mismatch(
    recorded: RetrievalFingerprint, current: RetrievalFingerprint
) -> list[str]:
    """Names of the settings that make a replay invalid."""
    return [
        name
        for name in RetrievalFingerprint.model_fields
        if getattr(recorded, name) != getattr(current, name)
    ]


class SnapshotMergeError(ValueError):
    """Snapshots that cannot be replayed together. Names keys, never page text."""


def _merged[K: Hashable, V](
    parts: Iterable[Iterable[V]],
    key: Callable[[V], K],
    name: Callable[[V], str],
) -> list[V]:
    """Every item of every part; the same key in two parts is an error."""
    found: dict[K, V] = {}
    for number, part in enumerate(parts, start=1):
        for item in part:
            if key(item) in found:
                raise SnapshotMergeError(
                    f"the {name(item)} is in more than one snapshot "
                    f"(again in snapshot {number})"
                )
            found[key(item)] = item
    return list(found.values())


def merge_snapshots(snapshots: Sequence[EvalSnapshot]) -> EvalSnapshot:
    """
    One snapshot holding every answer of ``snapshots`` (LG-014-F1/S3).

    Every snapshot must have been recorded with the same retrieval settings, and
    no probe or call may appear in two of them: a duplicate is an error, never
    a silent choice between two answers.
    """
    if not snapshots:
        raise SnapshotMergeError("there are no snapshots to combine")
    first = snapshots[0]
    for number, other in enumerate(snapshots[1:], start=2):
        differing = fingerprint_mismatch(first.fingerprint, other.fingerprint)
        if differing:
            raise SnapshotMergeError(
                f"snapshot {number} was recorded with other settings: "
                + ", ".join(differing)
            )

    selection: tuple[NormalizedDomain, ...] | None = None
    if all(s.selection is not None for s in snapshots):
        selection = tuple(
            dict.fromkeys(d for s in snapshots for d in (s.selection or ()))
        )
    return EvalSnapshot(
        schema_version=2,
        recorded_at=max(s.recorded_at for s in snapshots),
        fingerprint=first.fingerprint,
        probes=_merged(
            (s.probes for s in snapshots),
            lambda p: p.domain,
            lambda p: f"probe for {p.domain}",
        ),
        maps=_merged(
            (s.maps for s in snapshots), lambda m: m.key, lambda m: f"map of {m.url}"
        ),
        extracts=_merged(
            (s.extracts for s in snapshots),
            lambda e: e.key,
            lambda e: f"extract of {e.urls[0]}",
        ),
        searches=_merged(
            (s.searches for s in snapshots),
            lambda q: q.key,
            lambda q: f"search {q.query!r}",
        ),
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


class RecordingProbe:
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


def _recorded_error(exc: UpstreamError) -> SnapshotError:
    return SnapshotError(
        retryable=exc.retryable,
        status_code=exc.status_code,
        error_type=exc.error_type,
    )


def _replayed_error(error: SnapshotError) -> UpstreamError:
    return UpstreamError(
        service="tavily",
        retryable=error.retryable,
        status_code=error.status_code,
        error_type=error.error_type,
    )


class SnapshotRecorder:
    """Keeps the latest answer for every probed domain and every Tavily call."""

    def __init__(self) -> None:
        self.probes: dict[str, SnapshotProbe] = {}
        self.maps: dict[MapKey, SnapshotMap] = {}
        self.extracts: dict[ExtractKey, SnapshotExtract] = {}
        self.searches: dict[SearchKey, SnapshotSearch] = {}

    def wrap_probe(self, inner: Prober) -> Prober:
        return RecordingProbe(inner, self.probes)

    def wrap_search(self, inner: SearchClient) -> SearchClient:
        return _RecordingTavily(inner, self)

    def build(
        self,
        *,
        fingerprint: RetrievalFingerprint,
        recorded_at: datetime,
        selection: Sequence[NormalizedDomain] | None = None,
    ) -> EvalSnapshot:
        return EvalSnapshot(
            schema_version=2,
            recorded_at=recorded_at,
            fingerprint=fingerprint,
            probes=list(self.probes.values()),
            maps=list(self.maps.values()),
            extracts=list(self.extracts.values()),
            searches=list(self.searches.values()),
            selection=None if selection is None else tuple(selection),
        )

    def counts(self) -> dict[str, int]:
        """How many answers of each kind are recorded so far."""
        return {
            "probes": len(self.probes),
            "maps": len(self.maps),
            "extracts": len(self.extracts),
            "searches": len(self.searches),
        }


class _RecordingTavily:
    """Wraps the metered client, so a recorded call is counted exactly once."""

    def __init__(self, inner: SearchClient, recorder: SnapshotRecorder) -> None:
        self._inner = inner
        self._recorder = recorder

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        if isinstance(query, DiscoveryQuery):
            raise TypeError(_RESEARCH_ONLY)

        def keep(
            result: SearchResult | None = None, error: SnapshotError | None = None
        ) -> None:
            call = SnapshotSearch(
                query=query,
                include_domains=tuple(include_domains),
                depth=depth,
                raw=raw,
                result=result,
                error=error,
            )
            self._recorder.searches[call.key] = call

        try:
            result = await self._inner.search(
                query, depth=depth, raw=raw, include_domains=include_domains
            )
        except UpstreamError as exc:
            if exc.service == "tavily":
                keep(error=_recorded_error(exc))
            raise
        keep(result)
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
        def keep(
            result: tuple[str, ...] | None = None, error: SnapshotError | None = None
        ) -> None:
            call = SnapshotMap(
                url=url,
                max_depth=max_depth,
                limit=limit,
                select_domains=tuple(select_domains),
                exclude_paths=tuple(exclude_paths),
                allow_external=allow_external,
                result=result,
                error=error,
            )
            self._recorder.maps[call.key] = call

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
        except UpstreamError as exc:
            if exc.service == "tavily":
                keep(error=_recorded_error(exc))
            raise
        keep(tuple(urls))
        return urls

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        def keep(
            result: ExtractResult | None = None, error: SnapshotError | None = None
        ) -> None:
            call = SnapshotExtract(
                urls=tuple(urls), depth=depth, result=result, error=error
            )
            self._recorder.extracts[call.key] = call

        try:
            result = await self._inner.extract(urls, timeout_s=timeout_s, depth=depth)
        except UpstreamError as exc:
            if exc.service == "tavily":
                keep(error=_recorded_error(exc))
            raise
        keep(result)
        return result

    async def aclose(self) -> None:
        await self._inner.aclose()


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
    """Serves recorded Tavily answers; anything not recorded is an error."""

    def __init__(self, snapshot: EvalSnapshot) -> None:
        self._maps = {m.key: m for m in snapshot.maps}
        self._extracts = {e.key: e for e in snapshot.extracts}
        self._searches = {s.key: s for s in snapshot.searches}

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        if isinstance(query, DiscoveryQuery):
            raise TypeError(_RESEARCH_ONLY)
        recorded = self._searches.get((query, tuple(include_domains), depth, raw))
        if recorded is not None and recorded.error is not None:
            raise _replayed_error(recorded.error)
        if recorded is None or recorded.result is None:
            raise SnapshotMissError("search", query)
        return recorded.result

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
        recorded = self._maps.get(
            (
                url,
                max_depth,
                limit,
                tuple(select_domains),
                tuple(exclude_paths),
                allow_external,
            )
        )
        if recorded is not None and recorded.error is not None:
            raise _replayed_error(recorded.error)
        if recorded is None or recorded.result is None:
            raise SnapshotMissError("map", url)
        return list(recorded.result)

    async def extract(
        self,
        urls: Sequence[str],
        *,
        timeout_s: float,
        depth: ExtractDepth = "basic",
    ) -> ExtractResult:
        recorded = self._extracts.get((tuple(urls), depth))
        if recorded is not None and recorded.error is not None:
            raise _replayed_error(recorded.error)
        if recorded is None or recorded.result is None:
            raise SnapshotMissError("extract", " ".join(urls))
        return recorded.result

    async def aclose(self) -> None:
        return None


def recording_deps(deps: PipelineDeps, recorder: SnapshotRecorder) -> PipelineDeps:
    """
    ``deps`` with its probe and Tavily client recorded.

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
    ``deps`` with its probe and Tavily client served from ``snapshot``.

    The copy shares the original's resources: close the original only.
    """
    return dataclasses.replace(
        deps,
        search_client=ReplaySearchClient(snapshot),
        host_probe=ReplayProbe(snapshot) if snapshot.fingerprint.host_probe else None,
    )


async def coverage_gaps(
    snapshot: EvalSnapshot, domains: Sequence[NormalizedDomain], settings: Settings
) -> list[str]:
    """
    What a replay of ``domains`` would ask for and the snapshot lacks.

    Which pages are fetched depends on the homepage, so this runs the research
    step itself on the recorded answers: offline, without a model. Names the
    first missing answer of each domain.
    """
    probes = ReplayProbe(snapshot)
    client = ReplaySearchClient(snapshot)
    gaps: list[str] = []
    for domain in domains:
        try:
            probe: ProbeResult | None = None
            if settings.pipeline.host_probe:
                probe = await probes.probe(domain)
                if judge_identity(domain, probe) is not None:
                    # The assessment ends here, before any research.
                    continue
            await research_company(
                client, domain, probe, settings.research, ResearchTrace()
            )
        except SnapshotMissError as exc:
            gaps.append(f"{exc.kind}:{exc.key}")
        except UpstreamError:
            # A recorded failure: the replay will end the same way.
            continue
    return gaps


__all__ = [
    "MAX_PROBE_BODY_CHARS",
    "SNAPSHOT_SCHEMA_VERSION",
    "EvalSnapshot",
    "RecordingProbe",
    "ReplayProbe",
    "ReplaySearchClient",
    "RetrievalFingerprint",
    "SearchKey",
    "SnapshotError",
    "SnapshotExtract",
    "SnapshotMap",
    "SnapshotMergeError",
    "SnapshotProbe",
    "SnapshotRecorder",
    "SnapshotSearch",
    "coverage_gaps",
    "fingerprint_mismatch",
    "fingerprint_of",
    "merge_snapshots",
    "recording_deps",
    "replay_deps",
]
