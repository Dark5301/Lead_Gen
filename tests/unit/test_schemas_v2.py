"""LG-013 U23: prompt v2 contracts, the API qualification view and version dispatch."""

from typing import Any

import pytest
from pydantic import ValidationError

from leadgen.domain.schemas import (
    MAX_EVIDENCE_DOCUMENTS,
    MAX_QUOTES,
    CompanyQualification,
    CompanyQualificationV2,
    CompanyQualificationV2Output,
    QualificationView,
    QuoteCitation,
    SourceQuote,
    parse_stored_qualification,
)


def _output(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "company_name": "Example Dental",
        "estimated_tech_maturity": "Legacy",
        "source_quotes": [{"document_index": 0, "text": "invoices by hand"}],
        "pain_points_detected": ["Invoices are processed by hand"],
        "needs_automation": True,
        "ai_readiness_score": 3,
        "personalized_pitch_angle": "Automate invoice handling.",
        "reasoning": "Manual spreadsheets.",
    }
    return base | overrides


def _stored(**overrides: Any) -> dict[str, Any]:
    base = _output() | {
        "source_quotes": [
            {
                "text": "invoices by hand",
                "url": "https://example.com/about",
                "is_first_party": True,
            }
        ]
    }
    return base | overrides


@pytest.mark.parametrize("index", [0, MAX_EVIDENCE_DOCUMENTS - 1])
def test_citation_accepts_the_index_bounds(index: int) -> None:
    assert QuoteCitation(document_index=index, text="x").document_index == index


@pytest.mark.parametrize("index", [-1, MAX_EVIDENCE_DOCUMENTS])
def test_citation_rejects_indexes_outside_the_bounds(index: int) -> None:
    with pytest.raises(ValidationError):
        QuoteCitation(document_index=index, text="x")


def test_citation_rejects_an_empty_quote() -> None:
    with pytest.raises(ValidationError):
        QuoteCitation(document_index=0, text="")


def test_output_field_order_is_the_contract() -> None:
    assert list(CompanyQualificationV2Output.model_fields) == [
        "company_name",
        "estimated_tech_maturity",
        "source_quotes",
        "pain_points_detected",
        "needs_automation",
        "ai_readiness_score",
        "personalized_pitch_angle",
        "reasoning",
    ]


def test_output_requires_at_least_one_quote() -> None:
    with pytest.raises(ValidationError):
        CompanyQualificationV2Output(**_output(source_quotes=[]))


def test_output_rejects_more_than_the_maximum_quotes() -> None:
    quotes = [
        {"document_index": 0, "text": f"quote {i}"} for i in range(MAX_QUOTES + 1)
    ]
    with pytest.raises(ValidationError):
        CompanyQualificationV2Output(**_output(source_quotes=quotes))


def test_output_rejects_duplicate_citations_ignoring_case() -> None:
    quotes = [
        {"document_index": 1, "text": "Invoices By Hand"},
        {"document_index": 1, "text": "invoices by hand"},
    ]
    with pytest.raises(ValidationError, match="Duplicate item"):
        CompanyQualificationV2Output(**_output(source_quotes=quotes))


def test_output_accepts_the_same_text_from_different_documents() -> None:
    quotes = [
        {"document_index": 0, "text": "invoices by hand"},
        {"document_index": 1, "text": "invoices by hand"},
    ]
    out = CompanyQualificationV2Output(**_output(source_quotes=quotes))
    assert len(out.source_quotes) == 2


def test_output_requires_pain_points_when_automation_is_needed() -> None:
    with pytest.raises(ValidationError, match="pain_points_detected"):
        CompanyQualificationV2Output(**_output(pain_points_detected=[]))


def test_output_rejects_duplicate_pain_points() -> None:
    with pytest.raises(ValidationError, match="duplicates"):
        CompanyQualificationV2Output(
            **_output(pain_points_detected=["Manual", "manual"])
        )


def test_output_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        CompanyQualificationV2Output(**_output(unexpected=1))


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,x",
        "ftp://example.com/",
        "//example.com/",
        "example.com",
        "https://" + "a" * 2050,
    ],
)
def test_source_url_rejects_unsafe_or_oversized_values(url: str) -> None:
    with pytest.raises(ValidationError):
        SourceQuote(text="x", url=url, is_first_party=True)


@pytest.mark.parametrize("url", ["http://example.com/a", "https://example.com/a?x=1"])
def test_source_url_accepts_http_and_https(url: str) -> None:
    assert SourceQuote(text="x", url=url, is_first_party=False).url == url


def test_stored_v2_requires_a_quote() -> None:
    with pytest.raises(ValidationError):
        CompanyQualificationV2(**_stored(source_quotes=[]))


def test_stored_v2_has_the_v1_field_names_in_the_same_order() -> None:
    assert list(CompanyQualificationV2.model_fields) == list(
        CompanyQualification.model_fields
    )


def test_view_converts_v1_string_quotes_to_objects() -> None:
    v1 = CompanyQualification(
        **{
            **_output(),
            "source_quotes": ["invoices by hand"],
        }
    )
    view = QualificationView.model_validate(v1.model_dump(mode="json"))
    quote = view.source_quotes[0]
    assert (quote.text, quote.url, quote.is_first_party) == (
        "invoices by hand",
        None,
        None,
    )


def test_view_passes_v2_objects_through() -> None:
    v2 = CompanyQualificationV2(**_stored())
    view = QualificationView.model_validate(v2.model_dump(mode="json"))
    quote = view.source_quotes[0]
    assert (quote.text, quote.url, quote.is_first_party) == (
        "invoices by hand",
        "https://example.com/about",
        True,
    )


def test_view_reads_a_stored_row_of_either_version_from_attributes() -> None:
    v1 = CompanyQualification(**{**_output(), "source_quotes": ["invoices by hand"]})
    assert QualificationView.model_validate(v1).source_quotes[0].url is None


def test_parse_stored_dispatches_on_the_prompt_version() -> None:
    v1_raw = CompanyQualification(
        **{**_output(), "source_quotes": ["invoices by hand"]}
    ).model_dump(mode="json")
    v2_raw = CompanyQualificationV2(**_stored()).model_dump(mode="json")

    assert isinstance(parse_stored_qualification(v1_raw, "v1"), CompanyQualification)
    assert isinstance(parse_stored_qualification(v2_raw, "v2"), CompanyQualificationV2)


def test_parse_stored_rejects_a_row_of_the_other_shape() -> None:
    v2_raw = CompanyQualificationV2(**_stored()).model_dump(mode="json")
    with pytest.raises(ValidationError):
        parse_stored_qualification(v2_raw, "v1")
