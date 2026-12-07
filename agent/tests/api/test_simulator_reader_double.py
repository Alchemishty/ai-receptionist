"""The route-test simulator reads must agree with real Postgres."""

from tests.api.read_model_double import StaticCallReadModel
from tests.contracts.simulator_reader_contract import (
    contacts,
    contract_simulator_reads,
    stored_transcript,
)


async def test_simulator_reader_double_meets_contract() -> None:
    """Fails if route tests hide wrong picker order or transcript grouping."""
    await contract_simulator_reads(
        StaticCallReadModel(contacts=contacts(), transcripts=(stored_transcript(),))
    )
