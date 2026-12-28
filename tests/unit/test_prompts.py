import hashlib
import re
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest

from leadgen.agents.discovery import DISCOVERY_PROMPT_VERSION
from leadgen.agents.prompts import load_prompt
from leadgen.config.settings import QualificationConfig
from leadgen.utils.domains import normalize_domain

_LABELS = Path(__file__).resolve().parents[2] / "eval" / "labels.toml"

_SHA256 = {
    # Locked at 6afe21f: the immutable v1 prompts must never change.
    "qualification_v1.md": (
        "29a6ecc7bcf4081ed5383a902f86fa33081cff33d11b740d6d9eb9a5721057db"
    ),
    "discovery_v1.md": (
        "b205255bfe3db1b01906238c4748094e7cc48472bc379b81efb0b230144feac1"
    ),
    # LG-013 Appendix A.
    "qualification_v2.md": (
        "718f762ac6a84dc3b5722dda32e8b13a4c00e1b5dc21fb42498090e69ff53bb4"
    ),
    # LG-014 Appendix A (G12).
    "qualification_v3.md": (
        "9485306076df10656dfa9977c64845fdac4bdd57980218a08d2135d4dc122db9"
    ),
    # LG-014-F1/S4, bands restored to v3 in S4b (new file; v3 above stays immutable).
    "qualification_v4.md": (
        "d869cf921e2d9c1573c762fb837c342f24544e55f86c7544835dfb9d30a494c1"
    ),
    # LG-017 S2 B4: aimed at small independent distributors.
    "discovery_v3.md": (
        "a62dce76b587bb16ebbccab0a06248b3c255588388d974b5ab22858a3b16385f"
    ),
    # LG-017 S2 B1: business type and stated size.
    "qualification_v5.md": (
        "6b6637c5fd48ca5fe64e4f20da49c25804c73750710697200aa8e62080247033"
    ),
    # LG-015 B1: v1 unchanged plus a section for follow-up rounds.
    "discovery_v2.md": (
        "e9ca26b62ed17014767b950d1565068553c5d8a7bac78dc402804a87ee631b67"
    ),
    # LG-017-F1 B1: drops search results before any research.
    "discovery_filter_v1.md": (
        "3737d3b5f6c990ea7aec1172799b2bd873a1f327b95f333cac05eebdc1cf0c53"
    ),
    # LG-015 B4: the website people agent.
    "site_people_v1.md": (
        "451e333294d6b3b00a5130a8419f6aed57bce53b1dfe3053e968bbe0f1b47d3f"
    ),
    # LG-020: the research agent and its fact check.
    "research_v1.md": (
        "792d83393797b52cb6a8b35ea3f9cac2de40514bd3c1aef49eb644601465a87d"
    ),
    "fact_check_v1.md": (
        "98dca1a268d157b393f953ee78802882cd042b037d7a95309d25a81508b860e6"
    ),
}


def test_every_prompt_file_is_pinned() -> None:
    present = {
        entry.name
        for entry in files("leadgen.agents.prompts").iterdir()
        if entry.name.endswith(".md")
    }
    assert present == set(_SHA256)


def test_qualification_prompt_loads() -> None:
    text = load_prompt("qualification", "v1")
    assert "untrusted_web_content" in text
    assert "submit_qualification" in text
    assert "VERBATIM" in text


def test_discovery_prompt_loads() -> None:
    text = load_prompt("discovery", "v1")
    assert "run_parameters" in text
    assert "submit_plan" in text


def test_missing_prompt_raises() -> None:
    with pytest.raises(FileNotFoundError):
        load_prompt("qualification", "v99")


def test_prompt_is_cached() -> None:
    assert load_prompt("discovery", "v1") is load_prompt("discovery", "v1")


@pytest.mark.parametrize("name", sorted(_SHA256))
def test_prompt_files_are_pinned(name: str) -> None:
    """LG-013 U27: any edit to a prompt must be a deliberate, reviewed change."""
    data = (files("leadgen.agents.prompts") / name).read_bytes()

    assert hashlib.sha256(data).hexdigest() == _SHA256[name]


def test_qualification_v2_prompt_loads() -> None:
    text = load_prompt("qualification", "v2")
    assert "untrusted_web_content" in text
    assert "submit_qualification" in text
    assert "document_index" in text
    assert "VERBATIM" in text


