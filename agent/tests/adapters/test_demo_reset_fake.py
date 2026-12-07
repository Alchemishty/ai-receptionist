"""The DemoReset fake must satisfy the same scenarios as Postgres."""

import pytest

from receptionist.adapters.fakes.call_admission import InMemoryCallAdmission
from receptionist.adapters.fakes.storage import InMemoryDemoReset, in_memory_stores
from receptionist.core.call_admission import AdmissionConfig
from tests.contracts.demo_reset_contract import (
    ADMISSION_CONTRACTS,
    ADMISSION_TTL_SECONDS,
    CONTRACTS,
)


@pytest.mark.parametrize("contract", CONTRACTS, ids=lambda contract: contract.__name__)
async def test_demo_reset_fake_contract(contract) -> None:  # type: ignore[no-untyped-def]  # parametrized contract callable
    """Fails if the reset fake differs from the durable reset's contract."""
    stores = in_memory_stores()
    await contract(InMemoryDemoReset(stores), stores, stores.contacts, stores.contacts)


@pytest.mark.parametrize("contract", ADMISSION_CONTRACTS, ids=lambda contract: contract.__name__)
async def test_demo_reset_fake_admission_contract(contract) -> None:  # type: ignore[no-untyped-def]  # parametrized contract callable
    """Fails if the reset fake ignores held call capacity the durable reset refuses on."""
    stores = in_memory_stores()
    admission = InMemoryCallAdmission(AdmissionConfig(2, ADMISSION_TTL_SECONDS, 30))
    await contract(
        InMemoryDemoReset(stores, admission=admission), admission, stores, stores.contacts
    )
