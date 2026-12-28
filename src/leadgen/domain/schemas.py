import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    field_validator,
    model_validator,
)

from leadgen.domain import site_contacts as site_limits
from leadgen.domain.company_size import SizeLabel
from leadgen.domain.contacts import (
    ContactProvider,
    ContactSearchStatus,
    ContactSeniority,
    ContactVerificationStatus,
)
from leadgen.domain.enums import LeadStatus, ResearchStatus, RunStatus
from leadgen.domain.quotes import select_display_quotes
from leadgen.domain.research import (
    PieceState,
    ResearchMode,
    ResearchPiece,
    ResearchTrigger,
)

MAX_DISCOVERY_QUERIES: Final[int] = 5
# One drop per candidate at most: a round has 5 queries of 5 results (LG-017-F1).
MAX_DISCOVERY_DROPS: Final[int] = 25
MAX_DROP_EVIDENCE_CHARS: Final[int] = 300
# Only a lead that passed shows its pitch (LG-015 B2); the stored pitch is kept.
PITCH_STATUSES: Final[frozenset[LeadStatus]] = frozenset(
    {LeadStatus.QUALIFIED, LeadStatus.INDEXED}
)
# Raw seed inputs one request may carry; stored runs from before LG-015 hold up to
# this many seeds, so the stored form keeps the same bound.
MAX_SEED_DOMAINS: Final[int] = 500
# Domains one run processes: seed domains after normalization and de-duplication,
# or new companies a sector run looks for (LG-015). 20 until LG-020: a stored run
# may hold more.
RUN_DOMAIN_LIMIT: Final[int] = 10
MAX_QUOTES: Final[int] = 10
MAX_PAIN_POINTS: Final[int] = 10

MAX_QUOTE_CHARS: Final[int] = 500
MAX_ERROR_MESSAGE_CHARS: Final[int] = 2000
MAX_PAGE_SIZE: Final[int] = 100
MAX_SEARCH_LIMIT: Final[int] = 50

MIN_NON_EMPTY_CHARS: Final[int] = 1
MIN_LIST_ITEMS: Final[int] = 1

SHORT_TEXT_MAX: Final[int] = 200
MEDIUM_TEXT_MAX: Final[int] = 1000
LONG_TEXT_MAX: Final[int] = 2000

DOMAIN_MIN_CHARS: Final[int] = 4
DOMAIN_MAX_CHARS: Final[int] = 253
QUERY_MIN_CHARS: Final[int] = 8
QUERY_MAX_CHARS: Final[int] = 400
MAX_EXCLUDE_DOMAINS: Final[int] = 20
MAX_RAW_DOMAIN_CHARS: Final[int] = 2048

PARAM_MIN_CHARS: Final[int] = 2
PARAM_MAX_CHARS: Final[int] = 100
MAX_KEYWORDS: Final[int] = 10
KEYWORD_MIN_CHARS: Final[int] = 2
KEYWORD_MAX_CHARS: Final[int] = 50
SEARCH_Q_MIN: Final[int] = 3
SEARCH_Q_MAX: Final[int] = 500
MAX_CURSOR_CHARS: Final[int] = 200

MAX_ERROR_TYPE_CHARS: Final[int] = 200
MAX_ATTEMPT: Final[int] = 1000
MAX_DETAIL_ERRORS: Final[int] = 100

SCORE_MIN: Final[int] = 1
SCORE_MAX: Final[int] = 10
PROMPT_VERSION_MIN: Final[int] = 2
PROMPT_VERSION_MAX: Final[int] = 32
MODEL_NAME_MIN: Final[int] = 3
MODEL_NAME_MAX: Final[int] = 100
SHA256_HEX_CHARS: Final[int] = 64
MAX_CONTACTS_PER_LEAD: Final[int] = 5
EMAIL_MAX_CHARS: Final[int] = 254
PERSONA_TIERS: Final[int] = 3
CONFIDENCE_MAX: Final[int] = 100

DEFAULT_PAGE_SIZE: Final[int] = 25
DEFAULT_SEARCH_LIMIT: Final[int] = 10
MIN_SEARCH_LIMIT: Final[int] = 1
MIN_PAGE_SIZE: Final[int] = 1

DOMAIN_PATTERN: Final[str] = (
    r"^([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$"
)
SHA256_PATTERN: Final[str] = r"^[0-9a-f]{64}$"
# Prompt versions whose output cites document_index and is stored as
# CompanyQualificationV2 (URL and first-party flag resolved by Python). v5 adds
# fields to that form: see CompanyQualificationV5.
CITED_PROMPT_VERSIONS: Final[frozenset[str]] = frozenset({"v2", "v3", "v4", "v5"})
PROMPT_VERSION_PATTERN: Final[str] = r"^v\d+(\.\d+){0,2}$"
# One optional vendor segment, for gateway ids such as "openai:openai/gpt-6-luna".
MODEL_NAME_PATTERN: Final[str] = r"^[a-z0-9-]+:(?:[a-z0-9-]+/)?[A-Za-z0-9._-]+$"
EMAIL_PATTERN: Final[str] = (
    r"^[a-z0-9._%+-]{1,64}@"
    r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$"
)
E164_PATTERN: Final[str] = r"^\+[1-9][0-9]{6,14}$"
LINKEDIN_PATTERN: Final[str] = (
    r"^https://([a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_%-]{3,100}/?$"
)

NormalizedDomain = Annotated[
    str,
    StringConstraints(
        min_length=DOMAIN_MIN_CHARS,
        max_length=DOMAIN_MAX_CHARS,
        pattern=DOMAIN_PATTERN,
    ),
]

ShortText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=MIN_NON_EMPTY_CHARS,
        max_length=SHORT_TEXT_MAX,
    ),
]

QuoteText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=MIN_NON_EMPTY_CHARS,
        max_length=MAX_QUOTE_CHARS,
    ),
]

MediumText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=MIN_NON_EMPTY_CHARS,
        max_length=MEDIUM_TEXT_MAX,
    ),
]

LongText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=MIN_NON_EMPTY_CHARS,
        max_length=LONG_TEXT_MAX,
    ),
]

Sha256Hex = Annotated[
    str,
    StringConstraints(
        min_length=SHA256_HEX_CHARS,
        max_length=SHA256_HEX_CHARS,
        pattern=SHA256_PATTERN,
    ),
]

PromptVersion = Annotated[
    str,
    StringConstraints(
        min_length=PROMPT_VERSION_MIN,
        max_length=PROMPT_VERSION_MAX,
        pattern=PROMPT_VERSION_PATTERN,
    ),
]

ModelName = Annotated[
    str,
    StringConstraints(
        min_length=MODEL_NAME_MIN,
        max_length=MODEL_NAME_MAX,
        pattern=MODEL_NAME_PATTERN,
    ),
]

WorkEmail = Annotated[
    str,
    StringConstraints(
        max_length=EMAIL_MAX_CHARS,
        pattern=EMAIL_PATTERN,
    ),
]

E164Phone = Annotated[
    str,
    StringConstraints(pattern=E164_PATTERN),
]

LinkedInUrl = Annotated[
    str,
    StringConstraints(pattern=LINKEDIN_PATTERN),
]


