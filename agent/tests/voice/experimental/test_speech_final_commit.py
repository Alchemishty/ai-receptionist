"""speech_final early commit: use Deepgram's speech_final as an early turn gate.

Deepgram sends speech_final ~25 ms after silence (configurable). LiveKit converts
it to END_OF_SPEECH but we ignore it. This commits turns ~130 ms before the
endpointing timer would fire (500 ms min_delay - 370 ms is_final arrival).
"""

from tests.voice.experimental.optimizations import SpeechFinalCommitter


class TestSpeechFinalCommitter:
    def test_enough_words_commits(self) -> None:
        """Fails if a transcript with sufficient words doesn't trigger early commit."""
        committer = SpeechFinalCommitter(min_words=2, min_chars=5)
        assert committer.on_speech_final("Hello Rahul")
        assert committer.commit_count == 1

    def test_single_word_no_commit(self) -> None:
        """Fails if a one-word transcript triggers early commit — 'yes' or 'hello'
        alone isn't enough context for a meaningful response."""
        committer = SpeechFinalCommitter(min_words=2)
        assert not committer.on_speech_final("Hello")
        assert committer.commit_count == 0

    def test_short_text_no_commit(self) -> None:
        """Fails if very short text (< min_chars) triggers early commit."""
        committer = SpeechFinalCommitter(min_words=1, min_chars=10)
        assert not committer.on_speech_final("Hi there")
        assert committer.commit_count == 0

    def test_empty_text_no_commit(self) -> None:
        """Fails if empty/whitespace text triggers early commit."""
        committer = SpeechFinalCommitter()
        assert not committer.on_speech_final("")
        assert not committer.on_speech_final("   ")
        assert committer.commit_count == 0

    def test_no_double_commit(self) -> None:
        """Fails if the same turn triggers two early commits (e.g., two speech_final
        events for the same utterance)."""
        committer = SpeechFinalCommitter()
        assert committer.on_speech_final("Hello Rahul, this is a test")
        assert not committer.on_speech_final("Hello Rahul, this is a test")
        assert committer.commit_count == 1

    def test_reset_on_turn_committed(self) -> None:
        """Fails if the committer doesn't reset after the authoritative commit,
        blocking early commits for subsequent turns."""
        committer = SpeechFinalCommitter()
        assert committer.on_speech_final("First turn text here")
        committer.on_turn_committed()
        assert committer.on_speech_final("Second turn text here")
        assert committer.commit_count == 2

    def test_reset_on_speech_started(self) -> None:
        """Fails if the committer stays committed after the caller starts speaking
        again — a new utterance should be eligible for early commit."""
        committer = SpeechFinalCommitter()
        assert committer.on_speech_final("Hello there friend")
        committer.on_speech_started()
        assert committer.on_speech_final("Actually never mind")
        assert committer.commit_count == 2

    def test_hindi_text_commits(self) -> None:
        """Fails if Hindi/Devanagari text isn't handled by the word counter."""
        committer = SpeechFinalCommitter(min_words=2, min_chars=5)
        assert committer.on_speech_final("नमस्ते, मैं Rahul")

    def test_timeline_savings(self) -> None:
        """Documents the expected latency savings from speech_final early commit.

        Timeline (production with fixed endpointing at 500 ms):
          0 ms — speech ends
          25 ms — Deepgram speech_final (END_OF_SPEECH)
          256 ms — VAD silence detected
          370 ms — Deepgram is_final arrives
          756 ms — endpointing timer fires (256 ms VAD + 500 ms min_delay)

        With speech_final early commit, we can prepare at 25 ms instead of 370 ms,
        saving 345 ms of Responder head start. The authoritative commit still waits
        for the endpointing timer, but the response is already being generated.

        Combined with VAD-onset speculation (fires at 256 ms), the pipeline becomes:
          25 ms — speech_final: fire early prepare (speculate)
          256 ms — VAD onset: refire with more text if available
          370 ms — is_final: refire with full text (production behavior)
          756 ms — endpointing timer: authoritative commit (match against speculation)
        """
        speech_final_ms = 25
        is_final_ms = 370
        endpointing_ms = 756
        head_start_over_is_final = is_final_ms - speech_final_ms
        head_start_over_endpointing = endpointing_ms - speech_final_ms
        assert head_start_over_is_final == 345
        assert head_start_over_endpointing == 731
