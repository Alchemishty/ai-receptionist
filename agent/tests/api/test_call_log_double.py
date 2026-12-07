"""The route-test call log must agree with the Postgres reader, or route tests lie."""

import pytest

from tests.api.call_log_double import StaticCallLog
from tests.contracts.call_log_contract import CONTRACTS, scenario


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda c: c.__name__)
async def test_call_log_double_meets_contract(contract):
    """Fails if the double's views, badges, paging or detail differ from the contract."""
    await contract(StaticCallLog(scenario()))