class LLMContract(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )


class InternalContract(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )


class ApiRequest(BaseModel):
    model_config = ConfigDict(
        strict=False,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
    )


class ApiResponse(BaseModel):
    model_config = ConfigDict(
        strict=False,
        extra="forbid",
        frozen=True,
        from_attributes=True,
        hide_input_in_errors=True,
    )


class CompanyQualification(LLMContract):
    """
    Evaluates a company's suitability for AI automation services.
    """

    company_name: Annotated[
        ShortText,
        Field(
            description=(
                "The clean, official name of the company without legal "
                "suffixes like LLC or Inc."
            ),
        ),
    ]

    estimated_tech_maturity: Annotated[
        Literal["Legacy", "Modern", "AI-Native"],
        Field(
            description=(
                "Categorize the company's tech stack. 'Legacy' means outdated "
                "web presence, 'Modern' means standard cloud/SaaS usage, and "
                "'AI-Native' means they actively build or use AI."
            ),
        ),
    ]

    ai_readiness_score: Annotated[
        int,
        Field(
            ge=SCORE_MIN,
            le=SCORE_MAX,
            description=(
                "A score from 1 (completely manual/analog operations) to 10 "
                "(highly optimized, data-ready architecture) indicating how "
                "easily AI can be integrated."
            ),
        ),
    ]

    needs_automation: Annotated[
        bool,
        Field(
            description=(
                "Set to true if the company exhibits repetitive, manual processes "
                "or pain points that AI automation can solve. Otherwise, false."
            ),
        ),
    ]

    pain_points_detected: Annotated[
        list[QuoteText],
        Field(
            max_length=MAX_PAIN_POINTS,
            description=(
                "A list of specific operational struggles or inefficiencies "
                "discovered during the evaluation."
            ),
        ),
    ]

    source_quotes: Annotated[
        list[QuoteText],
        Field(
            min_length=MIN_LIST_ITEMS,
            max_length=MAX_QUOTES,
            description=(
                "Direct quotes from the company's website or materials that "
                "justify the evaluation. At least one quote is required."
            ),
        ),
    ]

    personalized_pitch_angle: Annotated[
        MediumText,
        Field(
            description=(
                "A customized, persuasive angle on how to pitch our AI services "
                "to this specific company based on their profile."
            ),
        ),
    ]

    reasoning: Annotated[
        LongText,
        Field(
            description=(
                "A detailed explanation of why this company received its "
                "scores and classifications, outlining the logic used."
            ),
        ),
    ]

    @field_validator("pain_points_detected")
    @classmethod
    def reject_duplicate_pain_points(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        for point in v:
            key = point.casefold()
            if key in seen:
                raise ValueError(
                    "pain_points_detected must not contain duplicates. "
                    "Items must be unique, ignoring case."
                )
            seen.add(key)
        return v

    @field_validator("source_quotes")
    @classmethod
    def reject_duplicate_quotes(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        for quote in v:
            key = " ".join(quote.split())
            if key in seen:
                raise ValueError(
                    "Validation failed for 'source_quotes': Duplicate item found. "
                    "Quotes must be unique, ignoring spacing and line breaks."
                )
            seen.add(key)
        return v

    @model_validator(mode="after")
    def require_pain_points_if_automation_needed(self) -> Self:
        if self.needs_automation and not self.pain_points_detected:
            raise ValueError(
                "Validation failed: 'pain_points_detected' must contain at least "
                "one item when 'needs_automation' is True."
            )
        return self


# --- Prompt v2: quotes carry the document they came from (LG-013, R17) ---

MAX_EVIDENCE_DOCUMENTS: Final[int] = 15  # PipelineConfig.enrichment_max_documents max
MAX_SOURCE_URL_CHARS: Final[int] = 2048

SourceUrl = Annotated[
    str,
    StringConstraints(max_length=MAX_SOURCE_URL_CHARS, pattern=r"^https?://"),
]


def _description(model: type[BaseModel], name: str) -> str:
    """A field's description, so a later version cannot drift from it."""
    description = model.model_fields[name].description
    if description is None:
        raise RuntimeError(f"{model.__name__}.{name} has no description")
    return description


def _v1_description(name: str) -> str:
    return _description(CompanyQualification, name)


class QuoteCitation(LLMContract):
    """One verbatim quote and the document it was copied from."""

    document_index: Annotated[
        int,
        Field(
            ge=0,
            le=MAX_EVIDENCE_DOCUMENTS - 1,
            description=(
                "The index attribute of the <document> the quote is copied from."
            ),
        ),
    ]
    text: Annotated[
        QuoteText,
        Field(description="Exact characters copied from that document's text."),
    ]


def _reject_duplicate_citations(v: list[QuoteCitation]) -> list[QuoteCitation]:
    seen: set[tuple[int, str]] = set()
    for citation in v:
        key = (citation.document_index, citation.text.casefold())
        if key in seen:
            raise ValueError(
                "Validation failed for 'source_quotes': Duplicate item found. "
                "Each (document_index, text) pair must be unique."
            )
        seen.add(key)
    return v


def _reject_duplicate_pain_points(v: list[str]) -> list[str]:
    seen: set[str] = set()
    for point in v:
        key = point.casefold()
        if key in seen:
            raise ValueError(
                "pain_points_detected must not contain duplicates. "
                "Items must be unique, ignoring case."
            )
        seen.add(key)
    return v


class CompanyQualificationV2Output(LLMContract):
    """The tool argument schema for prompt v2. Field order is part of the contract."""

    company_name: Annotated[
        ShortText, Field(description=_v1_description("company_name"))
    ]

    estimated_tech_maturity: Annotated[
        Literal["Legacy", "Modern", "AI-Native"],
        Field(description=_v1_description("estimated_tech_maturity")),
    ]

    source_quotes: Annotated[
        list[QuoteCitation],
        Field(
            min_length=MIN_LIST_ITEMS,
            max_length=MAX_QUOTES,
            description=(
                "Verbatim quotes that justify the evaluation, each with the "
                "document_index of the document it was copied from. At least "
                "one quote is required."
            ),
        ),
    ]

    pain_points_detected: Annotated[
        list[QuoteText],
        Field(
            max_length=MAX_PAIN_POINTS,
            description=_v1_description("pain_points_detected"),
        ),
    ]

    needs_automation: Annotated[
        bool, Field(description=_v1_description("needs_automation"))
    ]

    ai_readiness_score: Annotated[
        int,
        Field(
            ge=SCORE_MIN,
            le=SCORE_MAX,
            description=_v1_description("ai_readiness_score"),
        ),
    ]

    personalized_pitch_angle: Annotated[
        MediumText, Field(description=_v1_description("personalized_pitch_angle"))
    ]

    reasoning: Annotated[LongText, Field(description=_v1_description("reasoning"))]

    @field_validator("pain_points_detected")
    @classmethod
    def reject_duplicate_pain_points(cls, v: list[str]) -> list[str]:
        return _reject_duplicate_pain_points(v)

    @field_validator("source_quotes")
    @classmethod
    def reject_duplicate_citations(cls, v: list[QuoteCitation]) -> list[QuoteCitation]:
        return _reject_duplicate_citations(v)

    @model_validator(mode="after")
    def require_pain_points_if_automation_needed(self) -> Self:
        if self.needs_automation and not self.pain_points_detected:
            raise ValueError(
                "Validation failed: 'pain_points_detected' must contain at least "
                "one item when 'needs_automation' is True."
            )
        return self


# Identical to v2 except that the score is described as buyer fit: the inherited
# v1 description scores technical sophistication and contradicts the v3 rubric.
# That rationale stays out of the docstring, which is sent to the model as the
# tool description.
class CompanyQualificationV3Output(CompanyQualificationV2Output):
    """The tool argument schema for prompt v3. Field order is part of the contract."""

    ai_readiness_score: Annotated[
        int,
        Field(
            ge=SCORE_MIN,
            le=SCORE_MAX,
            description=(
                "Buyer fit for AI-automation services, 1 to 10, scored with the "
                "caps and bands in the instructions. 7 or more means a real B2B "
                "company with quoted manual-workflow friction. It does not "
                "measure technical sophistication."
            ),
        ),
    ]


# --- Prompt v5: what the company is and the size it states (LG-017) ---

type BusinessType = Literal[
    "distributor", "manufacturer", "automation_vendor", "other", "unclear"
]
# Why a lead was not qualified, in the order policies.rejection_reasons gives them.
type RejectionReason = Literal[
    "manufacturer",
    "automation_vendor",
    "too_big",
    "no_manual_work",
    "low_score",
    "few_own_quotes",
]

WRITTEN_COUNT_PATTERN: Final[str] = r"(\d{1,3}(?:,\d{3})+|\d+)\s*\+?"


def _written_count(value: object) -> object:
    """Read "1,200" or "1,200+" as 1200; anything else is left to pydantic."""
    if isinstance(value, bool):
        raise ValueError("count must be a number")
    if isinstance(value, str) and (
        match := re.fullmatch(WRITTEN_COUNT_PATTERN, value.strip())
    ):
        return int(match[1].replace(",", ""))
    return value


# Without limits on purpose: utils.size_check judges the values after the agent has
# finished, so an odd one means "not stated" and never costs another request.
class StatedSizeCitation(BaseModel):
    """A number the company's own pages state, and the words that state it."""

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    count: Annotated[
        int,
        BeforeValidator(_written_count),
        Field(description="The number as written, for example 1200 for '1,200+'."),
    ]
    document_index: Annotated[
        int,
        Field(description="The index attribute of the <document> that states it."),
    ]
    text: Annotated[
        str,
        Field(
            description=(
                "The shortest exact span of that document with the number and what "
                "it counts."
            )
        ),
    ]


def _null_when_odd(
    value: object, handler: ValidatorFunctionWrapHandler
) -> StatedSizeCitation | None:
    try:
        parsed: StatedSizeCitation | None = handler(value)
    except ValidationError:
        return None
    return parsed


# Every field is written out, as in v2: the model answers in schema order, and a
# subclass would put the new fields last, after the score they should inform.
class CompanyQualificationV5Output(LLMContract):
    """The tool argument schema for prompt v5. Field order is part of the contract."""

    company_name: Annotated[
        ShortText, Field(description=_v1_description("company_name"))
    ]

    estimated_tech_maturity: Annotated[
        Literal["Legacy", "Modern", "AI-Native"],
        Field(description=_v1_description("estimated_tech_maturity")),
    ]

    source_quotes: Annotated[
        list[QuoteCitation],
        Field(
            min_length=MIN_LIST_ITEMS,
            max_length=MAX_QUOTES,
            description=_description(CompanyQualificationV2Output, "source_quotes"),
        ),
    ]

    business_type: Annotated[
        Literal["distributor", "manufacturer", "automation_vendor", "other", "unclear"],
        Field(description="How the company mainly earns its money."),
    ]

    stated_employees: Annotated[
        StatedSizeCitation | None,
        WrapValidator(_null_when_odd),
        Field(
            description=(
                "The number of employees of the whole company that a first-party "
                "document states in digits, or null."
            )
        ),
    ]

    stated_locations: Annotated[
        StatedSizeCitation | None,
        WrapValidator(_null_when_odd),
        Field(
            description=(
                "The number of the company's own locations that a first-party "
                "document states in digits, or null."
            )
        ),
    ]

    pain_points_detected: Annotated[
        list[QuoteText],
        Field(
            max_length=MAX_PAIN_POINTS,
            description=_v1_description("pain_points_detected"),
        ),
    ]

    needs_automation: Annotated[
        bool, Field(description=_v1_description("needs_automation"))
    ]

    ai_readiness_score: Annotated[
        int,
        Field(
            ge=SCORE_MIN,
            le=SCORE_MAX,
            description=_description(
                CompanyQualificationV3Output, "ai_readiness_score"
            ),
        ),
    ]

    personalized_pitch_angle: Annotated[
        MediumText, Field(description=_v1_description("personalized_pitch_angle"))
    ]

    reasoning: Annotated[LongText, Field(description=_v1_description("reasoning"))]

    @model_validator(mode="before")
    @classmethod
    def missing_size_is_not_stated(cls, data: object) -> object:
        """A left out size reads as null; the schema still asks for both."""
        if isinstance(data, Mapping):
            return {"stated_employees": None, "stated_locations": None, **data}
        return data

    @field_validator("pain_points_detected")
    @classmethod
    def reject_duplicate_pain_points(cls, v: list[str]) -> list[str]:
        return _reject_duplicate_pain_points(v)

    @field_validator("source_quotes")
    @classmethod
    def reject_duplicate_citations(cls, v: list[QuoteCitation]) -> list[QuoteCitation]:
        return _reject_duplicate_citations(v)

    @model_validator(mode="after")
    def require_pain_points_if_automation_needed(self) -> Self:
        if self.needs_automation and not self.pain_points_detected:
            raise ValueError(
                "Validation failed: 'pain_points_detected' must contain at least "
                "one item when 'needs_automation' is True."
            )
        return self


class SourceQuote(InternalContract):
    """A quote with where it came from, resolved by Python and never by the model."""

    text: QuoteText
    url: SourceUrl
    is_first_party: bool


class CompanyQualificationV2(InternalContract):
    """The stored form of a prompt v2 qualification."""

    # The v1 field order, so a stored row of either version reads alike.
    company_name: ShortText
    estimated_tech_maturity: Literal["Legacy", "Modern", "AI-Native"]
    ai_readiness_score: Annotated[int, Field(ge=SCORE_MIN, le=SCORE_MAX)]
    needs_automation: bool
    pain_points_detected: Annotated[list[QuoteText], Field(max_length=MAX_PAIN_POINTS)]
    source_quotes: Annotated[
        list[SourceQuote],
        Field(min_length=MIN_LIST_ITEMS, max_length=MAX_QUOTES),
    ]
    personalized_pitch_angle: MediumText
    reasoning: LongText

    @field_validator("pain_points_detected")
    @classmethod
    def reject_duplicate_pain_points(cls, v: list[str]) -> list[str]:
        return _reject_duplicate_pain_points(v)

    @model_validator(mode="after")
    def require_pain_points_if_automation_needed(self) -> Self:
        if self.needs_automation and not self.pain_points_detected:
            raise ValueError(
                "Validation failed: 'pain_points_detected' must contain at least "
                "one item when 'needs_automation' is True."
            )
        return self


class CheckedSize(InternalContract):
    """A size Python found stated on one of the company's own pages (LG-017)."""

    count: Annotated[int, Field(ge=1)]
    text: QuoteText
    url: SourceUrl


class CompanyQualificationV5(CompanyQualificationV2):
    """The stored form of a prompt v5 qualification."""

    business_type: BusinessType
    # None when no first-party page states it, or when the check refused it.
    stated_employees: CheckedSize | None
    stated_locations: CheckedSize | None
    # Empty exactly when the lead was QUALIFIED.
    rejection_reasons: list[RejectionReason]


type StoredQualification = (
    CompanyQualification | CompanyQualificationV2 | CompanyQualificationV5
)


def parse_stored_qualification(
    raw: Mapping[str, object], prompt_version: str
) -> StoredQualification:
    """Read a stored qualification with the contract of the prompt that wrote it."""
    if prompt_version == "v1":
        return CompanyQualification.model_validate(raw)
    if prompt_version == "v5":
        return CompanyQualificationV5.model_validate(raw)
    if prompt_version in CITED_PROMPT_VERSIONS:
        return CompanyQualificationV2.model_validate(raw)
    raise ValueError(f"unknown prompt_version {prompt_version!r}")


class SourceQuoteView(ApiResponse):
    """A quote as the API shows it; ``url`` and ``is_first_party`` are null for v1."""

    text: str
    url: str | None
    is_first_party: bool | None


def _legacy_quotes(v: object) -> object:
    """Show v1 string quotes as objects with no known source."""
    if not isinstance(v, list):
        return v
    return [
        {"text": q, "url": None, "is_first_party": None} if isinstance(q, str) else q
        for q in v
    ]


def _display_quotes(quotes: list[SourceQuoteView]) -> list[SourceQuoteView]:
    """Clean quotes for display (LG-015 B3); each keeps its link and badge."""
    return [
        SourceQuoteView(
            text=text,
            url=quotes[index].url,
            is_first_party=quotes[index].is_first_party,
        )
        for index, text in select_display_quotes([quote.text for quote in quotes])
    ]


# The API shows these on the lead itself (LG-017), not inside the qualification.
V5_ONLY_KEYS: Final[frozenset[str]] = frozenset(
    CompanyQualificationV5.model_fields
) - frozenset(CompanyQualificationV2.model_fields)


class QualificationView(ApiResponse):
    """A stored qualification of any prompt version, as the API shows it."""

    company_name: str
    estimated_tech_maturity: Literal["Legacy", "Modern", "AI-Native"]
    ai_readiness_score: Annotated[int, Field(ge=SCORE_MIN, le=SCORE_MAX)]
    needs_automation: bool
    pain_points_detected: list[str]
    source_quotes: Annotated[
        list[SourceQuoteView],
        BeforeValidator(_legacy_quotes),
        AfterValidator(_display_quotes),
    ]
    # None unless the lead passed: see LeadRead and PITCH_STATUSES.
    personalized_pitch_angle: str | None
    reasoning: str

    @model_validator(mode="before")
    @classmethod
    def drop_v5_keys(cls, data: object) -> object:
        if isinstance(data, Mapping) and V5_ONLY_KEYS & data.keys():
            return {k: v for k, v in data.items() if k not in V5_ONLY_KEYS}
        return data


class DiscoveryQuery(LLMContract):
    """
    A single search query proposed by the AI to find potential company leads.
    """

    query: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=QUERY_MIN_CHARS,
            max_length=QUERY_MAX_CHARS,
        ),
        Field(
            description=(
                "The exact search string to run on a search engine to find "
                "relevant companies."
            ),
        ),
    ]

    topic: Annotated[
        Literal["general", "news"],
        Field(
            description=(
                "The category of the search. Use 'general' for standard web "
                "results and 'news' for recent press releases or articles."
            ),
        ),
    ]

    time_range: Annotated[
        Literal["day", "week", "month", "year"] | None,
        Field(
            description=(
                "The time restriction for the search results. Set to null if "
                "there should be no time limit on the results."
            ),
        ),
    ]

    exclude_domains: Annotated[
        list[NormalizedDomain],
        Field(
            max_length=MAX_EXCLUDE_DOMAINS,
            description=(
                "A list of specific website domains to ignore in the search "
                "results (e.g., competitors, aggregators). An empty list "
                "means exclude nothing."
            ),
        ),
    ]

    rationale: Annotated[
        ShortText,
        Field(
            description=(
                "A brief explanation of why this specific search query will "
                "help find high-quality leads."
            ),
        ),
    ]


