"""Dynamic endpointing: adapts min_delay to the caller's pause rhythm.

Tests exercise LiveKit's DynamicEndpointing class directly and verify our
dynamic config builder produces the right options dict. These run without
touching production session_options.py.
"""

from livekit.agents.voice.endpointing import (
    BaseEndpointing,
    DynamicEndpointing,
    create_endpointing,
)

from tests.voice.experimental.optimizations import dynamic_endpointing_options


class TestDynamicEndpointingConfig:
    def test_mode_is_dynamic(self) -> None:
        """Fails if the builder doesn't set mode='dynamic'."""
        opts = dynamic_endpointing_options()
        assert opts["mode"] == "dynamic"

    def test_default_values(self) -> None:
        """Fails if defaults diverge from production's fixed-mode values."""
        opts = dynamic_endpointing_options()
        assert opts["min_delay"] == 0.5
        assert opts["max_delay"] == 3.0
        assert opts["alpha"] == 0.9

    def test_create_endpointing_returns_dynamic_instance(self) -> None:
        """Fails if LiveKit's factory doesn't recognise our mode='dynamic' config."""
        opts = dynamic_endpointing_options(min_delay=0.4, max_delay=2.0, alpha=0.85)
        instance = create_endpointing(opts)  # type: ignore[arg-type]
        assert isinstance(instance, DynamicEndpointing)
        assert instance.min_delay == 0.4
        assert instance.max_delay == 2.0

    def test_fixed_mode_returns_base_instance(self) -> None:
        """Fails if create_endpointing doesn't distinguish fixed from dynamic."""
        opts = {"mode": "fixed", "min_delay": 0.5, "max_delay": 3.0}
        instance = create_endpointing(opts)  # type: ignore[arg-type]
        assert isinstance(instance, BaseEndpointing)
        assert not isinstance(instance, DynamicEndpointing)


class TestDynamicEndpointingAdaptation:
    """Verify the EMA actually learns caller pause patterns."""

    def _make(
        self, min_delay: float = 0.5, max_delay: float = 3.0, alpha: float = 0.5
    ) -> DynamicEndpointing:
        return DynamicEndpointing(min_delay=min_delay, max_delay=max_delay, alpha=alpha)

    def test_initial_min_delay_matches_configured(self) -> None:
        """Fails if DynamicEndpointing starts with a different min_delay than requested."""
        ep = self._make(min_delay=0.5)
        assert ep.min_delay == 0.5

    def test_fast_speaker_stays_at_low_floor(self) -> None:
        """Fails if a fast speaker's min_delay drifts above the configured floor.
        The value proposition: set min_delay LOW (0.2s); for fast speakers it stays
        there, giving faster commits than the production 0.5s fixed delay."""
        ep = self._make(min_delay=0.2, alpha=0.5)
        t = 0.0
        for _ in range(10):
            ep.on_start_of_speech(t)
            t += 0.3  # 300 ms of speech
            ep.on_end_of_speech(t)
            t += 0.15  # 150 ms pause (fast speaker)
        # min_delay should stay at or near the configured floor (0.2s)
        assert ep.min_delay <= 0.25, (
            f"fast speaker's min_delay should stay near 0.2s floor, got {ep.min_delay}"
        )

    def test_long_pauses_raise_min_delay(self) -> None:
        """Fails if observing long pauses doesn't raise min_delay toward max_delay,
        preventing premature commits for a deliberate speaker."""
        ep = self._make(min_delay=0.3, max_delay=3.0, alpha=0.5)
        t = 0.0
        for _ in range(10):
            ep.on_start_of_speech(t)
            t += 0.5
            ep.on_end_of_speech(t)
            t += 1.5  # 1500 ms pauses
        assert ep.min_delay > 0.3, f"min_delay should have increased, got {ep.min_delay}"

    def test_min_delay_never_exceeds_max_delay(self) -> None:
        """Fails if the EMA allows min_delay to exceed the configured ceiling."""
        ep = self._make(min_delay=0.3, max_delay=1.0, alpha=0.5)
        t = 0.0
        for _ in range(20):
            ep.on_start_of_speech(t)
            t += 0.3
            ep.on_end_of_speech(t)
            t += 5.0  # very long pauses
        assert ep.min_delay <= ep.max_delay

    def test_agent_speech_pauses_not_learned(self) -> None:
        """Fails if the gap during an agent reply is learned as a caller pause,
        which would inflate min_delay after every agent turn."""
        ep = self._make(min_delay=0.3, alpha=0.5)
        t = 0.0
        # Caller says something
        ep.on_start_of_speech(t)
        t += 0.5
        ep.on_end_of_speech(t)
        # Agent replies for 2 seconds
        ep.on_start_of_agent_speech(t)
        t += 2.0
        ep.on_end_of_agent_speech(t)
        initial = ep.min_delay
        # Caller speaks again right after agent
        ep.on_start_of_speech(t + 0.1)
        t += 0.6
        ep.on_end_of_speech(t)
        # min_delay should NOT have learned the 2-second agent gap
        assert ep.min_delay <= initial + 0.1, (
            f"agent speech gap should not inflate min_delay: {initial} → {ep.min_delay}"
        )

    def test_split_turn_scenario_adapts(self) -> None:
        """Fails if dynamic endpointing doesn't adapt to a multi-sentence caller
        whose 800 ms inter-sentence pauses exceed the low initial min_delay.
        After learning, the min_delay should rise to cover those pauses, preventing
        premature commits that split multi-sentence turns.

        The strategy: start with a LOW min_delay (0.2s) for fast commits. If the
        caller pauses 800 ms between sentences, the EMA raises min_delay toward that,
        so subsequent multi-sentence turns aren't split."""
        ep = self._make(min_delay=0.2, max_delay=3.0, alpha=0.5)
        t = 0.0
        for _ in range(5):
            ep.on_start_of_speech(t)
            t += 0.8  # first sentence
            ep.on_end_of_speech(t)
            t += 0.8  # 800 ms inter-sentence pause
            ep.on_start_of_speech(t)
            t += 0.6  # second sentence
            ep.on_end_of_speech(t)
            t += 2.0  # long pause (agent replies)
            ep.on_start_of_agent_speech(t)
            t += 1.5
            ep.on_end_of_agent_speech(t)
            t += 0.1
        # After learning 800 ms pauses, min_delay should have risen well above 0.2s.
        assert ep.min_delay > 0.4, (
            f"After learning 800 ms pauses, min_delay should exceed 400 ms,"
            f" got {ep.min_delay * 1000:.0f} ms"
        )
