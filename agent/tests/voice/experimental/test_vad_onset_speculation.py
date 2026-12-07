"""VAD-onset speculation: fire Responder prep at silence onset, not at is_final.

Production waits for a Deepgram is_final (arrives ~370 ms after speech ends)
before calling prepare_reply. This fires at the speaking→listening transition
(VAD silence onset, ~256 ms), gaining ~114 ms of Responder head start.
"""

from tests.voice.experimental.optimizations import VadOnsetSpeculator


class TestVadOnsetSpeculation:
    def _make(self) -> tuple[VadOnsetSpeculator, list[tuple[str, str | None]]]:
        prepared: list[tuple[str, str | None]] = []
        speculator = VadOnsetSpeculator(prepare=lambda text, lang: prepared.append((text, lang)))
        return speculator, prepared

    def test_speculation_fires_at_listening_transition(self) -> None:
        """Fails if speculation doesn't fire when VAD detects silence after speech,
        losing the ~114 ms head start over waiting for is_final."""
        speculator, prepared = self._make()
        speculator.on_final_transcript("Hello this is Rahul", "en")
        speculator.on_user_state_changed("listening")
        assert prepared == [("Hello this is Rahul", "en")]
        assert speculator.speculation_count == 1

    def test_no_speculation_without_text(self) -> None:
        """Fails if speculation fires with empty text, wasting a Responder call."""
        speculator, prepared = self._make()
        speculator.on_user_state_changed("listening")
        assert prepared == []
        assert speculator.speculation_count == 0

    def test_no_speculation_on_speaking_transition(self) -> None:
        """Fails if speculation fires when the caller starts talking (nonsensical)."""
        speculator, prepared = self._make()
        speculator.on_final_transcript("Hello", "en")
        speculator.on_user_state_changed("speaking")
        assert prepared == []

    def test_accumulated_text_joined(self) -> None:
        """Fails if multi-segment turns don't accumulate: speculation must use
        all is_final segments, not just the most recent one."""
        speculator, prepared = self._make()
        speculator.on_final_transcript("Hello", "en")
        speculator.on_final_transcript("this is Rahul", "en")
        speculator.on_user_state_changed("listening")
        assert prepared == [("Hello this is Rahul", "en")]

    def test_language_from_latest_segment(self) -> None:
        """Fails if the speculation language doesn't follow the latest segment's signal."""
        speculator, prepared = self._make()
        speculator.on_final_transcript("Hello", "en")
        speculator.on_final_transcript("नमस्ते", "hi")
        speculator.on_user_state_changed("listening")
        assert prepared == [("Hello नमस्ते", "hi")]

    def test_text_cleared_after_commit(self) -> None:
        """Fails if stale text from a previous turn leaks into the next speculation."""
        speculator, prepared = self._make()
        speculator.on_final_transcript("Hello", "en")
        speculator.on_user_state_changed("listening")
        assert len(prepared) == 1
        speculator.on_turn_committed()
        # New turn: different text
        speculator.on_final_transcript("Goodbye", "en")
        speculator.on_user_state_changed("listening")
        assert prepared == [("Hello", "en"), ("Goodbye", "en")]

    def test_multiple_listening_transitions_refire(self) -> None:
        """Fails if a second VAD pause within the same turn doesn't refire speculation
        with the fuller accumulated text (important for split turns)."""
        speculator, prepared = self._make()
        speculator.on_final_transcript("Hi", "en")
        speculator.on_user_state_changed("listening")
        assert len(prepared) == 1
        # Caller continues speaking, more text arrives
        speculator.on_final_transcript("this is Rahul calling about dinner", "en")
        speculator.on_user_state_changed("listening")
        assert len(prepared) == 2
        assert prepared[1] == ("Hi this is Rahul calling about dinner", "en")

    def test_away_state_does_not_fire(self) -> None:
        """Fails if the 'away' state triggers speculation."""
        speculator, prepared = self._make()
        speculator.on_final_transcript("Hello", "en")
        speculator.on_user_state_changed("away")
        assert prepared == []

    def test_timeline_head_start(self) -> None:
        """Verifies the timeline arithmetic: VAD-onset fires ~114 ms before
        is_final-based speculation in the production pipeline.

        Timeline (production):
          0 ms — speech ends
          256 ms — VAD silence detected, user_state → listening
          370 ms — Deepgram is_final arrives (production speculation fires here)

        VAD-onset fires at 256 ms, saving 370 - 256 = 114 ms.
        This test just documents the expected gain; the real measurement is live.
        """
        vad_silence_ms = 256
        is_final_ms = 370
        head_start_ms = is_final_ms - vad_silence_ms
        assert head_start_ms == 114
