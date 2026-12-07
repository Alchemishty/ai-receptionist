"""The fake and voice adapter must consume the same per-utterance timing contract."""

from receptionist.brain.ports.latency import TurnLatencySource


def contract_take_returns_and_forgets_stages(source: TurnLatencySource) -> None:
    """Fails if timing reads lose values or can be consumed twice."""
    assert source.take("unknown") == {}
    assert source.take("u1") == {"tts_first_audio_ms": 180}
    assert source.take("u1") == {}
