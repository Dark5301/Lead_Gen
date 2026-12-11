import hashlib
from importlib.resources import files

import pytest

from leadgen.agents.discovery import DISCOVERY_PROMPT_VERSION
from leadgen.agents.prompts import load_prompt
from leadgen.config.settings import QualificationConfig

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
}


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


def test_discovery_stays_on_v1_while_qualification_defaults_to_v3() -> None:
    """LG-014 U14-3."""
    assert DISCOVERY_PROMPT_VERSION == "v1"
    assert QualificationConfig().prompt_version == "v3"
    assert load_prompt("discovery", DISCOVERY_PROMPT_VERSION) == load_prompt(
        "discovery", "v1"
    )
    with pytest.raises(FileNotFoundError):
        load_prompt("discovery", "v3")


def test_there_is_no_discovery_v2_prompt() -> None:
    with pytest.raises(FileNotFoundError):
        load_prompt("discovery", "v2")
