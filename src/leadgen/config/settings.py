import re
from functools import lru_cache
from typing import Annotated, Final, Literal, Self
from urllib.parse import parse_qsl, urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from leadgen.domain.company_research import ResearchMode
from leadgen.domain.contacts import hunter_search_credits
from leadgen.domain.schemas import (
    DOMAIN_PATTERN,
    MODEL_NAME_MAX,
    MODEL_NAME_PATTERN,
)
from leadgen.utils.text import normalize_for_compliance

_QUALIFY_TIMEOUT_S: Final[int] = 1500
_CONTACTS_TIMEOUT_S: Final[int] = 180
# Also bounds the page bodies an evaluation snapshot may hold.
RESEARCH_MAX_PROBE_BODY_BYTES: Final[int] = 4_194_304
# Passed explicitly so an OPENAI_BASE_URL in the process env can never redirect
# traffic: the OpenAI SDK reads that variable whenever base_url is None.
OPENAI_DEFAULT_BASE_URL: Final = "https://api.openai.com/v1"
OPENAI_DEFAULT_HOST: Final = "api.openai.com"

_REASONING_MODEL_RE: Final[re.Pattern[str]] = re.compile(
    r"openai:(?:[a-z0-9-]+/)?(?:o\d|gpt-[5-9])[a-z0-9.\-]*"
)
# Gemini through an OpenAI-compatible address (LG-018), bare or with one vendor.
_GEMINI_MODEL_RE: Final[re.Pattern[str]] = re.compile(
    r"openai:(?:[a-z0-9-]+/)?gemini-[a-z0-9.\-]+"
)
# Deep thinking can take over 200 s before the first byte of an answer.
GEMINI_MIN_REQUEST_TIMEOUT_S: Final[int] = 240

# Same shape as the CHECK constraint on vector_collections.embedding_host
# (migration 0005): a lowercase DNS name or IPv4 literal, at most 253 characters.
_EMBEDDING_HOST_RE: Final[re.Pattern[str]] = re.compile(
    r"[a-z0-9]([a-z0-9.\-]{0,251}[a-z0-9])?"
)

_DSN_SHAPE_MESSAGE: Final = "dsn must be a postgresql+asyncpg:// URL with a host"
_DSN_LIBPQ_KEYS_MESSAGE: Final = (
    "dsn must not contain sslmode or channel_binding; asyncpg takes ?ssl=require"
)
_DSN_LIBPQ_ONLY_KEYS: Final[frozenset[str]] = frozenset({"sslmode", "channel_binding"})

ExcludedDomain = Annotated[str, StringConstraints(pattern=DOMAIN_PATTERN)]
DisqualifierToken = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=40)
]


def is_gemini_model(model: str) -> bool:
    """True for a Gemini chat model behind an OpenAI-compatible address."""
    return bool(_GEMINI_MODEL_RE.fullmatch(model))


def is_reasoning_model(model: str) -> bool:
    """True for models that think first and take no sampling parameters."""
    if is_gemini_model(model):
        return True
    return bool(_REASONING_MODEL_RE.fullmatch(model)) and "-chat" not in model


