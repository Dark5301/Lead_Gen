"""LG-014 U14-20 to U14-30: eval record and replay."""

import ast
import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import SecretStr, ValidationError

import leadgen.cli.commands.eval as eval_command
import leadgen.services.eval_snapshot as snapshot_module
import leadgen.services.evaluation as evaluation
from leadgen import cli
from leadgen.agents.qualification import build_qualification_agent_v3
from leadgen.clients.probe import ProbeResult
from leadgen.clients.tavily import SearchResult
from leadgen.config.settings import (
    EmbeddingConfig,
    LLMConfig,
    PipelineConfig,
    PostgresConfig,
    QdrantConfig,
    RedisConfig,
    Settings,
    TavilyConfig,
    get_settings,
)
from leadgen.domain.errors import SnapshotMissError, UpstreamError
from leadgen.domain.research import SearchDepth
from leadgen.domain.schemas import DiscoveryQuery, NormalizedDomain
from leadgen.services.deps import PipelineDeps, Prober, QualifierV3, SearchClient
from leadgen.services.enrichment import ENRICHMENT_QUERIES, gather_documents
from leadgen.services.eval_snapshot import (
    EvalSnapshot,
    ReplayProbe,
    ReplaySearchClient,
    RetrievalFingerprint,
    SnapshotMergeError,
    SnapshotRecorder,
    SnapshotSearch,
    coverage_gaps,
    fingerprint_mismatch,
    fingerprint_of,
    merge_snapshots,
    recording_deps,
    replay_deps,
)
from leadgen.services.evaluation import (
    CATEGORY_EXPECTATION,
    QUOTAS,
    Category,
    EvalCase,
    EvalReport,
    run_eval,
)
from tests.support.pipeline import (
    FakeSearch,
    QualifyModel,
    SessionFactory,
    StubSearch,
    document,
    make_deps,
)

_REPO = Path(__file__).parents[2]
_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
_QUOTE = "Fax your purchase order to our order desk."
_SENTINEL = "SENTINEL-PAGE-CONTENT"


def _settings(**sections: Any) -> Settings:
    values: dict[str, Any] = {
        "postgres": PostgresConfig(
            dsn=SecretStr("postgresql+asyncpg://u:p@localhost/db")
        ),
        "redis": RedisConfig(url=SecretStr("redis://localhost:6379/0")),
        "tavily": TavilyConfig(api_key=SecretStr("tvly-test")),
        "llm": LLMConfig(api_key=SecretStr("sk-test")),
        "embedding": EmbeddingConfig(api_key=SecretStr("sk-embed"), dimension=64),
        "qdrant": QdrantConfig.model_validate(
            {"url": "http://localhost:6333", "api_key": "q-test"}
        ),
    }
    return Settings(_env_file=None, **(values | sections))


def _ok_probe(body: str = "<h1>Welcome</h1>") -> ProbeResult:
    return ProbeResult(kind="ok", final_domain=None, status_code=200, body=body, hops=0)


_PARKED = _ok_probe("This domain is for sale. Buy this domain today.")
_REDIRECTED = ProbeResult(
    kind="redirected",
    final_domain="other.com",
    status_code=None,
    body="",
    hops=1,
)


class _FakeProbe:
    def __init__(self, results: dict[str, ProbeResult] | None = None) -> None:
        self._results = results or {}
        self.calls: list[str] = []

    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        self.calls.append(domain)
        return self._results.get(domain, _ok_probe())

    async def aclose(self) -> None:
        return None


class _FailingSearch(StubSearch):
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        raise self._error

    async def aclose(self) -> None:
        return None


class _ForbiddenSearch(FakeSearch):
    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        raise AssertionError("replay must not search")


class _ForbiddenProbe:
    async def probe(self, domain: NormalizedDomain) -> ProbeResult:
        raise AssertionError("replay must not probe")

    async def aclose(self) -> None:
        return None


class _Forbidden:
    """Stands in for the database, Qdrant and the embedder: any use fails."""

    def __call__(self, *_a: object, **_k: object) -> None:
        raise AssertionError("replay must not write anything")

    def __getattr__(self, name: str) -> None:
        raise AssertionError(f"replay must not write anything ({name})")


def _tavily_error() -> UpstreamError:
    return UpstreamError(
        service="tavily",
        retryable=True,
        status_code=503,
        error_type="HTTPStatusError",
    )


def _round_trip(recorder: SnapshotRecorder, settings: Settings) -> EvalSnapshot:
    built = recorder.build(fingerprint=fingerprint_of(settings), recorded_at=_NOW)
    return EvalSnapshot.model_validate_json(built.model_dump_json(indent=2))


def _fingerprint(**overrides: Any) -> RetrievalFingerprint:
    base = fingerprint_of(_settings()).model_dump()
    return RetrievalFingerprint.model_validate(base | overrides)


# --- U14-20: fingerprint ---------------------------------------------------------


