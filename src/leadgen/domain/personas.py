import re
from dataclasses import dataclass
from typing import Final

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


# Who to contact, for every search (LG-017-F1): we target small businesses only.
CONTACT_PERSONA: Final[PersonaSpec] = PersonaSpec(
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
    "CONTACT_PERSONA",
    "GLOBAL_EXCLUSIONS",
    "PersonaSpec",
    "TitleRule",
    "match_title",
    "normalize_for_match",
]
