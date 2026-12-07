from receptionist.adapters.fakes.latency import InMemoryTurnLatencySource
from tests.contracts.latency_contract import contract_take_returns_and_forgets_stages


def test_fake_latency_shared_contract() -> None:
    """Fails if the fake disagrees with voice about consuming stored utterance stages."""
    source = InMemoryTurnLatencySource()
    source.record("u1", {"tts_first_audio_ms": 180})
    contract_take_returns_and_forgets_stages(source)
