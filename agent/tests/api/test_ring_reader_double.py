"""The route-test ring reader must agree with real Postgres filtering."""

from tests.api.read_model_double import StaticCallReadModel
from tests.contracts.ring_reader_contract import contract_recent_rings, rings


async def test_ring_reader_double_meets_contract() -> None:
    """Fails if route tests hide incorrect recent-ring boundaries, ordering or call facts."""
    await contract_recent_rings(StaticCallReadModel(rings=rings()))
