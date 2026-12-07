"""The route-test worker-heartbeat read must agree with real Postgres."""

from tests.api.read_model_double import StaticCallReadModel
from tests.contracts.worker_status_contract import contract_worker_last_seen, heartbeats


async def test_worker_status_double_meets_contract() -> None:
    """Fails if health route tests hide a wrong newest-heartbeat or agent filter."""
    double = StaticCallReadModel(worker_heartbeats=[(name, at) for _, name, at in heartbeats()])
    await contract_worker_last_seen(double)
