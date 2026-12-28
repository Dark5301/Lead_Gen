"""What the models cost, for the console's estimate only (LG-020). Pure: no I/O."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Final

# When the prices below were looked up. Update both together.
PRICES_AS_OF: Final[date] = date(2026, 12, 28)
_PER_TOKENS: Final[int] = 1_000_000


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """Dollars per million tokens. Thinking is billed as output."""

    input: float
    output: float


MODEL_PRICES: Final[Mapping[str, ModelPrice]] = MappingProxyType(
    {
        "gemini-helium": ModelPrice(input=1.50, output=7.50),
        "gemini-4-neon": ModelPrice(input=3.00, output=15.00),
    }
)


def bare_model(model: str) -> str:
    """The model id without the provider: "openai:gemini-helium" is gemini-helium."""
    return model.partition(":")[2] or model


def cost_dollars(model: str, *, input_tokens: int, output_tokens: int) -> float | None:
    """
    The estimated cost, or None for a model whose price we do not know.

    Cached input is counted as normal input, so the figure can be slightly high.
    """
    price = MODEL_PRICES.get(bare_model(model))
    if price is None:
        return None
    return (input_tokens * price.input + output_tokens * price.output) / _PER_TOKENS


__all__ = ["MODEL_PRICES", "PRICES_AS_OF", "ModelPrice", "bare_model", "cost_dollars"]