class DiscoveryPlan(LLMContract):
    """
    A batch of search queries proposed by the AI to find new company leads.
    """

    queries: Annotated[
        list[DiscoveryQuery],
        Field(
            min_length=MIN_LIST_ITEMS,
            max_length=MAX_DISCOVERY_QUERIES,
            description=(
                "A list of unique search queries to execute. Must contain at "
                "least one query to form a valid plan."
            ),
        ),
    ]

    @field_validator("queries")
    @classmethod
    def reject_duplicate_queries(cls, v: list[DiscoveryQuery]) -> list[DiscoveryQuery]:
        seen: set[str] = set()
        for q in v:
            key = q.query.casefold()
            if key in seen:
                raise ValueError(
                    "Validation failed for 'queries': Duplicate search query found. "
                    "All queries in the plan must be entirely unique, ignoring case."
                )
            seen.add(key)
        return v


class DomainCandidate(InternalContract):
    """
    A discovered company domain and the origin of how it was found.
    """

    domain: NormalizedDomain
    origin: Literal["seed", "search"]
    source_url: HttpUrl | None = None
    source_query: (
        Annotated[
            str,
            StringConstraints(min_length=QUERY_MIN_CHARS, max_length=QUERY_MAX_CHARS),
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def check_origin_fields(self) -> Self:
        has_url = self.source_url is not None
        has_query = self.source_query is not None
        if self.origin == "search" and not (has_url and has_query):
            raise ValueError(
                "source_url and source_query are required when origin is 'search'"
            )
        if self.origin == "seed" and (has_url or has_query):
            raise ValueError(
                "source_url and source_query must be absent when origin is 'seed'"
            )
        return self

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DomainCandidate):
            return NotImplemented
        return self.domain == other.domain

    def __hash__(self) -> int:
        return hash(self.domain)


class QualificationResult(InternalContract):
    """
    The final output, decision, and audit metadata of an AI qualification run.
    """

    qualification: StoredQualification
    outcome: Literal[LeadStatus.QUALIFIED, LeadStatus.DISQUALIFIED]
    prompt_version: PromptVersion
    model_name: ModelName
    context_sha256: Sha256Hex


class ErrorLogEntry(InternalContract):
    """
    An incident report logging a failure during any stage of the pipeline.
    """

    at: Annotated[AwareDatetime, Field(strict=False)]

    stage: Literal["discovery", "enrichment", "qualification", "indexing", "contacts"]

    error_type: Annotated[
        str,
        StringConstraints(
            min_length=MIN_NON_EMPTY_CHARS,
            max_length=MAX_ERROR_TYPE_CHARS,
        ),
    ]

    message: Annotated[
        str,
        StringConstraints(max_length=MAX_ERROR_MESSAGE_CHARS),
    ]

    retryable: bool

    attempt: Annotated[
        int,
        Field(ge=0, le=MAX_ATTEMPT),
    ]

    @field_validator("at")
    @classmethod
    def require_utc(cls, v: datetime) -> datetime:
        if v.utcoffset() != timedelta(0):
            raise ValueError(
                "Validator failed for 'at': Timestamp must be in UTC timezone."
            )
        return v

    @classmethod
    def from_exception(
        cls,
        *,
        stage: Literal[
            "discovery", "enrichment", "qualification", "indexing", "contacts"
        ],
        exc: BaseException,
        retryable: bool,
        attempt: int,
    ) -> Self:
        at = datetime.now(UTC)

        error_type = type(exc).__qualname__[:MAX_ERROR_TYPE_CHARS]

        try:
            raw_msg = str(exc)
        except Exception:
            raw_msg = "<unrepresentable exception>"

        message = raw_msg[:MAX_ERROR_MESSAGE_CHARS]

        attempt = min(max(attempt, 0), MAX_ATTEMPT)

        return cls(
            at=at,
            stage=stage,
            error_type=error_type,
            message=message,
            retryable=retryable,
            attempt=attempt,
        )

    @classmethod
    def redacted(
        cls,
        *,
        stage: Literal[
            "discovery", "enrichment", "qualification", "indexing", "contacts"
        ],
        exc: BaseException,
        retryable: bool,
        attempt: int,
    ) -> Self:
        return cls(
            at=datetime.now(UTC),
            stage=stage,
            error_type=type(exc).__name__[:MAX_ERROR_TYPE_CHARS],
            message="redacted",
            retryable=retryable,
            attempt=min(max(attempt, 0), MAX_ATTEMPT),
        )


class SeedRunRequest(ApiRequest):
    """
    A user request to process a specific list of provided company domains.
    """

    mode: Literal["seed"]

    seed_domains: Annotated[
        list[
            Annotated[
                str,
                StringConstraints(
                    strip_whitespace=True,
                    min_length=MIN_NON_EMPTY_CHARS,
                    max_length=MAX_RAW_DOMAIN_CHARS,
                ),
            ]
        ],
        Field(
            min_length=MIN_LIST_ITEMS,
            max_length=MAX_SEED_DOMAINS,
            description=(
                f"Domains or URLs to process. At most {RUN_DOMAIN_LIMIT} remain "
                "after normalization and de-duplication; more is rejected."
            ),
        ),
    ]


class SectorRunRequest(ApiRequest):
    """
    A user request to discover companies based on sector, region, and keywords.
    """

    mode: Literal["sector"]

    sector: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=PARAM_MIN_CHARS,
            max_length=PARAM_MAX_CHARS,
        ),
    ]

    region: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=PARAM_MIN_CHARS,
            max_length=PARAM_MAX_CHARS,
        ),
    ]

    keywords: Annotated[
        list[
            Annotated[
                str,
                StringConstraints(
                    strip_whitespace=True,
                    min_length=KEYWORD_MIN_CHARS,
                    max_length=KEYWORD_MAX_CHARS,
                ),
            ]
        ],
        Field(
            max_length=MAX_KEYWORDS,
            default_factory=list,
        ),
    ]


