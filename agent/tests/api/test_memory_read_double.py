"""The route-test Rules & Memory reader must agree with Postgres, or route tests lie."""

import pytest

from tests.api.memory_read_double import StaticMemoryReader
from tests.contracts.memory_read_contract import (
    CONTRACTS,
    contact_views,
    number_views,
    org_views,
    rule_views,
    token_views,
)


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda c: c.__name__)
async def test_memory_read_double_meets_contract(contract):
    """Fails if the double orders, filters or loses memory differently from the contract."""
    reader = StaticMemoryReader(
        rule_views(),
        orgs=org_views(),
        numbers=number_views(),
        contacts=contact_views(),
        tokens=token_views(),
    )
    await contract(reader)
