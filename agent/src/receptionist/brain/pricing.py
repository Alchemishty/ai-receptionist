"""Per-model token prices (USD per million tokens) for the per-call cost on the call log."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from receptionist.brain.ports.storage import LlmCallRecord

CACHE_READ_MULTIPLIER = 0.1


@dataclass(frozen=True)
class Price:
    input_per_million: float
    output_per_million: float


# Claude API list prices for prompts up to 100K tokens (claude-api skill, cached 2026-11-03).
PRICES: dict[str, Price] = {
    "claude-haiku-4-5": Price(1.00, 5.00),
    "claude-haiku-4-5-20251001": Price(1.00, 5.00),
    # AWS public Bedrock pricing table, Mumbai source, checked 2026-11-16:
    # https://aws.amazon.com/bedrock/pricing/ (standard geo vs global inference).
    "in.anthropic.claude-haiku-4-5-20251001-v1:0": Price(1.10, 5.50),
    "global.anthropic.claude-haiku-4-5-20251001-v1:0": Price(1.00, 5.00),
    "claude-haiku-5-5": Price(0.10, 0.50),
    "claude-sonnet-5-5": Price(2.00, 10.00),
}


def cost_usd(usage: Sequence[LlmCallRecord]) -> float:
    total = 0.0
    for item in usage:
        price = PRICES.get(item.model)
        if price is None:
            raise ValueError(f"no price configured for model {item.model}")
        total += (
            item.tokens_in * price.input_per_million
            + item.cache_read_tokens * price.input_per_million * CACHE_READ_MULTIPLIER
            + item.tokens_out * price.output_per_million
        ) / 1_000_000
    return round(total, 6)