def test_the_fingerprint_mirrors_the_settings() -> None:
    settings = _settings()

    fingerprint = fingerprint_of(settings)

    assert fingerprint.model_dump() == {
        "enrichment_queries": ENRICHMENT_QUERIES[:2],
        "tavily_search_depth": "advanced",
        "tavily_include_raw_content": "markdown",
        "tavily_max_results": settings.tavily.max_results,
        "tavily_chunks_per_source": settings.tavily.chunks_per_source,
        "tavily_max_chars_per_source": settings.tavily.max_chars_per_source,
        "host_probe": True,
    }
    assert fingerprint_mismatch(fingerprint, fingerprint_of(settings)) == []


def test_a_changed_tavily_limit_is_named() -> None:
    assert fingerprint_mismatch(
        _fingerprint(), _fingerprint(tavily_max_chars_per_source=1000)
    ) == ["tavily_max_chars_per_source"]


def test_replay_may_run_a_prefix_of_the_recorded_templates() -> None:
    three = _fingerprint(enrichment_queries=ENRICHMENT_QUERIES[:3])
    two = _fingerprint(enrichment_queries=ENRICHMENT_QUERIES[:2])

    assert fingerprint_mismatch(three, two) == []
    assert fingerprint_mismatch(two, three) == ["enrichment_queries"]


# --- U14-21: snapshot validation --------------------------------------------------


def _snapshot_dict(**overrides: Any) -> dict[str, Any]:
    probe = {
        "domain": "example.com",
        "kind": "ok",
        "final_domain": None,
        "status_code": 200,
        "body": "",
        "hops": 0,
    }
    search = {
        "query": "q",
        "include_domains": [],
        "result": {"query": "q", "documents": [], "response_time_s": 0.0},
    }
    return {
        "schema_version": 1,
        "recorded_at": _NOW.isoformat(),
        "fingerprint": _fingerprint().model_dump(mode="json"),
        "probes": [probe],
        "searches": [search],
    } | overrides


def _validate(data: dict[str, Any]) -> EvalSnapshot:
    return EvalSnapshot.model_validate_json(json.dumps(data))


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {
            "result": {"query": "q", "documents": [], "response_time_s": 0.0},
            "error": {"retryable": True, "status_code": 1, "error_type": "X"},
        },
    ],
    ids=["neither", "both"],
)
def test_a_search_holds_exactly_one_answer(extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="exactly one of result or error"):
        SnapshotSearch.model_validate({"query": "q", "include_domains": ()} | extra)


@pytest.mark.parametrize(
    ("key", "message"),
    [("probes", "duplicate probe domain"), ("searches", "duplicate search key")],
)
def test_duplicate_keys_are_rejected(key: str, message: str) -> None:
    data = _snapshot_dict()
    data[key] = data[key] * 2

    with pytest.raises(ValidationError, match=message):
        _validate(data)


def test_another_schema_version_is_rejected() -> None:
    with pytest.raises(ValidationError, match="schema_version"):
        _validate(_snapshot_dict(schema_version=2))


def test_a_snapshot_survives_a_json_round_trip() -> None:
    snapshot = _validate(_snapshot_dict())

    assert EvalSnapshot.model_validate_json(snapshot.model_dump_json()) == snapshot


# --- U14-22: recording ------------------------------------------------------------


async def test_the_recorder_keeps_and_returns_each_answer() -> None:
    recorder = SnapshotRecorder()
    probe = recorder.wrap_probe(_FakeProbe({"a.com": _REDIRECTED}))
    search = recorder.wrap_search(FakeSearch([document("https://a.com/x")]))

    probed = await probe.probe("a.com")
    found = await search.search(
        "a.com things", include_domains=("a.com",), depth="advanced", raw=True
    )
    await probe.aclose()
    await search.aclose()

    assert probed is _REDIRECTED
    assert found.documents == [document("https://a.com/x")]
    snapshot = _round_trip(recorder, _settings())
    assert recorder.counts() == (1, 1)
    assert snapshot.probes[0].final_domain == "other.com"
    assert snapshot.searches[0].include_domains == ("a.com",)
    assert snapshot.searches[0].result == found


async def test_a_tavily_error_is_recorded_and_raised() -> None:
    recorder = SnapshotRecorder()
    error = _tavily_error()

    with pytest.raises(UpstreamError) as info:
        await recorder.wrap_search(_FailingSearch(error)).search(
            "q", depth="advanced", raw=True
        )

    assert info.value is error
    recorded = _round_trip(recorder, _settings()).searches[0]
    assert recorded.result is None
    assert recorded.error is not None
    assert recorded.error.model_dump() == {
        "retryable": True,
        "status_code": 503,
        "error_type": "HTTPStatusError",
    }


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("boom"),
        UpstreamError(service="llm", retryable=False, status_code=None, error_type="X"),
    ],
    ids=["other", "other-service"],
)
async def test_other_errors_are_raised_and_not_recorded(error: Exception) -> None:
    recorder = SnapshotRecorder()

    with pytest.raises(type(error)):
        await recorder.wrap_search(_FailingSearch(error)).search(
            "q", depth="advanced", raw=True
        )

    assert recorder.counts() == (0, 0)