RunCreateRequest = Annotated[
    SeedRunRequest | SectorRunRequest,
    Field(discriminator="mode"),
]

RUN_CREATE_ADAPTER: Final[TypeAdapter[SeedRunRequest | SectorRunRequest]] = TypeAdapter(
    RunCreateRequest
)

# Keys that older stored runs hold and that no longer mean anything:
# max_domains until LG-015, company_size until LG-017-F1.
LEGACY_RUN_KEYS: Final[frozenset[str]] = frozenset({"max_domains", "company_size"})


def _drop_legacy_run_keys(data: object) -> object:
    if isinstance(data, Mapping) and LEGACY_RUN_KEYS & data.keys():
        return {k: v for k, v in data.items() if k not in LEGACY_RUN_KEYS}
    return data


class SeedRunParams(SeedRunRequest):
    """
    A seed run as stored. Runs created before LG-015 also hold ``max_domains``,
    which is ignored, and may hold more than the run limit of seeds.
    """

    @model_validator(mode="before")
    @classmethod
    def drop_legacy_keys(cls, data: object) -> object:
        return _drop_legacy_run_keys(data)


class SectorRunParams(SectorRunRequest):
    """
    A sector run as stored. Older runs also hold ``max_domains`` or
    ``company_size``, which are ignored.
    """

    @model_validator(mode="before")
    @classmethod
    def drop_legacy_keys(cls, data: object) -> object:
        return _drop_legacy_run_keys(data)