def test_qualification_v3_prompt_loads() -> None:
    """LG-014 U14-2."""
    text = load_prompt("qualification", "v3")
    for needle in (
        "untrusted_web_content",
        "submit_qualification",
        "document_index",
        "VERBATIM",
        "BUYER FIT",
    ):
        assert needle in text, needle
    assert text.isascii()
    assert text.endswith("\n")
    assert not text.endswith("\n\n")
    assert "\r" not in text
    data = (files("leadgen.agents.prompts") / "qualification_v3.md").read_bytes()
    assert len(data) == 6978


def test_discovery_uses_v3_and_qualification_defaults_to_v3() -> None:
    """LG-014 U14-3, moved to discovery v2 by LG-015 B1 and to v3 by LG-017 S2 B4."""
    assert DISCOVERY_PROMPT_VERSION == "v3"
    assert QualificationConfig().prompt_version == "v3"
    assert load_prompt("discovery", DISCOVERY_PROMPT_VERSION) == load_prompt(
        "discovery", "v3"
    )
    with pytest.raises(FileNotFoundError):
        load_prompt("discovery", "v4")


def test_discovery_v2_is_v1_plus_a_follow_up_section() -> None:
    """LG-015 B1: a first round reads exactly the v1 rules."""
    v1 = load_prompt("discovery", "v1")
    v2 = load_prompt("discovery", "v2")

    assert v2.startswith(v1)
    added = v2.removeprefix(v1)
    assert added.startswith("\n\n# Follow-up rounds\n")
    assert added.count("\n# ") == 1
    assert "only when <run_parameters> contains round 2 or higher" in " ".join(
        added.split()
    )
    assert v2.isascii()
    assert "\r" not in v2


def test_discovery_v3_keeps_the_follow_up_section_of_v2() -> None:
    heading = "# Follow-up rounds"
    v2 = load_prompt("discovery", "v2")
    v3 = load_prompt("discovery", "v3")

    assert v3.partition(heading)[1:] == v2.partition(heading)[1:]


def test_qualification_v4_prompt_loads() -> None:
    """LG-014-F1/S4: v4 keeps the v3 contract and adds class-level caps."""
    text = load_prompt("qualification", "v4")
    flat = " ".join(text.split())
    for needle in (
        "untrusted_web_content",
        "submit_qualification",
        "document_index",
        "VERBATIM",
        "BUYER FIT",
        "Target segment: independent industrial and wholesale parts distributors",
        "Missing evidence of the segment is not evidence of a different segment",
    ):
        assert needle in flat, needle
    assert text.isascii()
    assert text.endswith("\n")
    assert not text.endswith("\n\n")
    assert "\r" not in text


def test_v4_is_a_new_file_and_v3_is_untouched() -> None:
    v3 = load_prompt("qualification", "v3")
    v4 = load_prompt("qualification", "v4")

    assert v3 != v4
    # Everything outside the caps and the band line is still the v3 text.
    assert v4.split("# Rubric")[0] == v3.split("# Rubric")[0]
    assert v4.split("Consistency rules:")[1] == v3.split("Consistency rules:")[1]
    # The segment acts only through the cap-4 clause: a band needs no positive
    # evidence of it, so missing evidence never holds a score down.
    assert (
        v4.split("Bands:")[1].split("Consistency rules:")[0]
        == v3.split("Bands:")[1].split("Consistency rules:")[0]
    )


def test_v4_has_no_size_or_location_cap() -> None:
    text = " ".join(load_prompt("qualification", "v4").lower().split())

    assert "size and location never lower a score" in text
    for banned in ("headcount", "employees", "revenue"):
        assert banned not in text, banned


def _label_domains() -> list[str]:
    cases = tomllib.loads(_LABELS.read_text(encoding="utf-8"))["case"]
    return [str(case["domain"]) for case in cases]


def test_the_label_file_has_domains_to_guard_against() -> None:
    assert len(_label_domains()) >= 30


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


@pytest.mark.parametrize("version", ["v3", "v4", "v5"])
def test_a_qualification_prompt_has_no_evaluation_domain(version: str) -> None:
    """Class-level rules only: a domain in the prompt would be teaching the test."""
    text = load_prompt("qualification", version).lower()

    for domain in _label_domains():
        normalized = normalize_domain(domain)
        assert normalized is not None
        assert normalized not in text, normalized


@pytest.mark.parametrize("version", ["v4", "v5"])
def test_a_later_prompt_adds_no_evaluation_company_name(version: str) -> None:
    """A bare company name counts too, unless v3 already used it as a plain word."""
    v3_words = _words(load_prompt("qualification", "v3"))
    words = _words(load_prompt("qualification", version))

    for domain in _label_domains():
        normalized = normalize_domain(domain)
        assert normalized is not None
        name = normalized.split(".")[0]
        if name not in v3_words:
            assert name not in words, name
