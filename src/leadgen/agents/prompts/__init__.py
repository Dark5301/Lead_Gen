import functools
from importlib.resources import files
from typing import Literal

from leadgen.domain.schemas import PromptVersion


@functools.cache
def load_prompt(
    kind: Literal[
        "qualification",
        "discovery",
        "discovery_filter",
        "site_people",
        "research",
        "fact_check",
    ],
    version: PromptVersion,
) -> str:
    name = f"{kind}_{version}.md"
    prompt_file = files("leadgen.agents.prompts") / name
    if not prompt_file.is_file():
        raise FileNotFoundError(name)
    return prompt_file.read_text(encoding="utf-8")