StoredRunParams = Annotated[
    SeedRunParams | SectorRunParams,
    Field(discriminator="mode"),
]

# Reads runs.input_params. Never used for new requests: those go through
# RUN_CREATE_ADAPTER, which refuses the legacy keys.
STORED_RUN_ADAPTER: Final[TypeAdapter[SeedRunParams | SectorRunParams]] = TypeAdapter(
    StoredRunParams
)


class LeadSearchParams(ApiRequest):
    """
    Parameters for querying and filtering the discovered company leads.
    """

    q: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=SEARCH_Q_MIN,
            max_length=SEARCH_Q_MAX,
        ),
    ]

    limit: Annotated[
        int,
        Field(
            ge=MIN_SEARCH_LIMIT,
            le=MAX_SEARCH_LIMIT,
        ),
    ] = DEFAULT_SEARCH_LIMIT

    min_score: (
        Annotated[
            int,
            Field(
                ge=SCORE_MIN,
                le=SCORE_MAX,
            ),
        ]
        | None
    ) = None


class LeadListParams(ApiRequest):
    """
    Parameters for browsing through leads using cursor-based pagination.
    """

    status: LeadStatus | None = None

    min_score: (
        Annotated[
            int,
            Field(
                ge=SCORE_MIN,
                le=SCORE_MAX,
            ),
        ]
        | None
    ) = None

    limit: Annotated[
        int,
        Field(
            ge=MIN_PAGE_SIZE,
            le=MAX_PAGE_SIZE,
        ),
    ] = DEFAULT_PAGE_SIZE

    cursor: (
        Annotated[
            str,
            StringConstraints(
                max_length=MAX_CURSOR_CHARS,
            ),
        ]
        | None
    ) = None

    run_id: uuid.UUID | None = None

    contacts_status: ContactSearchStatus | None = None


class LeadExportParams(ApiRequest):
    """
    Filters for exporting leads to CSV.
    """

    status: LeadStatus | None = None

    min_score: (
        Annotated[
            int,
            Field(
                ge=SCORE_MIN,
                le=SCORE_MAX,
            ),
        ]
        | None
    ) = None

    run_id: uuid.UUID | None = None

    contacts_status: ContactSearchStatus | None = None


