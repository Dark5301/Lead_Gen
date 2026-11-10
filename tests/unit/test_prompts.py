import pytest

from leadgen.agents.prompts import load_prompt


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
