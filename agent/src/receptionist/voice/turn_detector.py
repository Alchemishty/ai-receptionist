"""Run the pinned multilingual plugin locally without a LiveKit job/process harness.

The plugin's public model defaults to get_job_context(). Its base accepts an executor;
we supply one owned CPU thread and the same pinned plugin runner, never a simulated job.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

from livekit.plugins.turn_detector.base import EOUModelBase
from livekit.plugins.turn_detector.multilingual import _EUORunnerMultilingual


class LocalTurnDetector(EOUModelBase):
    def __init__(self, runner: _EUORunnerMultilingual, executor: ThreadPoolExecutor) -> None:
        self._runner = runner
        self._thread = executor
        self._is_closed = False
        super().__init__(model_type="multilingual", inference_executor=self)

    @classmethod
    async def load(cls) -> LocalTurnDetector:
        thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-turn-detector")
        runner = _EUORunnerMultilingual()
        try:
            await asyncio.get_running_loop().run_in_executor(thread, runner.initialize)
            return cls(runner, thread)
        except BaseException as error:
            thread.shutdown(wait=False, cancel_futures=True)
            if isinstance(error, asyncio.CancelledError):
                raise
            raise RuntimeError(
                "local multilingual turn detector could not load its pinned model files; "
                "from agent/, run uv run python ../deploy/download_models.py"
            ) from error

    def _inference_method(self) -> str:
        return _EUORunnerMultilingual.INFERENCE_METHOD

    async def do_inference(self, method: str, data: bytes) -> bytes | None:
        if self._is_closed:
            raise RuntimeError("local turn detector: executor is closed")
        if method != self._inference_method():
            raise ValueError(f"local turn detector: unknown inference method {method!r}")
        return await asyncio.get_running_loop().run_in_executor(
            self._thread, self._runner.run, data
        )

    def close(self) -> None:
        self._is_closed = True
        self._thread.shutdown(wait=False, cancel_futures=True)
