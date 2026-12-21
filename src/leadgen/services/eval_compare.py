"""
How steady are the verdicts? Compares reports of ``leadgen eval run`` (LG-017).

Only cases judged on the same evidence are compared: equal ``context_sha256``
means the model read the same pages. Pure: no files, no providers, no database.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

from leadgen.domain.schemas import NormalizedDomain, RejectionReason
from leadgen.services.evaluation import (
    CATEGORIES,
    CaseOutcome,
    CaseStatus,
    Category,
    EvalReport,
    EvalSource,
    VerdictName,
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True, slots=True)
class ReportInput:
    """One report, and the path it was read from."""

    path: str
    verdict: VerdictName
    report: EvalReport


class ComparedReport(_Model):
    path: str
    prompt_version: str
    llm_model: str | None
    reasoning_effort: str | None
    source: EvalSource
    verdict: VerdictName


class FlipRate(_Model):
    comparable: int
    flips: int
    # None when there is nothing to compare.
    rate: float | None


class ComparedCase(_Model):
    """One case, with one entry per report in the order given."""

    domain: NormalizedDomain
    category: Category
    statuses: tuple[CaseStatus, ...]
    scores: tuple[int | None, ...]
    # None for a report of a prompt without reasons, or written before LG-017 S2.
    rejection_reasons: tuple[tuple[RejectionReason, ...] | None, ...]


class PartialCase(_Model):
    domain: NormalizedDomain
    # Numbers of the reports without this case, counted from 1.
    missing_from: tuple[int, ...]


class CategoryChange(_Model):
    domain: NormalizedDomain
    # None for a report without this case.
    categories: tuple[Category | None, ...]


class ScoreSpread(_Model):
    """The largest difference between the scores of one case that did not flip."""

    spread: int
    # The cases with that spread; empty when every score was the same.
    domains: tuple[NormalizedDomain, ...]


class EvalComparison(_Model):
    reports: tuple[ComparedReport, ...]
    overall: FlipRate
    # Categories with at least one comparable case.
    by_category: dict[Category, FlipRate]
    flips: tuple[ComparedCase, ...]
    # Cases that ended as ERROR in at least one report: never a flip.
    errors: tuple[ComparedCase, ...]
    changed_evidence: tuple[NormalizedDomain, ...]
    # Cases every report failed the same way before the model was asked.
    decided_without_model: int
    only_in_some: tuple[PartialCase, ...]
    category_changes: tuple[CategoryChange, ...]
    largest_steady_spread: ScoreSpread | None


def _compared(outcomes: Sequence[CaseOutcome]) -> ComparedCase:
    last = outcomes[-1]
    return ComparedCase(
        domain=last.domain,
        category=last.category,
        statuses=tuple(o.status for o in outcomes),
        scores=tuple(o.score for o in outcomes),
        rejection_reasons=tuple(o.rejection_reasons for o in outcomes),
    )


def _flipped(case: ComparedCase) -> bool:
    return len(set(case.statuses)) > 1


def _rate(cases: Sequence[ComparedCase]) -> FlipRate:
    flips = sum(_flipped(c) for c in cases)
    return FlipRate(
        comparable=len(cases),
        flips=flips,
        rate=flips / len(cases) if cases else None,
    )


def _largest_spread(cases: Sequence[ComparedCase]) -> ScoreSpread | None:
    spreads: dict[NormalizedDomain, int] = {}
    for case in cases:
        scores = [s for s in case.scores if s is not None]
        if len(scores) == len(case.scores):
            spreads[case.domain] = max(scores) - min(scores)
    if not spreads:
        return None
    largest = max(spreads.values())
    widest = tuple(d for d, spread in spreads.items() if spread == largest)
    return ScoreSpread(spread=largest, domains=widest if largest else ())


def compare_reports(inputs: Sequence[ReportInput]) -> EvalComparison:
    """Compare the cases of two or more reports, matched by domain."""
    if len(inputs) < 2:
        raise ValueError("at least two reports are needed")

    by_domain = [{o.domain: o for o in i.report.outcomes} for i in inputs]
    # In the order of the last report, which also decides the category.
    domains = dict.fromkeys(d for cases in reversed(by_domain) for d in cases)

    comparable: list[ComparedCase] = []
    errors: list[ComparedCase] = []
    changed: list[NormalizedDomain] = []
    partial: list[PartialCase] = []
    category_changes: list[CategoryChange] = []
    without_model = 0

    for domain in domains:
        row = [cases.get(domain) for cases in by_domain]
        found = [o for o in row if o is not None]
        if len({o.category for o in found}) > 1:
            category_changes.append(
                CategoryChange(
                    domain=domain,
                    categories=tuple(None if o is None else o.category for o in row),
                )
            )
        if len(found) < len(row):
            missing = tuple(n for n, o in enumerate(row, start=1) if o is None)
            partial.append(PartialCase(domain=domain, missing_from=missing))
            continue

        hashes = {o.context_sha256 for o in found}
        # An ERROR has no hash, so it is looked at before the evidence.
        if any(o.status == "ERROR" for o in found):
            errors.append(_compared(found))
        elif hashes == {None} and len({(o.status, o.error_type) for o in found}) == 1:
            without_model += 1
        elif len(hashes) > 1 or None in hashes:
            changed.append(domain)
        else:
            comparable.append(_compared(found))

    by_category = {c: [k for k in comparable if k.category == c] for c in CATEGORIES}
    return EvalComparison(
        reports=tuple(
            ComparedReport(
                path=i.path,
                prompt_version=i.report.prompt_version,
                llm_model=i.report.llm_model,
                reasoning_effort=i.report.reasoning_effort,
                source=i.report.source,
                verdict=i.verdict,
            )
            for i in inputs
        ),
        overall=_rate(comparable),
        by_category={c: _rate(cases) for c, cases in by_category.items() if cases},
        flips=tuple(c for c in comparable if _flipped(c)),
        errors=tuple(errors),
        changed_evidence=tuple(changed),
        decided_without_model=without_model,
        only_in_some=tuple(partial),
        category_changes=tuple(category_changes),
        largest_steady_spread=_largest_spread(
            [c for c in comparable if not _flipped(c)]
        ),
    )


__all__ = [
    "CategoryChange",
    "ComparedCase",
    "ComparedReport",
    "EvalComparison",
    "FlipRate",
    "PartialCase",
    "ReportInput",
    "ScoreSpread",
    "compare_reports",
]