class RunListParams(ApiRequest):
    """
    Parameters for browsing through runs using cursor-based pagination.
    """

    status: RunStatus | None = None

    limit: Annotated[
        int,
        Field(
            ge=MIN_PAGE_SIZE,
            le=MAX_PAGE_SIZE,
        ),
    ] = DEFAULT_PAGE_SIZE

    cursor: (
        Annotated[
            str,
            StringConstraints(
                max_length=MAX_CURSOR_CHARS,
            ),
        ]
        | None
    ) = None


class RunSummary(ApiResponse):
    """
    A high-level receipt summarizing a single execution run of the engine.
    """

    id: uuid.UUID
    status: RunStatus
    input_params: StoredRunParams
    error: ErrorLogEntry | None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None


class LeadCounts(ApiResponse):
    """
    A tally board representing the current count of leads in each status stage.
    """

    discovered: Annotated[int, Field(ge=0)]
    enriching: Annotated[int, Field(ge=0)]
    qualified: Annotated[int, Field(ge=0)]
    disqualified: Annotated[int, Field(ge=0)]
    indexed: Annotated[int, Field(ge=0)]
    failed: Annotated[int, Field(ge=0)]

    @classmethod
    def from_mapping(cls, counts: Mapping[LeadStatus, int]) -> Self:
        return cls(**{s.value.lower(): counts.get(s, 0) for s in LeadStatus})


class RunRead(ApiResponse):
    """
    A bundled view of a run's summary and its current lead counts.
    """

    run: RunSummary
    lead_counts: LeadCounts


def _run_label(request: SeedRunRequest | SectorRunRequest) -> str:
    if isinstance(request, SeedRunRequest):
        return f"{len(request.seed_domains)} seed domains"
    # Sector and region may total more than SHORT_TEXT_MAX with the separator.
    return f"{request.sector} \u00b7 {request.region}"[:SHORT_TEXT_MAX]


class RunListItem(ApiResponse):
    """
    One row of the run list: a derived label, state, timing and lead counts.
    """

    id: uuid.UUID
    status: RunStatus
    mode: Literal["seed", "sector"]
    label: ShortText
    seed_count: Annotated[int, Field(ge=0, le=MAX_SEED_DOMAINS)] | None
    error_type: str | None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    lead_counts: LeadCounts

    @classmethod
    def from_summary(cls, run: RunSummary, lead_counts: LeadCounts) -> Self:
        request = run.input_params
        seed_count: int | None = None
        if isinstance(request, SeedRunRequest):
            seed_count = len(request.seed_domains)
        return cls(
            id=run.id,
            status=run.status,
            mode=request.mode,
            label=_run_label(request),
            seed_count=seed_count,
            error_type=None if run.error is None else run.error.error_type,
            created_at=run.created_at,
            updated_at=run.updated_at,
            started_at=run.started_at,
            finished_at=run.finished_at,
            lead_counts=lead_counts,
        )


class RunCreateResponse(ApiResponse):
    """
    The immediate receipt returned when a new run is successfully created.
    """

    run_id: uuid.UUID
    status: RunStatus
    accepted_count: Annotated[int, Field(ge=0, le=RUN_DOMAIN_LIMIT)]
    rejected_inputs: Annotated[list[str], Field(max_length=MAX_SEED_DOMAINS)]


class PossibleDuplicate(ApiResponse):
    """The older lead that looks like the same company."""

    id: uuid.UUID
    domain: NormalizedDomain


class StatedSizeQuote(ApiResponse):
    """The words on the company's own page behind a stated size."""

    text: QuoteText
    url: SourceUrl


# Why a lead FAILED, as far as the operator can act on it: a site that refuses us has
# to be looked at by hand (LG-020).
type FailureKind = Literal["site_refused", "other"]


class LeadRead(ApiResponse):
    """
    A standardized business card summarizing a single company lead.
    """

    id: uuid.UUID
    run_id: uuid.UUID | None
    domain: NormalizedDomain
    status: LeadStatus
    ai_readiness_score: Annotated[int, Field(ge=SCORE_MIN, le=SCORE_MAX)] | None
    qualification: QualificationView | None
    created_at: AwareDatetime
    updated_at: AwareDatetime
    indexed_at: AwareDatetime | None
    contacts_status: ContactSearchStatus
    # "Research again" (LG-020); the lead's own status stays while it runs.
    research_status: ResearchStatus

    # Worked out on read by services.leads (LG-017), so they are not columns. All
    # null for a lead judged by prompt v1 to v4, which is not the same as "unknown".
    business_type: BusinessType | None = None
    size_label: SizeLabel | None = None
    stated_employees: int | None = None
    stated_locations: int | None = None
    # Empty when the lead passed.
    rejection_reasons: list[RejectionReason] | None = None
    possible_duplicate_of: PossibleDuplicate | None = None
    # Null unless the lead is FAILED.
    failure_kind: FailureKind | None = None

    @field_validator("qualification")
    @classmethod
    def _pitch_only_when_passed(
        cls, value: QualificationView | None, info: ValidationInfo
    ) -> QualificationView | None:
        """Hide the pitch of a lead that did not pass; the stored row keeps it."""
        if value is None or value.personalized_pitch_angle is None:
            return value
        # A status that failed validation is missing here: hide to be safe.
        if info.data.get("status") in PITCH_STATUSES:
            return value
        return QualificationView.model_validate(
            value.model_dump() | {"personalized_pitch_angle": None}
        )


def _keep_last_errors(v: object) -> object:
    if isinstance(v, list):
        return v[-MAX_DETAIL_ERRORS:]
    return v


class ResearchFactRead(ApiResponse):
    """One checked fact with the words that prove it."""

    claim: str
    quote: str
    url: SourceUrl
    own_site: bool
    # As exact as the page is: 2024-03-05, 2024-03 or 2024.
    date: str | None
    estimate: bool
    old: bool


class ResearchPieceRead(ApiResponse):
    piece: ResearchPiece
    state: PieceState
    facts: list[ResearchFactRead]


class LeadResearchRead(ApiResponse):
    """The latest finished research of a lead."""

    created_at: AwareDatetime
    trigger: ResearchTrigger
    mode: ResearchMode
    # In the order of the checklist; empty for a research without the agent.
    pieces: list[ResearchPieceRead]
    credits_used: int | None
    # It did not end by itself, so doing it again may find more.
    cut_short: bool
    status_before: LeadStatus
    score_before: int | None
    status_after: LeadStatus
    score_after: int | None


class LeadDetail(LeadRead):
    """
    A full dossier for a single lead, including attempt history and recent errors.
    """

    attempt_count: Annotated[int, Field(ge=0)]
    prompt_version: PromptVersion | None
    model_name: ModelName | None
    error_logs: Annotated[
        list[ErrorLogEntry],
        BeforeValidator(_keep_last_errors),
    ]

    stated_employees_quote: StatedSizeQuote | None = None
    stated_locations_quote: StatedSizeQuote | None = None

    # Null for a lead that was never researched by the agent or again.
    research: LeadResearchRead | None = None
    # Why the last "Research again" gave no result.
    research_error_type: str | None = None


