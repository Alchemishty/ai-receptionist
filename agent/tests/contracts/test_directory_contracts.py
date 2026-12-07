import pytest

from tests.contracts.directory_contract import ALL_DIRECTORY_CONTRACTS
from tests.contracts.test_fakes_meet_contracts import make_fake_stores


@pytest.mark.parametrize("contract", ALL_DIRECTORY_CONTRACTS, ids=lambda c: c.__name__)
async def test_fake_directory_source_meets_contract(contract) -> None:  # type: ignore[no-untyped-def]  # parametrised contract runner
    """Fails if the fake directory source drifts from the contract, so the context and
    directory tests that run on it say nothing about Postgres."""
    await contract(make_fake_stores)