def check_asyncpg_dsn(url: str) -> None:
    """Reject the libpq-only query keys that asyncpg cannot take (R14).

    Pure and secret-safe: the URL is never echoed. ``urlsplit`` can put the whole
    netloc, credentials included, into its own error text, so that failure is
    replaced by a fixed message.
    """
    try:
        query = urlsplit(url).query
    except ValueError:
        raise ValueError("dsn is not a valid URL") from None
    keys = {key.lower() for key, _ in parse_qsl(query, keep_blank_values=True)}
    if keys & _DSN_LIBPQ_ONLY_KEYS:
        raise ValueError(_DSN_LIBPQ_KEYS_MESSAGE)


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    environment: Literal["local", "staging", "production"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    service_name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{2,62}$")] = "leadgen"


class PostgresConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    dsn: Annotated[SecretStr, Field(min_length=1)]
    pool_size: Annotated[int, Field(ge=1, le=50)] = 10
    max_overflow: Annotated[int, Field(ge=0, le=50)] = 10
    pool_timeout_s: Annotated[float, Field(ge=1.0, le=60.0)] = 30.0
    pool_recycle_s: Annotated[int, Field(ge=0, le=3600)] = 1800
    echo: bool = False

    @field_validator("dsn")
    @classmethod
    def require_async_driver(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        try:
            parts = urlsplit(raw)
        except ValueError:
            # urlsplit's own message can contain the netloc, credentials included.
            raise ValueError(_DSN_SHAPE_MESSAGE) from None
        if parts.scheme != "postgresql+asyncpg" or not parts.hostname:
            raise ValueError(_DSN_SHAPE_MESSAGE)
        check_asyncpg_dsn(raw)
        return value


class RedisConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    url: Annotated[SecretStr, Field(min_length=1)]
    result_ttl_s: Annotated[
        int,
        Field(
            ge=60,
            le=604800,
            description="deprecated since LG-013; ignored (no result backend)",
        ),
    ] = 86400

    @field_validator("url")
    @classmethod
    def require_redis_scheme(cls, value: SecretStr) -> SecretStr:
        parts = urlsplit(value.get_secret_value())
        if parts.scheme not in ("redis", "rediss") or not parts.hostname:
            raise ValueError("url must be a redis:// or rediss:// URL with a host")
        return value


class TavilyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    api_key: Annotated[SecretStr, Field(min_length=1)]
    # Accepted so an existing .env still loads (LG-016).
    search_depth: Annotated[
        Literal["advanced"],
        Field(
            description="deprecated since LG-016; ignored (each call sets its depth)"
        ),
    ] = "advanced"
    include_raw_content: Literal["markdown"] = "markdown"
    max_results: Annotated[int, Field(ge=1, le=5)] = 5
    chunks_per_source: Annotated[
        int, Field(ge=1, le=3, description="sent with advanced searches only")
    ] = 3
    max_concurrency: Annotated[int, Field(ge=1, le=20)] = 5
    timeout_s: Annotated[float, Field(ge=5.0, le=120.0)] = 60.0
    max_chars_per_source: Annotated[
        int,
        Field(
            ge=1000,
            le=20000,
            description="page text the website contacts read; since LG-016 the "
            "scoring evidence is cut by research.trim_* instead",
        ),
    ] = 8000


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # Bounded like leads.model_name, which stores it after the paid LLM call.
    model: Annotated[
        str, Field(max_length=MODEL_NAME_MAX, pattern=MODEL_NAME_PATTERN)
    ] = "openai:gpt-4o-mini"
    api_key: Annotated[SecretStr, Field(min_length=1)]
    base_url: HttpUrl | None = None
    temperature: Annotated[float, Field(ge=0.0, le=1.0)] | None = 0.0
    # Which values a model takes is checked below.
    reasoning_effort: (
        Literal["none", "minimal", "low", "medium", "high", "xhigh"] | None
    ) = None
    agent_retries: Annotated[int, Field(ge=0, le=5)] = 2
    # Ten leads run at once, and a research agent asks about 20 times (LG-020).
    max_concurrency: Annotated[int, Field(ge=1, le=50)] = 10
    request_timeout_s: Annotated[float, Field(ge=5.0, le=300.0)] = 120.0

    @model_validator(mode="after")
    def check_sampling_compat(self) -> Self:
        if is_reasoning_model(self.model):
            if self.temperature is not None:
                raise ValueError("llm.temperature must be null for reasoning models")
        elif self.reasoning_effort is not None:
            raise ValueError("llm.reasoning_effort requires a reasoning model")
        return self

    @model_validator(mode="after")
    def check_effort_for_model(self) -> Self:
        if is_gemini_model(self.model):
            if self.reasoning_effort == "none":
                raise ValueError(
                    "llm.reasoning_effort must not be none for a Gemini model, which "
                    "always thinks; use minimal, low, medium, high or xhigh"
                )
        elif self.reasoning_effort in ("minimal", "xhigh"):
            raise ValueError(
                "llm.reasoning_effort minimal and xhigh are for Gemini models only; "
                "use none, low, medium or high"
            )
        return self

    @model_validator(mode="after")
    def check_gemini_connection(self) -> Self:
        if not is_gemini_model(self.model):
            return self
        if self.base_url is None:
            raise ValueError(
                "llm.base_url is required for a Gemini model; without it the key "
                "would be sent to OpenAI"
            )
        if self.request_timeout_s < GEMINI_MIN_REQUEST_TIMEOUT_S:
            raise ValueError(
                "llm.request_timeout_s must be at least "
                f"{GEMINI_MIN_REQUEST_TIMEOUT_S} for a Gemini model"
            )
        return self

    @model_validator(mode="after")
    def check_gateway_model_id(self) -> Self:
        if "/" in self.model and self.base_url is None:
            raise ValueError(
                "llm.model with a vendor/ prefix needs llm.base_url (a gateway); "
                "official OpenAI uses bare ids such as openai:gpt-5.4-mini"
            )
        return self


class EmbeddingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    api_key: Annotated[SecretStr, Field(min_length=1)]
    base_url: HttpUrl | None = None
    model: Annotated[str, Field(min_length=1, max_length=100)] = (
        "text-embedding-3-small"
    )
    dimension: Annotated[int, Field(ge=64, le=4096)] = 1536
    batch_size: Annotated[int, Field(ge=1, le=256)] = 32

    @field_validator("base_url")
    @classmethod
    def require_recordable_host(cls, value: HttpUrl | None) -> HttpUrl | None:
        if value is not None and not _EMBEDDING_HOST_RE.fullmatch(
            (value.host or "").lower()
        ):
            raise ValueError(
                "embedding.base_url host must be a DNS name or IPv4 address"
            )
        return value


def embedding_host(cfg: EmbeddingConfig) -> str:
    """Hostname that serves embeddings: lowercase, no scheme, port or credentials."""
    if cfg.base_url is None:
        return OPENAI_DEFAULT_HOST
    host = cfg.base_url.host
    if host is None:  # unreachable: require_recordable_host rejects it
        raise ValueError("embedding.base_url has no host")
    return host.lower()


class QdrantConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    url: HttpUrl
    api_key: Annotated[SecretStr, Field(min_length=1)]
    collection_name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{2,62}$")] = (
        "qualified_leads"
    )
    distance: Literal["Cosine", "Euclid", "Dot"] = "Cosine"
    timeout_s: Annotated[float, Field(ge=1.0, le=60.0)] = 10.0


class QualificationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    min_ai_readiness_score: Annotated[int, Field(ge=1, le=10)] = 7
    require_needs_automation: bool = True
    min_source_quotes: Annotated[
        int,
        Field(
            ge=1,
            le=10,
            description="v1: minimum verbatim quotes; "
            "v2 and later: minimum first-party quotes for QUALIFIED",
        ),
    ] = 1
    prompt_version: Literal["v1", "v2", "v3", "v4", "v5"] = "v3"


class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_retries: Annotated[
        int,
        Field(
            ge=0,
            le=10,
            description="total attempts including the first (Taskiq semantics)",
        ),
    ] = 5
    retry_base_delay_s: Annotated[float, Field(ge=0.5, le=60.0)] = 2.0
    retry_max_delay_s: Annotated[float, Field(ge=1.0, le=900.0)] = 120.0
    retry_jitter: bool = True
    max_async_tasks: Annotated[int, Field(ge=1, le=200)] = 20
    queue_name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{2,62}$")] = "leadgen"
    consumer_group: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{2,62}$")] = (
        "leadgen-workers"
    )
    stream_idle_timeout_s: Annotated[int, Field(ge=60, le=7200)] = 1800
    xread_block_ms: Annotated[int, Field(ge=1000, le=30000)] = 10000
    stream_maxlen: Annotated[int, Field(ge=1000, le=1_000_000)] = 10000
    heartbeat_interval_s: Annotated[int, Field(ge=10, le=60)] = 60
    heartbeat_max_failures: Annotated[int, Field(ge=1, le=20)] = 5

    @model_validator(mode="after")
    def check_delay_order(self) -> Self:
        if self.retry_max_delay_s < self.retry_base_delay_s:
            raise ValueError("retry_max_delay_s must be >= retry_base_delay_s")
        return self


class TelemetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    logfire_token: SecretStr | None = None
    send_to_logfire: Literal["if-token-present"] | bool = "if-token-present"
    capture_llm_content: bool = False


class PipelineConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # Queries per planning call; a sector run makes up to 4 calls (LG-015).
    discovery_max_queries: Annotated[int, Field(ge=1, le=5)] = 5
    # Accepted so an existing .env still loads.
    enrichment_queries_per_domain: Annotated[
        int,
        Field(
            ge=1,
            le=3,
            description="deprecated since LG-016; ignored (see research.*)",
        ),
    ] = 2
    enrichment_max_documents: Annotated[int, Field(ge=1, le=15)] = 8
    exclude_domains: Annotated[tuple[ExcludedDomain, ...], Field(max_length=1000)] = ()
    disqualifier_tokens: Annotated[
        tuple[DisqualifierToken, ...], Field(max_length=50)
    ] = ()
    disqualifier_min_matches: Annotated[int, Field(ge=1, le=10)] = 1
    host_probe: bool = True
    host_probe_timeout_s: Annotated[float, Field(ge=5.0, le=60.0)] = 20.0

    @field_validator("disqualifier_tokens")
    @classmethod
    def require_distinct_tokens(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        normalized = [normalize_for_compliance(token) for token in value]
        if not all(normalized):
            raise ValueError("disqualifier_tokens must contain letters or numbers")
        if len(set(normalized)) != len(normalized):
            raise ValueError("disqualifier_tokens must be unique after normalization")
        return value


class ResearchConfig(BaseModel):
    """How a company's pages are found and cut (LG-016). The defaults are live."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # "pages": the same fixed pages for every company (LG-016). "agent": a research
    # agent that also searches outside, with every fact checked by code (LG-020).
    mode: ResearchMode = "pages"
    max_credits: Annotated[
        int,
        Field(
            ge=5,
            le=20,
            description="agent mode: Tavily credits for one research of a company, "
            "all attempts together",
        ),
    ] = 12
    model: Annotated[
        str | None,
        Field(
            max_length=MODEL_NAME_MAX,
            pattern=MODEL_NAME_PATTERN,
            description="agent mode: model of the research agent, called with the key "
            "and address of llm.*; null means llm.model",
        ),
    ] = None
    # At least what the parked check reads (utils.parking.PARKING_CHECK_BYTES).
    probe_body_max_bytes: Annotated[
        int, Field(ge=65_536, le=RESEARCH_MAX_PROBE_BODY_BYTES)
    ] = 1_048_576
    max_pages: Annotated[
        int, Field(ge=1, le=7, description="pages picked per company, one per type")
    ] = 5
    map_threshold: Annotated[
        int,
        Field(
            ge=0,
            le=7,
            description="run Tavily Map when the homepage gives fewer pages",
        ),
    ] = 3
    map_limit: Annotated[int, Field(ge=1, le=100)] = 30
    map_depth: Annotated[int, Field(ge=1, le=3)] = 2
    map_timeout_s: Annotated[float, Field(ge=10.0, le=150.0)] = 30.0
    extract_timeout_s: Annotated[float, Field(ge=5.0, le=60.0)] = 30.0
    fallback_min_documents: Annotated[
        int,
        Field(
            ge=0,
            le=5,
            description="run one basic search when there are fewer documents",
        ),
    ] = 2
    trim_head_chars: Annotated[int, Field(ge=200, le=10_000)] = 1500
    trim_window_chars: Annotated[
        int, Field(ge=100, le=5000, description="text kept around a keyword")
    ] = 600
    trim_max_chars_per_page: Annotated[int, Field(ge=1000, le=20_000)] = 8000

    @model_validator(mode="after")
    def head_and_a_window_fit(self) -> Self:
        if self.trim_head_chars + self.trim_window_chars > self.trim_max_chars_per_page:
            raise ValueError(
                "trim_head_chars + trim_window_chars must not exceed "
                "trim_max_chars_per_page"
            )
        return self


class SweeperConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    interval_minutes: Literal[1, 2, 5, 10, 15, 30, 60] = 5
    batch_size: Annotated[int, Field(ge=1, le=1000)] = 200
    run_stale_s: Annotated[int, Field(ge=300, le=86400)] = 1800
    discovered_stale_s: Annotated[int, Field(ge=300, le=86400)] = 1800
    enriching_stale_s: Annotated[int, Field(ge=600, le=86400)] = 3600
    qualified_stale_s: Annotated[int, Field(ge=300, le=86400)] = 1800
    max_enrich_attempts: Annotated[int, Field(ge=1, le=20)] = 5
    max_index_errors: Annotated[int, Field(ge=1, le=50)] = 5


class ContactsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    provider: Literal["hunter"] = "hunter"
    verifier: Literal["hunter", "none"] = "hunter"
    hunter_api_key: SecretStr | None = None
    base_url: HttpUrl = HttpUrl("https://api.hunter.io/v2")
    timeout_s: Annotated[float, Field(ge=1.0, le=60.0)] = 20.0
    max_concurrency: Annotated[int, Field(ge=1, le=10)] = 2
    candidate_limit: Annotated[int, Field(ge=1, le=25)] = 10
    max_contacts_per_lead: Annotated[int, Field(ge=1, le=5)] = 3
    verify_top_n: Annotated[int, Field(ge=0, le=5)] = 3
    min_provider_confidence: Annotated[int, Field(ge=0, le=100)] = 70
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 5
    pending_stale_s: Annotated[int, Field(ge=300)] = 1800
    searching_stale_s: Annotated[int, Field(ge=600)] = 1800
    retention_days: Annotated[int, Field(ge=7, le=3650)] | None = 365
    max_pending_kicks: Annotated[int, Field(ge=1, le=20)] = 5

    @model_validator(mode="after")
    def check_key_when_enabled(self) -> Self:
        if self.enabled and (
            self.hunter_api_key is None or not self.hunter_api_key.get_secret_value()
        ):
            raise ValueError("hunter_api_key is required when enabled is True")
        return self

    @model_validator(mode="after")
    def check_verify_top_n(self) -> Self:
        if self.verify_top_n > self.max_contacts_per_lead:
            raise ValueError("verify_top_n must be <= max_contacts_per_lead")
        return self

    @model_validator(mode="after")
    def check_searching_lease(self) -> Self:
        if self.searching_stale_s < 2 * _CONTACTS_TIMEOUT_S:
            raise ValueError(f"searching_stale_s must be >= {2 * _CONTACTS_TIMEOUT_S}")
        return self


class ApiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    api_key: Annotated[SecretStr, Field(min_length=32)] | None = None
    max_body_bytes: Annotated[int, Field(ge=1024, le=10_485_760)] = 1_048_576
    ready_timeout_s: Annotated[float, Field(ge=0.5, le=10.0)] = 2.0
    export_max_rows: Annotated[int, Field(ge=100, le=20000)] = 5000


class BudgetConfig(BaseModel):
    """Daily upstream budgets (UTC day). None means the meter has no cap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    hunter_search_daily: Annotated[
        int,
        Field(
            ge=0,
            le=100_000,
            description=(
                "Hunter credits per UTC day "
                "(1 credit per 1-10 emails returned by a domain search)"
            ),
        ),
    ] = 100
    hunter_verify_daily: Annotated[
        int,
        Field(
            ge=0,
            le=100_000,
            description="Hunter verifications per UTC day (0.5 credit each)",
        ),
    ] = 300
    tavily_daily: (
        Annotated[
            int,
            Field(
                ge=0,
                le=1_000_000,
                description=(
                    "Tavily credits per UTC day (searches before LG-016): basic "
                    "search 1, advanced 2, map 1 per 10 URLs, extract 1 per 5 pages"
                ),
            ),
        ]
        | None
    ) = None
    llm_requests_daily: Annotated[int, Field(ge=0, le=1_000_000)] | None = None


def _research_llm(llm: LLMConfig, model: str | None) -> LLMConfig:
    if model is None or model == llm.model:
        return llm
    # Built anew, not copied, so that every check of LLMConfig runs again.
    values = {name: getattr(llm, name) for name in LLMConfig.model_fields}
    try:
        return LLMConfig.model_validate(values | {"model": model})
    except ValidationError as exc:
        reasons = "; ".join(str(e["msg"]) for e in exc.errors(include_input=False))
        raise ValueError(f"research.model does not fit llm.*: {reasons}") from None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LEADGEN_",
        env_nested_delimiter="__",
        env_file=(".env", ".env.local"),
        env_file_encoding="utf-8",
        env_parse_none_str="null",
        extra="forbid",
        frozen=True,
        case_sensitive=False,
        validate_default=True,
        hide_input_in_errors=True,
    )

    app: AppConfig = Field(default_factory=AppConfig)
    postgres: PostgresConfig
    redis: RedisConfig
    tavily: TavilyConfig
    llm: LLMConfig
    embedding: EmbeddingConfig
    qdrant: QdrantConfig
    qualification: QualificationConfig = Field(default_factory=QualificationConfig)
    worker: WorkerConfig = Field(default_factory=WorkerConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    research: ResearchConfig = Field(default_factory=ResearchConfig)
    sweeper: SweeperConfig = Field(default_factory=SweeperConfig)
    contacts: ContactsConfig = Field(default_factory=ContactsConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)

    @model_validator(mode="after")
    def check_production_telemetry(self) -> Self:
        if self.app.environment == "production":
            if self.telemetry.logfire_token is None:
                raise ValueError("telemetry.logfire_token is required in production")
            if self.telemetry.send_to_logfire is False:
                raise ValueError(
                    "telemetry.send_to_logfire must not be False in production"
                )
        return self

    @model_validator(mode="after")
    def check_production_api(self) -> Self:
        if self.app.environment == "production":
            if self.api.api_key is None:
                raise ValueError("api.api_key is required in production")
            if self.telemetry.capture_llm_content:
                raise ValueError(
                    "telemetry.capture_llm_content must be False in production"
                )
        return self

    @model_validator(mode="after")
    def check_production_database(self) -> Self:
        if self.app.environment == "production" and self.postgres.echo:
            raise ValueError("postgres.echo must be False in production")
        return self

    @model_validator(mode="after")
    def check_worker_pool_fit(self) -> Self:
        if (
            self.worker.max_async_tasks
            > self.postgres.pool_size + self.postgres.max_overflow
        ):
            raise ValueError(
                "worker.max_async_tasks must be <= "
                "postgres.pool_size + postgres.max_overflow"
            )
        return self

    @model_validator(mode="after")
    def check_stream_idle_timeout(self) -> Self:
        if self.worker.stream_idle_timeout_s <= _QUALIFY_TIMEOUT_S:
            raise ValueError(
                f"worker.stream_idle_timeout_s must be > {_QUALIFY_TIMEOUT_S}"
            )
        return self

    @model_validator(mode="after")
    def check_sweeper_lease(self) -> Self:
        if self.sweeper.enriching_stale_s < 2 * _QUALIFY_TIMEOUT_S:
            raise ValueError(
                f"sweeper.enriching_stale_s must be >= {2 * _QUALIFY_TIMEOUT_S}"
            )
        return self

    @model_validator(mode="after")
    def check_research_model(self) -> Self:
        # Raises when the model does not go with llm.base_url, effort or timeout.
        research_llm(self)
        return self

    @model_validator(mode="after")
    def check_agent_mode(self) -> Self:
        if self.research.mode != "agent":
            return self
        if not self.pipeline.host_probe:
            raise ValueError(
                "research.mode agent needs pipeline.host_probe: robots.txt and a "
                "site's refusal are read by the probe"
            )
        if self.qualification.prompt_version == "v1":
            raise ValueError(
                "research.mode agent needs qualification.prompt_version v2 or later: "
                "v1 cannot tell the company's own pages from outside ones"
            )
        daily = self.budget.tavily_daily
        if daily is not None and daily < self.research.max_credits:
            raise ValueError(
                "budget.tavily_daily must be at least research.max_credits in "
                "research.mode agent, or no company could ever be researched"
            )
        return self

    @model_validator(mode="after")
    def check_hunter_credit_cap(self) -> Self:
        need = hunter_search_credits(self.contacts.candidate_limit)
        if self.contacts.enabled and 0 < self.budget.hunter_search_daily < need:
            raise ValueError(
                "budget.hunter_search_daily must be 0 or "
                ">= ceil(contacts.candidate_limit / 10)"
            )
        return self


def research_llm(settings: Settings) -> LLMConfig:
    """The model settings of the research agent: llm.* with research.model."""
    return _research_llm(settings.llm, settings.research.model)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


__all__ = [
    "GEMINI_MIN_REQUEST_TIMEOUT_S",
    "OPENAI_DEFAULT_HOST",
    "RESEARCH_MAX_PROBE_BODY_BYTES",
    "ApiConfig",
    "AppConfig",
    "BudgetConfig",
    "ContactsConfig",
    "EmbeddingConfig",
    "LLMConfig",
    "PipelineConfig",
    "PostgresConfig",
    "QdrantConfig",
    "QualificationConfig",
    "RedisConfig",
    "ResearchConfig",
    "Settings",
    "SweeperConfig",
    "TavilyConfig",
    "TelemetryConfig",
    "WorkerConfig",
    "check_asyncpg_dsn",
    "embedding_host",
    "get_settings",
    "is_gemini_model",
    "is_reasoning_model",
    "research_llm",
]
