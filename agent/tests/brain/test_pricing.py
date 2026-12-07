import pytest

from receptionist.brain.pricing import cost_usd
from tests.contracts.storage_contract import llm_call_record


def test_cost_usd_prices_haiku_45_row() -> None:
    """Fails if a claude-haiku-4-5 call row (the default Responder) has no price, which makes
    post-call raise for every real call."""
    row = llm_call_record(
        role="responder",
        model="claude-haiku-4-5",
        tokens_in=1_000_000,
        tokens_out=100_000,
        cache_read_tokens=0,
    )
    assert cost_usd([row]) == 1.50  # cost_usd rounds to 6 places, so exact


@pytest.mark.parametrize(
    ("model_id", "expected_cost_usd"),
    [
        ("claude-haiku-4-5-20251001", 1.60),
        ("in.anthropic.claude-haiku-4-5-20251001-v1:0", 1.76),
        ("global.anthropic.claude-haiku-4-5-20251001-v1:0", 1.60),
    ],
)
def test_cost_prices_haiku_45_routes_and_dated_alias(
    model_id: str, expected_cost_usd: float
) -> None:
    """Fails if supported Haiku 4.5 route IDs break post-call accounting or India geo rates
    are guessed to equal the cheaper direct/global price (including cache reads)."""
    row = llm_call_record(
        role="responder",
        model=model_id,
        tokens_in=1_000_000,
        tokens_out=100_000,
        cache_read_tokens=1_000_000,
    )
    assert cost_usd([row]) == expected_cost_usd  # rounded to 6 places, so exact