async def test_discovery_searches_are_refused() -> None:
    query = DiscoveryQuery(
        query="industrial distributors",
        topic="general",
        time_range=None,
        exclude_domains=[],
        rationale="Finds distributors.",
    )
    recorder = SnapshotRecorder()
    inner = FakeSearch()
    replay = ReplaySearchClient(_validate(_snapshot_dict()))

    for client in (recorder.wrap_search(inner), replay):
        with pytest.raises(TypeError, match="enrichment searches only"):
            await client.search(query, depth="advanced", raw=True)

    assert inner.calls == 0


# --- U14-23 and U14-24: replay -----------------------------------------------------


async def test_replay_returns_what_was_recorded() -> None:
    recorder = SnapshotRecorder()
    live = await recorder.wrap_search(FakeSearch([document("https://a.com/x")])).search(
        "ok query", depth="advanced", raw=True
    )
    await recorder.wrap_probe(_FakeProbe()).probe("a.com")
    with pytest.raises(UpstreamError):
        await recorder.wrap_search(_FailingSearch(_tavily_error())).search(
            "bad query", depth="advanced", raw=True
        )
    snapshot = _round_trip(recorder, _settings())

    search: SearchClient = ReplaySearchClient(snapshot)
    probe: Prober = ReplayProbe(snapshot)

    assert await search.search("ok query", depth="advanced", raw=True) == live
    assert await probe.probe("a.com") == _ok_probe()
    with pytest.raises(UpstreamError) as info:
        await search.search("bad query", depth="advanced", raw=True)
    error = info.value
    assert (error.service, error.retryable, error.status_code, error.error_type) == (
        "tavily",
        True,
        503,
        "HTTPStatusError",
    )
    with pytest.raises(SnapshotMissError) as missed_search:
        await search.search(
            "ok query", include_domains=("a.com",), depth="advanced", raw=True
        )
    with pytest.raises(SnapshotMissError) as missed_probe:
        await probe.probe("b.com")
    assert (missed_search.value.kind, missed_search.value.key) == ("search", "ok query")
    assert (missed_probe.value.kind, missed_probe.value.key) == ("probe", "b.com")
    await search.aclose()
    await probe.aclose()


class _HalfSearch(FakeSearch):
    """The site-restricted overview works; the second template fails."""

    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        if "request a quote" in str(query):
            raise _tavily_error()
        return await super().search(
            query, depth=depth, raw=raw, include_domains=include_domains
        )


async def test_a_partly_failed_retrieval_replays_the_same() -> None:
    recorder = SnapshotRecorder()
    search = recorder.wrap_search(_HalfSearch([document("https://a.com/x")]))
    live = await gather_documents(search, "a.com", queries=2, max_chars=8000)

    replayed = await gather_documents(
        ReplaySearchClient(_round_trip(recorder, _settings())),
        "a.com",
        queries=2,
        max_chars=8000,
    )

    assert replayed == live
    assert replayed[1] == 1
    assert len(replayed[0]) == 1


# --- U14-25 and U14-26: record then replay -----------------------------------------

_DOMAINS: dict[str, Category] = {
    "good.com": "positive_target",
    "parked.com": "parked",
    "casino.com": "not_a_fit",
    "empty.com": "blog_media",
}


class _PerDomainSearch(FakeSearch):
    async def search(
        self,
        query: DiscoveryQuery | str,
        *,
        depth: SearchDepth,
        raw: bool,
        include_domains: Sequence[NormalizedDomain] = (),
    ) -> SearchResult:
        self.calls += 1
        text = str(query)
        domain = text.split(" ", 1)[0]
        pages = {
            "good.com": [document("https://good.com/order", _QUOTE)],
            "casino.com": [document("https://casino.com/", "Online gambling hall.")],
        }
        return SearchResult(
            query=text, documents=pages.get(domain, []), response_time_s=0.5
        )


_V3_ARGS: dict[str, Any] = {
    "company_name": "Good Supply",
    "estimated_tech_maturity": "Legacy",
    "source_quotes": [{"document_index": 0, "text": "Fax your purchase order"}],
    "pain_points_detected": ["Faxed orders"],
    "needs_automation": True,
    "ai_readiness_score": 8,
    "personalized_pitch_angle": "Automate order entry.",
    "reasoning": "Fax orders are quoted.",
}


def _case(domain: str, category: Category) -> EvalCase:
    expected, error_type = CATEGORY_EXPECTATION[category]
    return EvalCase.model_validate(
        {
            "domain": domain,
            "category": category,
            "expected": expected,
            "expected_error_type": error_type,
            "reviewed": True,
            "verified_on": date(2026, 12, 11),
            "note": "Observed on the live site during review.",
        }
    )


_CASES = [_case(domain, category) for domain, category in _DOMAINS.items()]


def _pipeline(settings: Settings, *, search: FakeSearch, probe: Prober) -> PipelineDeps:
    forbidden: Any = _Forbidden()
    deps = make_deps(
        settings,
        cast("SessionFactory", forbidden),
        search=search,
        embedder=forbidden,
        store=forbidden,
        model=QualifyModel(_V3_ARGS).build(),
        qualifier=QualifierV3(build_qualification_agent_v3(settings.llm, "prompt")),
        host_probe=probe,
    )
    return deps