class ContactCandidate(InternalContract):
    """
    A possible decision-maker returned by the contact provider, before filtering.
    """

    full_name: Annotated[ShortText, Field(repr=False)]
    title: Annotated[ShortText, Field(repr=False)]
    email: Annotated[WorkEmail, Field(repr=False)]
    phone: Annotated[E164Phone | None, Field(repr=False)] = None
    linkedin_url: Annotated[LinkedInUrl | None, Field(repr=False)] = None
    provider_confidence: Annotated[int, Field(ge=0, le=CONFIDENCE_MAX)] | None = None


class VerifiedContact(InternalContract):
    """
    A chosen decision-maker with persona tier and verification result, ready to save.
    """

    full_name: Annotated[ShortText, Field(repr=False)]
    title: Annotated[ShortText, Field(repr=False)]
    seniority: ContactSeniority
    persona_tier: Annotated[int, Field(ge=1, le=PERSONA_TIERS)]
    email: Annotated[WorkEmail, Field(repr=False)]
    phone: Annotated[E164Phone | None, Field(repr=False)] = None
    linkedin_url: Annotated[LinkedInUrl | None, Field(repr=False)] = None
    verification_status: ContactVerificationStatus
    source_provider: ContactProvider
    provider_confidence: Annotated[int, Field(ge=0, le=CONFIDENCE_MAX)] | None = None
    verified_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_persistable_verification(self) -> Self:
        if self.verification_status == ContactVerificationStatus.INVALID:
            raise ValueError("an invalid contact cannot be persisted")
        if (self.verification_status == ContactVerificationStatus.UNVERIFIED) != (
            self.verified_at is None
        ):
            raise ValueError("verified_at must be null exactly when unverified")
        return self


class ContactRead(ApiResponse):
    """
    One saved decision-maker contact for a lead, as returned by the API.
    """

    id: uuid.UUID
    full_name: Annotated[ShortText, Field(repr=False)]
    title: Annotated[ShortText, Field(repr=False)]
    seniority: ContactSeniority
    persona_tier: Annotated[int, Field(ge=1, le=PERSONA_TIERS)]
    email: Annotated[WorkEmail, Field(repr=False)]
    phone: Annotated[E164Phone | None, Field(repr=False)]
    linkedin_url: Annotated[LinkedInUrl | None, Field(repr=False)]
    verification_status: ContactVerificationStatus
    source_provider: ContactProvider
    provider_confidence: Annotated[int, Field(ge=0, le=CONFIDENCE_MAX)] | None
    rank: Annotated[int, Field(ge=1, le=MAX_CONTACTS_PER_LEAD)]
    verified_at: AwareDatetime | None
    created_at: AwareDatetime
    updated_at: AwareDatetime


class SitePersonCitation(LLMContract):
    """One person a company's own page names, with the words that name them."""

    full_name: Annotated[
        ShortText,
        Field(description="The person's name exactly as the page writes it."),
    ]
    role: Annotated[
        ShortText,
        Field(description="Their job title or role exactly as the page writes it."),
    ]
    document_index: Annotated[
        int,
        Field(
            ge=0,
            le=MAX_EVIDENCE_DOCUMENTS - 1,
            description="The index attribute of the <document> the quote is from.",
        ),
    ]
    quote: Annotated[
        QuoteText,
        Field(
            description=(
                "Exact characters copied from that document that contain both "
                "the name and the role."
            )
        ),
    ]


class SitePeopleOutput(LLMContract):
    """The tool argument schema of the site people agent (LG-015 B4)."""

    people: Annotated[
        list[SitePersonCitation],
        Field(
            max_length=site_limits.MAX_SITE_PEOPLE,
            description=(
                f"At most {site_limits.MAX_SITE_PEOPLE} people. An empty list when the "
                "pages name nobody with a role."
            ),
        ),
    ]


type DropReason = Literal["not_a_distributor", "outside_region"]


class DiscoveryDrop(LLMContract):
    """
    One candidate the discovery filter wants to drop (LG-017-F1).

    The index range and a minimum evidence length are checked in Python, so one
    bad drop is ignored instead of failing the whole answer.
    """

    candidate_index: Annotated[
        int,
        Field(description="The index attribute of the <candidate> to drop."),
    ]
    reason: DropReason
    evidence: Annotated[
        str,
        Field(
            max_length=MAX_DROP_EVIDENCE_CHARS,
            description=(
                "A few words copied exactly from that candidate's own domain, "
                "URL, title or snippet that show the reason."
            ),
        ),
    ]


class DiscoveryFilterOutput(LLMContract):
    """The tool argument schema of the discovery filter agent (LG-017-F1)."""

    drops: Annotated[
        list[DiscoveryDrop],
        Field(
            max_length=MAX_DISCOVERY_DROPS,
            description=(
                "The candidates to drop. An empty list when every candidate "
                "should be kept."
            ),
        ),
    ]


class SiteChannelRead(ApiResponse):
    """
    A company channel published on the lead's own website: a general email,
    a phone number or the contact page. Not a decision-maker.
    """

    id: uuid.UUID
    kind: Literal["email", "phone", "contact_page"]
    value: Annotated[str, Field(repr=False)]
    is_role_inbox: bool
    source_url: str
    created_at: AwareDatetime


class SitePersonRead(ApiResponse):
    """A person the lead's own website names, with their role and the source."""

    id: uuid.UUID
    full_name: Annotated[str, Field(repr=False)]
    role: Annotated[str, Field(repr=False)]
    quote: Annotated[str, Field(repr=False)]
    email: Annotated[str | None, Field(repr=False)]
    source_url: str
    created_at: AwareDatetime


class WebsiteContacts(ApiResponse):
    """What the lead's own website publishes, kept apart from decision-makers."""

    channels: Annotated[
        list[SiteChannelRead],
        Field(max_length=site_limits.MAX_SITE_CHANNELS, repr=False),
    ]
    people: Annotated[
        list[SitePersonRead],
        Field(max_length=site_limits.MAX_SITE_PEOPLE, repr=False),
    ]


class ContactList(ApiResponse):
    """
    The saved contacts of one lead: decision-makers in rank order, then what
    the company's own website publishes.
    """

    lead_id: uuid.UUID
    contacts_status: ContactSearchStatus
    items: Annotated[
        list[ContactRead],
        Field(max_length=MAX_CONTACTS_PER_LEAD, repr=False),
    ]
    website: WebsiteContacts


class ContactRequestResponse(ApiResponse):
    """
    The receipt for an operator's request to search a lead's contacts.
    """

    lead_id: uuid.UUID
    contacts_status: ContactSearchStatus


class ResearchAgainResponse(ApiResponse):
    """
    The receipt for an operator's request to research a lead again.
    """

    lead_id: uuid.UUID
    research_status: ResearchStatus


class ResearchAgainItem(ApiResponse):
    id: uuid.UUID
    domain: NormalizedDomain
    research_status: ResearchStatus


