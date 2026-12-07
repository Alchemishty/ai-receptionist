"""Cross-commit turn merging: buffer and merge split turns within a time window.

When multi-sentence caller speech triggers split turns (TTS pauses >
endpointing threshold), consecutive CallerTurnFinals arrive within ~300-500 ms.
The TurnMerger holds a turn for up to merge_window_ms; if another arrives
within that window, they're merged into one logical turn.
"""

from receptionist.core.call.events import CallerTurnFinal
from tests.voice.experimental.optimizations import TurnMerger


class TestTurnMerger:
    def test_single_turn_buffered(self) -> None:
        """Fails if the first turn is emitted immediately instead of being held
        for the merge window — this is the core of the merging strategy."""
        merger = TurnMerger(merge_window_ms=600)
        turn = CallerTurnFinal(1, "Hi, this is Rahul.", None)
        result = merger.submit(turn, now_ms=0)
        assert result is None, "first turn should be buffered, not emitted"

    def test_flush_emits_buffered_turn(self) -> None:
        """Fails if flushing (on hang-up or timeout) loses a buffered turn."""
        merger = TurnMerger(merge_window_ms=600)
        turn = CallerTurnFinal(1, "Please tell Asha to call me.", None)
        merger.submit(turn, now_ms=0)
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.text == "Please tell Asha to call me."

    def test_flush_empty_returns_none(self) -> None:
        """Fails if flushing with nothing buffered returns a ghost turn."""
        merger = TurnMerger()
        assert merger.flush() is None

    def test_turns_within_window_merged(self) -> None:
        """Fails if two turns arriving within the merge window are not combined,
        leaving split-turn misses in the speculation cache."""
        merger = TurnMerger(merge_window_ms=600)
        t1 = CallerTurnFinal(1, "Hi, this is Rahul.", None)
        t2 = CallerTurnFinal(2, "Can you tell Asha I'll be late?", None)
        merger.submit(t1, now_ms=0)
        result = merger.submit(t2, now_ms=400)  # 400 ms < 600 ms window
        assert result is None, "second turn within window should merge, not emit"
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.text == "Hi, this is Rahul. Can you tell Asha I'll be late?"
        assert flushed.turn_index == 1  # keeps the first turn's index
        assert merger.merged_count == 1

    def test_turns_outside_window_separate(self) -> None:
        """Fails if turns arriving after the merge window expires are still merged,
        which would incorrectly combine independent caller turns."""
        merger = TurnMerger(merge_window_ms=600)
        t1 = CallerTurnFinal(1, "Hi, this is Rahul.", None)
        t2 = CallerTurnFinal(2, "Actually, one more thing.", None)
        merger.submit(t1, now_ms=0)
        result = merger.submit(t2, now_ms=1000)  # 1000 ms > 600 ms window
        assert result is not None
        assert result.text == "Hi, this is Rahul."
        assert result.turn_index == 1
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.text == "Actually, one more thing."
        assert merger.merged_count == 0

    def test_three_turns_merged(self) -> None:
        """Fails if merging only handles two-turn splits: some callers produce
        three segments ('Hi.' [pause] 'This is Rahul.' [pause] 'Call me back.')."""
        merger = TurnMerger(merge_window_ms=600)
        t1 = CallerTurnFinal(1, "Hi.", None)
        t2 = CallerTurnFinal(2, "This is Rahul.", None)
        t3 = CallerTurnFinal(3, "Please call me back.", None)
        merger.submit(t1, now_ms=0)
        merger.submit(t2, now_ms=300)
        merger.submit(t3, now_ms=550)
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.text == "Hi. This is Rahul. Please call me back."
        assert merger.merged_count == 2

    def test_language_uses_latest(self) -> None:
        """Fails if the merged turn loses a Hindi language signal from a later segment."""
        merger = TurnMerger(merge_window_ms=600)
        t1 = CallerTurnFinal(1, "Hello", None)
        t2 = CallerTurnFinal(2, "main Rahul bol raha hoon", "hi")
        merger.submit(t1, now_ms=0)
        merger.submit(t2, now_ms=400)
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.language == "hi"

    def test_language_keeps_first_when_second_is_none(self) -> None:
        """Fails if the merger drops a Hindi signal because the second segment is English."""
        merger = TurnMerger(merge_window_ms=600)
        t1 = CallerTurnFinal(1, "नमस्ते", "hi")
        t2 = CallerTurnFinal(2, "I need to speak to the owner", None)
        merger.submit(t1, now_ms=0)
        merger.submit(t2, now_ms=400)
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.language == "hi", "Hindi from first segment should be preserved"

    def test_interleaved_merge_and_separate(self) -> None:
        """Fails if the merger can't handle alternating merged and separate turns
        across a conversation."""
        merger = TurnMerger(merge_window_ms=500)
        # Turn 1: split into two segments
        merger.submit(CallerTurnFinal(1, "Hi.", None), now_ms=0)
        r = merger.submit(CallerTurnFinal(2, "This is Rahul.", None), now_ms=300)
        assert r is None
        # Long pause (agent replies), then turn 2 arrives
        r = merger.submit(CallerTurnFinal(3, "Please pass my message.", None), now_ms=5000)
        assert r is not None
        assert r.text == "Hi. This is Rahul."
        # Flush turn 2
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.text == "Please pass my message."
        assert merger.merged_count == 1

    def test_window_edge_exactly_at_boundary(self) -> None:
        """Fails if turns arriving exactly at the window boundary are wrongly handled."""
        merger = TurnMerger(merge_window_ms=600)
        merger.submit(CallerTurnFinal(1, "First.", None), now_ms=0)
        r = merger.submit(CallerTurnFinal(2, "Second.", None), now_ms=600)
        assert r is None, "exactly at boundary should merge (<=)"
        flushed = merger.flush()
        assert flushed is not None
        assert flushed.text == "First. Second."