async def _record(settings: Settings) -> tuple[EvalReport, EvalSnapshot]:
    recorder = SnapshotRecorder()
    deps = _pipeline(
        settings,
        search=_PerDomainSearch(),
        probe=_FakeProbe({"parked.com": _PARKED}),
    )
    report = await run_eval(recording_deps(deps, recorder), _CASES, source="record")
    return report, _round_trip(recorder, settings)


async def test_a_replay_reproduces_the_recorded_run_offline() -> None:
    settings = _settings(pipeline=PipelineConfig(disqualifier_tokens=("gambling",)))
    live, snapshot = await _record(settings)
    base = _pipeline(settings, search=_ForbiddenSearch(), probe=_ForbiddenProbe())

    replayed = await run_eval(
        replay_deps(base, snapshot),
        _CASES,
        source="replay",
        snapshot_sha256="f" * 64,
    )

    assert [(o.domain, o.status, o.error_type) for o in live.outcomes] == [
        ("good.com", "QUALIFIED", None),
        ("parked.com", "FAILED", "ParkedDomain"),
        ("casino.com", "FAILED", "ComplianceExcluded"),
        ("empty.com", "FAILED", "NoEvidence"),
    ]
    assert replayed.outcomes == live.outcomes
    assert replayed.outcomes[0].context_sha256 is not None
    assert (replayed.outcomes[0].quotes_total, replayed.llm_requests) == (1, 1)
    assert replayed.tavily_searches == live.tavily_searches
    assert coverage_gaps(snapshot, list(_DOMAINS), fingerprint_of(settings)) == []


def test_replay_deps_drop_the_probe_when_none_was_recorded() -> None:
    settings = _settings(pipeline=PipelineConfig(host_probe=False))
    recorder = SnapshotRecorder()
    deps = _pipeline(settings, search=_ForbiddenSearch(), probe=_ForbiddenProbe())

    replayed = replay_deps(deps, _round_trip(recorder, settings))

    assert replayed.host_probe is None
    assert replayed.session_factory is deps.session_factory


# --- U14-27: coverage ---------------------------------------------------------------


async def _recorded_snapshot(*domains: str) -> EvalSnapshot:
    recorder = SnapshotRecorder()
    probes = recorder.wrap_probe(
        _FakeProbe({"parked.com": _PARKED, "moved.com": _REDIRECTED})
    )
    search = recorder.wrap_search(FakeSearch())
    for domain in domains:
        probed = await probes.probe(domain)
        if probed.kind == "ok" and probed is not _PARKED:
            await gather_documents(search, domain, queries=2, max_chars=8000)
    return _round_trip(recorder, _settings())


async def test_failed_identity_needs_no_searches() -> None:
    snapshot = await _recorded_snapshot("good.com", "parked.com", "moved.com")

    assert (
        coverage_gaps(snapshot, ["good.com", "parked.com", "moved.com"], _fingerprint())
        == []
    )


async def test_missing_probes_and_searches_are_reported() -> None:
    snapshot = await _recorded_snapshot("good.com")
    thinner = snapshot.model_dump(mode="json")
    del thinner["searches"][1]
    missing_query = ENRICHMENT_QUERIES[1][0].format(domain="good.com")

    gaps = coverage_gaps(_validate(thinner), ["good.com"], _fingerprint())
    assert gaps == [f"search:{missing_query}"]

    unprobed = coverage_gaps(snapshot, ["new.com"], _fingerprint())
    assert unprobed[0] == "probe:new.com"
    assert len(unprobed) == 3


# --- U14-28: report fields ------------------------------------------------------------


async def test_run_eval_names_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(
        llm=LLMConfig(
            api_key=SecretStr("sk-test"),
            model="openai:gpt-5.4-mini",
            temperature=None,
            reasoning_effort="low",
        )
    )
    deps = _pipeline(settings, search=_PerDomainSearch(), probe=_FakeProbe())

    report = await run_eval(deps, _CASES[:1], source="replay", snapshot_sha256="b" * 64)

    assert (report.source, report.llm_model, report.reasoning_effort) == (
        "replay",
        "openai:gpt-5.4-mini",
        "low",
    )
    assert report.snapshot_sha256 == "b" * 64
    assert report.prompt_version == "v3"
    digest = report.outcomes[0].context_sha256
    assert digest is not None
    assert len(digest) == 64

    p6 = next(c for c in evaluation.score(report).criteria if c.id == "P6")
    assert p6.passed
    assert "cited prompt (v2/v3/v4) (ran v3)" in p6.detail


# --- LG-014-F1/S3: merging snapshots ---------------------------------------------


