"""Standalone local inference uses the pinned SDK model, without a LiveKit job."""

import threading

import pytest

from receptionist.voice import turn_detector


async def test_local_model_owns_executor_without_job_context(monkeypatch, tmp_path):
    """Fails if console inference requires a hidden job or performs CPU inference on the loop."""
    observed = []
    main_thread = threading.get_ident()
    languages = tmp_path / "languages.json"
    languages.write_text('{"en": {"threshold": 0.5}}')
    monkeypatch.setattr(
        "livekit.plugins.turn_detector.base._download_from_hf_hub",
        lambda *args, **kw: str(languages),
    )

    class Runner:
        INFERENCE_METHOD = "local-multilingual"

        def initialize(self):
            observed.append(("initialize", threading.get_ident()))

        def run(self, payload):
            observed.append(("run", threading.get_ident()))
            return payload

    monkeypatch.setattr(turn_detector, "_EUORunnerMultilingual", Runner)
    detector = await turn_detector.LocalTurnDetector.load()
    assert await detector.do_inference("local-multilingual", b"test") == b"test"
    detector.close()
    assert [name for name, _ in observed] == ["initialize", "run"]
    assert observed[0][1] == observed[1][1] != main_thread
    with pytest.raises(RuntimeError, match="local turn detector: executor is closed"):
        await detector.do_inference("local-multilingual", b"test")
