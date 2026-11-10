from typing import Any

import pytest
from pydantic import HttpUrl, SecretStr
from pydantic_ai import models

from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import LLMConfig

# Runs at collection time: no test (unit or integration) may hit a real model.
models.ALLOW_MODEL_REQUESTS = False


@pytest.fixture
def cfg() -> LLMConfig:
    return LLMConfig(api_key=SecretStr("test-key"))


@pytest.fixture
def docs() -> list[SourceDocument]:
    return [
        SourceDocument(
            url=HttpUrl("https://example.com/about"),
            title="About Example",
            text="We still process invoices by hand in spreadsheets every week.",
            used_raw=False,
        )
    ]


@pytest.fixture
def qual_args() -> dict[str, Any]:
    return {
        "company_name": "Example Dental",
        "estimated_tech_maturity": "Legacy",
        "ai_readiness_score": 3,
        "needs_automation": True,
        "pain_points_detected": ["Invoices are processed by hand"],
        "source_quotes": ["process invoices by hand"],
        "personalized_pitch_angle": "Automate invoice handling to save hours.",
        "reasoning": "The site says invoices are handled manually in spreadsheets.",
    }