def _part(
    domain: str, *, selection: list[str] | None = None, **fp: Any
) -> EvalSnapshot:
    data = _snapshot_dict(
        probes=[
            {
                "domain": domain,
                "kind": "ok",
                "final_domain": None,
                "status_code": 200,
                "body": "",
                "hops": 0,
            }
        ],
        searches=[
            {
                "query": f"{domain} overview",
                "include_domains": [domain],
                "result": {
                    "query": f"{domain} overview",
                    "documents": [],
                    "response_time_s": 0.0,
                },
            }
        ],
        fingerprint=_fingerprint(**fp).model_dump(mode="json"),
    )
    if selection is not None:
        data["selection"] = selection
    return _validate(data)


def test_a_legacy_snapshot_without_a_selection_still_loads() -> None:
    assert _validate(_snapshot_dict()).selection is None


def test_merge_unites_the_answers_and_the_selection() -> None:
    merged = merge_snapshots(
        [
            _part("a.com", selection=["a.com"]),
            _part("b.com", selection=["b.com"]),
        ]
    )

    assert [p.domain for p in merged.probes] == ["a.com", "b.com"]
    assert [s.query for s in merged.searches] == ["a.com overview", "b.com overview"]
    assert merged.selection == ("a.com", "b.com")
    assert merged.fingerprint == _fingerprint()


def test_merge_forgets_the_selection_when_one_part_has_none() -> None:
    merged = merge_snapshots([_part("a.com", selection=["a.com"]), _part("b.com")])

    assert merged.selection is None


def test_merge_of_one_snapshot_keeps_it() -> None:
    only = _part("a.com", selection=["a.com"])

    assert merge_snapshots([only]).probes == only.probes


def test_merge_needs_at_least_one_snapshot() -> None:
    with pytest.raises(SnapshotMergeError, match="no snapshots"):
        merge_snapshots([])


def test_merge_rejects_a_duplicate_probe() -> None:
    with pytest.raises(SnapshotMergeError, match=r"probe for a\.com .* snapshot 2"):
        merge_snapshots([_part("a.com"), _part("a.com")])


def test_merge_rejects_a_duplicate_search_on_its_own() -> None:
    other = _part("b.com")
    clash = _validate(
        _snapshot_dict(
            probes=[],
            searches=[s.model_dump(mode="json") for s in _part("a.com").searches],
        )
    )

    with pytest.raises(SnapshotMergeError, match=r"search 'a\.com overview'"):
        merge_snapshots([_part("a.com"), other, clash])


def test_merge_rejects_other_retrieval_settings_and_names_them() -> None:
    with pytest.raises(SnapshotMergeError, match=r"snapshot 2 .* tavily_max_results"):
        merge_snapshots([_part("a.com"), _part("b.com", tavily_max_results=3)])


# --- U14-29: CLI ----------------------------------------------------------------------

_REQUIRED_ENV = {
    "LEADGEN_POSTGRES__DSN": "postgresql+asyncpg://u:hunter2@localhost:1/leadgen",
    "LEADGEN_REDIS__URL": "redis://localhost:1/0",
    "LEADGEN_TAVILY__API_KEY": "tvly-test",
    "LEADGEN_LLM__API_KEY": "sk-test",
    "LEADGEN_EMBEDDING__API_KEY": "sk-test",
    "LEADGEN_QDRANT__URL": "http://localhost:1",
    "LEADGEN_QDRANT__API_KEY": "qdrant-test",
}


class _CliPipeline:
    """Replaces build_pipeline_deps; counts what would have cost money."""

    def __init__(self) -> None:
        self.builds = 0
        self.search = FakeSearch(
            [document("https://site0.com/order", f"{_QUOTE} {_SENTINEL}")]
        )
        self.probe = _FakeProbe()

    async def build(self, settings: Settings, **kwargs: Any) -> PipelineDeps:
        assert kwargs == {"prepare_store": False}
        self.builds += 1
        return _pipeline(settings, search=self.search, probe=self.probe)


@pytest.fixture
def fake_pipeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _CliPipeline:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "configure_telemetry", lambda *_a, **_k: None)
    for key, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    fake = _CliPipeline()
    monkeypatch.setattr(eval_command, "build_pipeline_deps", fake.build)

    async def close(deps: object) -> None:
        return None

    monkeypatch.setattr(eval_command, "close_pipeline_deps", close)
    _write_labels(tmp_path / "labels.toml")
    return fake


def _write_labels(path: Path) -> None:
    categories = [c for c, minimum in QUOTAS.items() for _ in range(minimum)]
    lines = ["schema_version = 1", ""]
    for n, category in enumerate(categories):
        expected, error_type = CATEGORY_EXPECTATION[category]
        lines += [
            "[[case]]",
            f'domain = "site{n}.com"',
            f'category = "{category}"',
            f'expected = "{expected}"',
            "reviewed = true",
            "verified_on = 2026-12-11",
            'note = "Observed on the live site during review."',
        ]
        if error_type is not None:
            lines.append(f'expected_error_type = "{error_type}"')
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def _eval(*extra: str) -> int:
    return cli.main(["eval", "run", "--labels", "labels.toml", *extra])


