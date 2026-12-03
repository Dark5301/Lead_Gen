import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from leadgen.domain.contacts import ContactSeniority


@dataclass(frozen=True, slots=True)
class TitleRule:
    phrase: str
    seniority: ContactSeniority


@dataclass(frozen=True, slots=True)
class PersonaSpec:
    provider_seniority: str
    provider_departments: str
    tiers: tuple[tuple[TitleRule, ...], ...]


def normalize_for_match(raw: str) -> str:
    text = raw.lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = text.strip()
    return re.sub(r"\bvice president\b", "vp", text)


GLOBAL_EXCLUSIONS: Final[frozenset[str]] = frozenset(
    {
        "assistant",
        "intern",
        "advisor",
        "adviser",
        "board",
        "investor",
        "former",
        "ex",
        "recruiter",
        "talent",
        "coordinator",
        "associate",
        "analyst",
        "specialist",
        "student",
        "to the",
    }
)


def _has_phrase(text: str, phrase: str) -> bool:
    return f" {phrase} " in f" {text} "


_SMB_PERSONA: Final[PersonaSpec] = PersonaSpec(
    provider_seniority="executive",
    provider_departments="executive,management,operations",
    tiers=(
        (
            TitleRule("owner", ContactSeniority.OWNER),
            TitleRule("founder", ContactSeniority.FOUNDER),
            TitleRule("co founder", ContactSeniority.FOUNDER),
            TitleRule("ceo", ContactSeniority.C_LEVEL),
            TitleRule("chief executive", ContactSeniority.C_LEVEL),
            TitleRule("president", ContactSeniority.C_LEVEL),
            TitleRule("managing director", ContactSeniority.C_LEVEL),
            TitleRule("managing partner", ContactSeniority.OWNER),
        ),
        (
            TitleRule("coo", ContactSeniority.C_LEVEL),
            TitleRule("chief operating", ContactSeniority.C_LEVEL),
            TitleRule("general manager", ContactSeniority.HEAD),
            TitleRule("head of operations", ContactSeniority.HEAD),
        ),
        (
            TitleRule("cto", ContactSeniority.C_LEVEL),
            TitleRule("chief technology", ContactSeniority.C_LEVEL),
            TitleRule("head of technology", ContactSeniority.HEAD),
        ),
    ),
)

_MID_MARKET_PERSONA: Final[PersonaSpec] = PersonaSpec(
    provider_seniority="executive,senior",
    provider_departments="executive,operations,it,management",
    tiers=(
        (
            TitleRule("coo", ContactSeniority.C_LEVEL),
            TitleRule("vp operations", ContactSeniority.VP),
            TitleRule("head of operations", ContactSeniority.HEAD),
            TitleRule("cto", ContactSeniority.C_LEVEL),
            TitleRule("vp engineering", ContactSeniority.VP),
        ),
        (
            TitleRule("ceo", ContactSeniority.C_LEVEL),
            TitleRule("founder", ContactSeniority.FOUNDER),
            TitleRule("president", ContactSeniority.C_LEVEL),
        ),
        (
            TitleRule("director of operations", ContactSeniority.DIRECTOR),
            TitleRule("director of engineering", ContactSeniority.DIRECTOR),
            TitleRule("head of it", ContactSeniority.HEAD),
            TitleRule("cio", ContactSeniority.C_LEVEL),
        ),
    ),
)

_ENTERPRISE_PERSONA: Final[PersonaSpec] = PersonaSpec(
    provider_seniority="senior,executive",
    provider_departments="operations,it,management",
    tiers=(
        (
            TitleRule("vp operations", ContactSeniority.VP),
            TitleRule("vp engineering", ContactSeniority.VP),
            TitleRule("director of operations", ContactSeniority.DIRECTOR),
            TitleRule("director of engineering", ContactSeniority.DIRECTOR),
            TitleRule("head of automation", ContactSeniority.HEAD),
            TitleRule("head of digital transformation", ContactSeniority.HEAD),
        ),
        (
            TitleRule("coo", ContactSeniority.C_LEVEL),
            TitleRule("cio", ContactSeniority.C_LEVEL),
            TitleRule("cto", ContactSeniority.C_LEVEL),
            TitleRule("chief digital", ContactSeniority.C_LEVEL),
        ),
        (
            TitleRule("senior director operations", ContactSeniority.DIRECTOR),
            TitleRule("senior director engineering", ContactSeniority.DIRECTOR),
            TitleRule("head of shared services", ContactSeniority.HEAD),
        ),
    ),
)

_ANY_PERSONA: Final[PersonaSpec] = PersonaSpec(
    provider_seniority="executive,senior",
    provider_departments="executive,operations,it,management",
    tiers=(
        (
            TitleRule("founder", ContactSeniority.FOUNDER),
            TitleRule("owner", ContactSeniority.OWNER),
            TitleRule("ceo", ContactSeniority.C_LEVEL),
            TitleRule("coo", ContactSeniority.C_LEVEL),
            TitleRule("cto", ContactSeniority.C_LEVEL),
        ),
        (
            TitleRule("vp operations", ContactSeniority.VP),
            TitleRule("vp engineering", ContactSeniority.VP),
            TitleRule("head of operations", ContactSeniority.HEAD),
        ),
        (
            TitleRule("director of operations", ContactSeniority.DIRECTOR),
            TitleRule("director of engineering", ContactSeniority.DIRECTOR),
        ),
    ),
)

_PERSONAS: Final[Mapping[str, PersonaSpec]] = MappingProxyType(
    {
        "smb": _SMB_PERSONA,
        "mid_market": _MID_MARKET_PERSONA,
        "enterprise": _ENTERPRISE_PERSONA,
        "any": _ANY_PERSONA,
    }
)


def persona_for(
    company_size: Literal["smb", "mid_market", "enterprise", "any"] | None,
) -> PersonaSpec:
    if company_size is None:
        return _ANY_PERSONA
    return _PERSONAS[company_size]


def match_title(raw_title: str, persona: PersonaSpec) -> tuple[int, TitleRule] | None:
    text = normalize_for_match(raw_title)

    if any(_has_phrase(text, word) for word in GLOBAL_EXCLUSIONS):
        return None

    for tier_number, tier in enumerate(persona.tiers, start=1):
        for rule in tier:
            if _has_phrase(text, rule.phrase):
                return tier_number, rule

    return None


__all__ = [
    "GLOBAL_EXCLUSIONS",
    "PersonaSpec",
    "TitleRule",
    "match_title",
    "normalize_for_match",
    "persona_for",
]