class ResearchAgainQueue(ApiResponse):
    """
    Every lead that is being researched again, and what one more may cost.
    """

    limit: int
    # The most Tavily credits one lead can use.
    max_credits: int
    # Too few are left today, so waiting leads start after the reset.
    credits_short: bool
    items: list[ResearchAgainItem]


class BudgetUsage(ApiResponse):
    """
    Today's usage of one daily budget meter.
    """

    meter: Literal["hunter_search", "hunter_verify", "tavily", "llm"]
    used: Annotated[int, Field(ge=0)]
    cap: Annotated[int, Field(ge=0)] | None
    halted: bool
    resets_at: AwareDatetime


class ModelSpend(ApiResponse):
    """
    What one chat model did today. Thinking is part of the output, as it is billed.
    """

    model: ShortText
    input_tokens: int
    output_tokens: int
    # An estimate; null for a model whose price we do not know.
    dollars: float | None


class MonthlyBalance(ApiResponse):
    """
    What is left this month at one provider.
    """

    service: Literal["tavily", "hunter"]
    # False when the provider did not say.
    known: bool
    # Null with ``known`` means that the plan has no limit.
    credits_left: float | None


class SystemMeta(ApiResponse):
    """
    Non-secret facts about the running system, for the UI.
    """

    environment: Literal["local", "staging", "production"]
    version: ShortText
    llm_model: ModelName
    embedding_model: ShortText
    collection_name: ShortText
    contacts_enabled: bool
    contacts_verifier: Literal["hunter", "none"]
    contacts_retention_days: Annotated[int, Field(ge=0)] | None
    budgets: list[BudgetUsage] | None
    # Today, one entry per model; null when Redis does not answer.
    llm_spend: list[ModelSpend] | None
    balances: list[MonthlyBalance]


class Page[T](ApiResponse):
    """
    A paginated envelope wrapping a list of results and a cursor bookmark.
    """

    items: Annotated[list[T], Field(max_length=MAX_PAGE_SIZE)]
    next_cursor: (
        Annotated[
            str,
            StringConstraints(max_length=MAX_CURSOR_CHARS),
        ]
        | None
    )


__all__ = [
    "CITED_PROMPT_VERSIONS",
    "CONFIDENCE_MAX",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_SEARCH_LIMIT",
    "DOMAIN_MAX_CHARS",
    "DOMAIN_MIN_CHARS",
    "DOMAIN_PATTERN",
    "E164_PATTERN",
    "EMAIL_MAX_CHARS",
    "EMAIL_PATTERN",
    "KEYWORD_MAX_CHARS",
    "KEYWORD_MIN_CHARS",
    "LEGACY_RUN_KEYS",
    "LINKEDIN_PATTERN",
    "LONG_TEXT_MAX",
    "MAX_ATTEMPT",
    "MAX_CONTACTS_PER_LEAD",
    "MAX_CURSOR_CHARS",
    "MAX_DETAIL_ERRORS",
    "MAX_DISCOVERY_DROPS",
    "MAX_DISCOVERY_QUERIES",
    "MAX_DROP_EVIDENCE_CHARS",
    "MAX_ERROR_MESSAGE_CHARS",
    "MAX_ERROR_TYPE_CHARS",
    "MAX_EVIDENCE_DOCUMENTS",
    "MAX_EXCLUDE_DOMAINS",
    "MAX_KEYWORDS",
    "MAX_PAGE_SIZE",
    "MAX_PAIN_POINTS",
    "MAX_QUOTES",
    "MAX_QUOTE_CHARS",
    "MAX_RAW_DOMAIN_CHARS",
    "MAX_SEARCH_LIMIT",
    "MAX_SEED_DOMAINS",
    "MAX_SOURCE_URL_CHARS",
    "MEDIUM_TEXT_MAX",
    "MIN_LIST_ITEMS",
    "MIN_NON_EMPTY_CHARS",
    "MIN_PAGE_SIZE",
    "MIN_SEARCH_LIMIT",
    "MODEL_NAME_MAX",
    "MODEL_NAME_MIN",
    "MODEL_NAME_PATTERN",
    "PARAM_MAX_CHARS",
    "PARAM_MIN_CHARS",
    "PERSONA_TIERS",
    "PITCH_STATUSES",
    "PROMPT_VERSION_MAX",
    "PROMPT_VERSION_MIN",
    "PROMPT_VERSION_PATTERN",
    "QUERY_MAX_CHARS",
    "QUERY_MIN_CHARS",
    "RUN_CREATE_ADAPTER",
    "RUN_DOMAIN_LIMIT",
    "SCORE_MAX",
    "SCORE_MIN",
    "SEARCH_Q_MAX",
    "SEARCH_Q_MIN",
    "SHA256_HEX_CHARS",
    "SHA256_PATTERN",
    "SHORT_TEXT_MAX",
    "STORED_RUN_ADAPTER",
    "V5_ONLY_KEYS",
    "WRITTEN_COUNT_PATTERN",
    "ApiRequest",
    "ApiResponse",
    "BudgetUsage",
    "BusinessType",
    "CheckedSize",
    "CompanyQualification",
    "CompanyQualificationV2",
    "CompanyQualificationV2Output",
    "CompanyQualificationV3Output",
    "CompanyQualificationV5",
    "CompanyQualificationV5Output",
    "ContactCandidate",
    "ContactList",
    "ContactRead",
    "ContactRequestResponse",
    "DiscoveryDrop",
    "DiscoveryFilterOutput",
    "DiscoveryPlan",
    "DiscoveryQuery",
    "DomainCandidate",
    "DropReason",
    "E164Phone",
    "ErrorLogEntry",
    "FailureKind",
    "InternalContract",
    "LLMContract",
    "LeadCounts",
    "LeadDetail",
    "LeadExportParams",
    "LeadListParams",
    "LeadRead",
    "LeadResearchRead",
    "LeadSearchParams",
    "LinkedInUrl",
    "LongText",
    "MediumText",
    "ModelName",
    "ModelSpend",
    "MonthlyBalance",
    "NormalizedDomain",
    "Page",
    "PossibleDuplicate",
    "PromptVersion",
    "QualificationResult",
    "QualificationView",
    "QuoteCitation",
    "QuoteText",
    "RejectionReason",
    "ResearchAgainItem",
    "ResearchAgainQueue",
    "ResearchAgainResponse",
    "ResearchFactRead",
    "ResearchPieceRead",
    "RunCreateRequest",
    "RunCreateResponse",
    "RunListItem",
    "RunListParams",
    "RunRead",
    "RunSummary",
    "SectorRunParams",
    "SectorRunRequest",
    "SeedRunParams",
    "SeedRunRequest",
    "Sha256Hex",
    "ShortText",
    "SiteChannelRead",
    "SitePeopleOutput",
    "SitePersonCitation",
    "SitePersonRead",
    "SourceQuote",
    "SourceQuoteView",
    "SourceUrl",
    "StatedSizeCitation",
    "StatedSizeQuote",
    "StoredQualification",
    "StoredRunParams",
    "SystemMeta",
    "VerifiedContact",
    "WebsiteContacts",
    "WorkEmail",
    "parse_stored_qualification",
]