@pytest.mark.parametrize(
    "extra",
    [
        ("--record", "a.json", "--replay", "b.json"),
        ("--force",),
        ("--replay", "b.json", "--force"),
        ("--record", "missing-dir/a.json"),
    ],
    ids=["both-modes", "force-alone", "force-replay", "no-parent"],
)
def test_bad_record_usage_exits_2(
    fake_pipeline: _CliPipeline, extra: tuple[str, ...]
) -> None:
    assert _eval(*extra) == 2
    assert fake_pipeline.builds == 0


def test_record_does_not_overwrite_without_force(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("snap.json").write_text("keep me", encoding="utf-8")

    assert _eval("--record", "snap.json") == 2

    assert "snapshot snap.json exists; use --force" in capsys.readouterr().err
    assert Path("snap.json").read_text(encoding="utf-8") == "keep me"
    assert fake_pipeline.builds == 0

    assert _eval("--record", "snap.json", "--force") == 1
    assert Path("snap.json").read_text(encoding="utf-8").startswith("{")


def test_record_then_replay(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _eval("--record", "snap.json") == 1  # FAIL by verdict, not a usage error

    captured = capsys.readouterr()
    recorded = json.loads(captured.out)["report"]
    assert recorded["source"] == "record"
    assert recorded["snapshot_sha256"] is None
    assert "wrote snapshot snap.json probes=30 searches=60 sha256=" in captured.err
    assert "source record" in captured.err
    assert not Path("snap.json.tmp").exists()
    paid = fake_pipeline.search.calls

    assert _eval("--replay", "snap.json") == 1

    captured = capsys.readouterr()
    replayed = json.loads(captured.out)
    assert replayed["report"]["source"] == "replay"
    assert len(replayed["report"]["snapshot_sha256"]) == 64
    assert replayed["report"]["outcomes"] == recorded["outcomes"]
    assert replayed["verdict"]["verdict"] == "FAIL"
    assert fake_pipeline.search.calls == paid == 60
    assert len(fake_pipeline.probe.calls) == 30
    assert _SENTINEL not in captured.out + captured.err


def test_a_snapshot_that_cannot_be_written_keeps_the_report(
    fake_pipeline: _CliPipeline,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(*_a: object) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr("os.replace", refuse)

    assert _eval("--record", "snap.json") == 1

    captured = capsys.readouterr()
    assert "cannot write snapshot snap.json" in captured.err
    assert json.loads(captured.out)["report"]["source"] == "record"
    assert list(Path().glob("snap.json*")) == []


def _recorded_file(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    _eval("--record", "snap.json")
    capsys.readouterr()
    data: dict[str, Any] = json.loads(Path("snap.json").read_text(encoding="utf-8"))
    return data


def _assert_refused(
    fake: _CliPipeline, capsys: pytest.CaptureFixture[str], *needles: str
) -> None:
    builds = fake.builds
    assert _eval("--replay", "snap.json") == 2
    captured = capsys.readouterr()
    for needle in needles:
        assert needle in captured.err
    assert _SENTINEL not in captured.out + captured.err
    assert captured.out == ""
    assert fake.builds == builds


def test_replaying_a_missing_file_exits_2(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _assert_refused(fake_pipeline, capsys, "cannot read snapshot snap.json")


def test_replaying_an_invalid_file_exits_2(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _recorded_file(capsys)
    data["searches"][0]["result"]["documents"][0]["url"] = _SENTINEL
    Path("snap.json").write_text(json.dumps(data), encoding="utf-8")

    _assert_refused(
        fake_pipeline,
        capsys,
        "snapshot snap.json is invalid:",
        "searches.0.result.documents.0.url",
    )


def test_replaying_with_other_retrieval_settings_exits_2(
    fake_pipeline: _CliPipeline,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _recorded_file(capsys)
    monkeypatch.setenv("LEADGEN_TAVILY__MAX_RESULTS", "3")
    monkeypatch.setenv("LEADGEN_PIPELINE__ENRICHMENT_QUERIES_PER_DOMAIN", "3")
    get_settings.cache_clear()

    _assert_refused(
        fake_pipeline,
        capsys,
        "snapshot does not match settings: enrichment_queries, tavily_max_results",
    )


def test_replaying_an_incomplete_snapshot_lists_ten_gaps(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _recorded_file(capsys)
    data["searches"] = data["searches"][-48:]
    Path("snap.json").write_text(json.dumps(data), encoding="utf-8")

    _assert_refused(
        fake_pipeline,
        capsys,
        "does not cover the selected cases:",
        "search:site0.com company overview services operations",
        "... and 2 more",
    )


# --- LG-014-F1/S3: several snapshots and --domain -------------------------------


def _sites(start: int, stop: int) -> list[str]:
    return [f"site{n}.com" for n in range(start, stop)]


def _domain_args(domains: list[str]) -> list[str]:
    return [arg for domain in domains for arg in ("--domain", domain)]


def _record_part(
    name: str, domains: list[str], capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    assert _eval("--record", name, *_domain_args(domains)) == 1
    capsys.readouterr()
    data: dict[str, Any] = json.loads(Path(name).read_text(encoding="utf-8"))
    return data


def _sha(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _refused_with(
    capsys: pytest.CaptureFixture[str], fake: _CliPipeline, *argv: str
) -> str:
    builds = fake.builds
    assert _eval(*argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert fake.builds == builds
    return captured.err


def test_an_unknown_domain_exits_2(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    err = _refused_with(
        capsys, fake_pipeline, "--domain", "site0.com", "--domain", "nope.com"
    )

    assert "--domain is not in the labels file: nope.com" in err


def test_a_domain_that_does_not_normalize_exits_2(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    err = _refused_with(capsys, fake_pipeline, "--domain", "not a domain")

    assert "--domain value 1 is not a valid domain" in err
    assert "not a domain" not in err.replace(
        "--domain value 1 is not a valid domain", ""
    )


@pytest.mark.parametrize(
    "other", [("--category", "parked"), ("--limit", "2")], ids=["category", "limit"]
)
def test_domain_cannot_be_combined_with_category_or_limit(
    fake_pipeline: _CliPipeline,
    capsys: pytest.CaptureFixture[str],
    other: tuple[str, str],
) -> None:
    err = _refused_with(capsys, fake_pipeline, "--domain", "site0.com", *other)

    assert "--domain cannot be combined with --category or --limit" in err


def test_domain_still_needs_a_valid_full_labels_file(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    labels = Path("labels.toml")
    first = labels.read_text(encoding="utf-8").split("[[case]]")
    labels.write_text("[[case]]".join(first[:3]), encoding="utf-8")  # two cases only

    err = _refused_with(capsys, fake_pipeline, "--domain", "site0.com")

    assert "labels file labels.toml is invalid:" in err


def test_domain_matches_after_normalization(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _eval("--domain", "SITE0.COM.", "--domain", "https://site1.com/x") == 1

    document = json.loads(capsys.readouterr().out)
    assert document["report"]["selected_domains"] == ["site0.com", "site1.com"]
    assert [o["domain"] for o in document["report"]["outcomes"]] == [
        "site0.com",
        "site1.com",
    ]
    assert fake_pipeline.search.calls == 4


def test_a_filtered_record_writes_only_the_selected_cases(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        _eval("--record", "part.json", *_domain_args(["site3.com", "site1.com"])) == 1
    )

    captured = capsys.readouterr()
    assert "wrote snapshot part.json probes=2 searches=4 sha256=" in captured.err
    data = json.loads(Path("part.json").read_text(encoding="utf-8"))
    assert [p["domain"] for p in data["probes"]] == ["site1.com", "site3.com"]
    assert data["selection"] == ["site1.com", "site3.com"]
    assert json.loads(captured.out)["report"]["filtered"] is True


def test_a_full_record_stores_every_domain_as_its_selection(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _recorded_file(capsys)

    assert data["selection"] == _sites(0, 30)


def test_a_filtered_replay_is_not_scored(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _recorded_file(capsys)
    paid = fake_pipeline.search.calls

    assert _eval("--replay", "snap.json", "--domain", "site0.com") == 1

    document = json.loads(capsys.readouterr().out)
    assert document["verdict"] == {
        "verdict": "INCOMPLETE",
        "criteria": [],
        "reasons": ["filtered selection: not scored"],
        "notes": [],
    }
    assert document["report"]["filtered"] is True
    assert document["report"]["selected_domains"] == ["site0.com"]
    assert fake_pipeline.search.calls == paid


def test_naming_every_domain_is_still_a_filtered_run(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _recorded_file(capsys)

    assert _eval("--replay", "snap.json", *_domain_args(_sites(0, 30))) == 1

    document = json.loads(capsys.readouterr().out)
    assert document["verdict"]["verdict"] == "INCOMPLETE"
    assert document["report"]["filtered"] is True


def test_replay_scores_normally_across_several_snapshots(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _recorded_file(capsys)
    assert _eval("--replay", "snap.json") == 1
    single = json.loads(capsys.readouterr().out)
    _record_part("a.json", _sites(0, 15), capsys)
    _record_part("b.json", _sites(15, 30), capsys)
    paid = fake_pipeline.search.calls

    assert _eval("--replay", "a.json", "--replay", "b.json") == 1

    both = json.loads(capsys.readouterr().out)
    assert both["verdict"]["verdict"] == "FAIL"  # scored, not INCOMPLETE
    assert both["verdict"]["criteria"] == single["verdict"]["criteria"]
    assert both["report"]["filtered"] is False
    assert both["report"]["selected_domains"] is None
    assert both["report"]["outcomes"] == single["report"]["outcomes"]
    assert both["report"]["snapshot_sha256"] is None
    assert both["report"]["snapshots"] == [
        {"path": "a.json", "sha256": _sha("a.json")},
        {"path": "b.json", "sha256": _sha("b.json")},
    ]
    assert fake_pipeline.search.calls == paid


def test_a_single_snapshot_replay_reports_its_digest_both_ways(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _recorded_file(capsys)

    assert _eval("--replay", "snap.json") == 1

    report = json.loads(capsys.readouterr().out)["report"]
    assert report["snapshot_sha256"] == _sha("snap.json")
    assert report["snapshots"] == [{"path": "snap.json", "sha256": _sha("snap.json")}]


def test_combined_snapshots_must_cover_every_selected_case(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _record_part("a.json", _sites(0, 15), capsys)
    _record_part("b.json", _sites(15, 29), capsys)  # site29.com is missing

    err = _refused_with(
        capsys, fake_pipeline, "--replay", "a.json", "--replay", "b.json"
    )

    assert "the snapshots do not cover the selected cases:" in err
    assert "search:site29.com" in err


def test_a_filtered_replay_needs_only_the_selected_cases_covered(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _record_part("a.json", _sites(0, 15), capsys)

    assert _eval("--replay", "a.json", "--domain", "site2.com") == 1

    assert json.loads(capsys.readouterr().out)["report"]["filtered"] is True


def test_a_case_in_two_snapshots_is_rejected(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _record_part("a.json", _sites(0, 16), capsys)
    _record_part("b.json", _sites(15, 30), capsys)  # site15.com is in both

    err = _refused_with(
        capsys, fake_pipeline, "--replay", "a.json", "--replay", "b.json"
    )

    assert (
        "snapshots cannot be combined: the probe for site15.com is in more than "
        "one snapshot (again in snapshot 2)" in err
    )
    assert _SENTINEL not in err


def test_snapshots_recorded_with_other_settings_are_rejected(
    fake_pipeline: _CliPipeline,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _record_part("a.json", _sites(0, 15), capsys)
    monkeypatch.setenv("LEADGEN_PIPELINE__ENRICHMENT_QUERIES_PER_DOMAIN", "3")
    get_settings.cache_clear()
    _record_part("b.json", _sites(15, 30), capsys)

    err = _refused_with(
        capsys, fake_pipeline, "--replay", "a.json", "--replay", "b.json"
    )

    assert (
        "snapshots cannot be combined: snapshot 2 was recorded with other "
        "settings: enrichment_queries" in err
    )


def test_a_pinned_digest_is_checked_for_each_snapshot(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _recorded_file(capsys)
    pinned = _sha("snap.json")

    assert _eval("--replay", f"snap.json@{pinned}") == 1
    report = json.loads(capsys.readouterr().out)["report"]
    assert report["snapshots"] == [{"path": "snap.json", "sha256": pinned}]

    Path("snap.json").write_text(
        Path("snap.json").read_text(encoding="utf-8") + "\n", encoding="utf-8"
    )
    err = _refused_with(capsys, fake_pipeline, "--replay", f"snap.json@{pinned}")

    assert f"snapshot snap.json has changed: sha256 is {_sha('snap.json')}, " in err
    assert f"expected {pinned}" in err


def test_a_second_pinned_snapshot_is_checked_too(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    _record_part("a.json", _sites(0, 15), capsys)
    _record_part("b.json", _sites(15, 30), capsys)

    err = _refused_with(
        capsys,
        fake_pipeline,
        "--replay",
        f"a.json@{_sha('a.json')}",
        "--replay",
        f"b.json@{'0' * 64}",
    )

    assert "snapshot b.json has changed" in err


def test_an_at_sign_that_is_not_a_digest_stays_part_of_the_path(
    fake_pipeline: _CliPipeline, capsys: pytest.CaptureFixture[str]
) -> None:
    err = _refused_with(capsys, fake_pipeline, "--replay", "snap@old.json")

    assert "cannot read snapshot snap@old.json" in err


def test_replay_and_record_still_exclude_each_other_when_repeated(
    fake_pipeline: _CliPipeline,
) -> None:
    assert _eval("--record", "a.json", "--replay", "b.json", "--replay", "c.json") == 2


def test_the_run_help_lists_the_domain_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eval", "run", "--help"]) == 0
    output = capsys.readouterr().out
    assert "--domain" in output
    assert "PATH[@SHA256]" in output


def test_run_help_lists_the_new_flags(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["eval", "run", "--help"]) == 0
    output = capsys.readouterr().out
    for flag in ("--record", "--replay", "--force"):
        assert flag in output


# --- U14-30: hygiene ------------------------------------------------------------------


def test_the_snapshot_module_is_pure() -> None:
    assert snapshot_module.__file__ is not None
    tree = ast.parse(Path(snapshot_module.__file__).read_text(encoding="utf-8"))
    forbidden = ("leadgen.db", "leadgen.clients.qdrant", "sqlalchemy", "qdrant_client")
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported += [module, *(f"{module}.{a.name}" for a in node.names)]
    for name in imported:
        for prefix in forbidden:
            assert name != prefix, name
            assert not name.startswith(f"{prefix}."), name

    file_io = {"write_text", "write_bytes", "read_text", "read_bytes"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in file_io, node.attr
            is_os_replace = (
                node.attr == "replace"
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            )
            assert not is_os_replace
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "open"


@pytest.mark.parametrize("name", [".gitignore", ".dockerignore"])
def test_snapshots_are_ignored(name: str) -> None:
    lines = (_REPO / name).read_text(encoding="utf-8").splitlines()
    assert "eval/snapshots/" in lines
    assert not (_REPO / "eval" / "snapshots" / ".gitkeep").exists()
