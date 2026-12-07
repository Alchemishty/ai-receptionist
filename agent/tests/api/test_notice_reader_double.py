"""The route-test notice reader must agree with real Postgres filtering."""

from tests.api.read_model_double import StaticCallReadModel
from tests.contracts.notice_reader_contract import contract_recent_notices, notices


async def test_notice_reader_double_meets_contract() -> None:
    """Fails if route tests hide a wrong seen window, order or limit in the console list."""
    await contract_recent_notices(StaticCallReadModel(notices=notices()))
