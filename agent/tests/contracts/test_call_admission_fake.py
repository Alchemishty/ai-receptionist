"""The in-memory CallAdmission meets the shared contract (Plan 3d Task 2)."""

import pytest

from receptionist.adapters.fakes.call_admission import InMemoryCallAdmission
from receptionist.brain.ports.call_admission import CallAdmission
from receptionist.core.call_admission import AdmissionConfig
from tests.contracts.call_admission_contract import CONTRACTS


async def make_fake(config: AdmissionConfig) -> CallAdmission:
    return InMemoryCallAdmission(config)


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda c: c.__name__)
async def test_fake_admission_meets_contract(contract) -> None:  # type: ignore[no-untyped-def]  # contract callables share one signature
    """Fails if the fake drifts from the capacity contract, so typed-call and voice tests
    built on it would admit calls the Postgres store refuses (or the reverse)."""
    await contract(make_fake)
