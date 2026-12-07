"""Live Responder measurements, separate from offline checks and the audio suite."""

import pytest

from receptionist.voice.benchmark.composition import benchmark_targets
from receptionist.voice.harness.responder_benchmark import render_benchmark, run_benchmark

pytestmark = pytest.mark.live


async def test_responder_benchmark_live():
    """Fails if supported targets cannot complete/log a real request; reports budget overruns.

    Missing keys fail by name and are recorded as blocked in the ledger. Inaccessible
    account models are unavailable, not failed code. The full calls10 report is the CLI run.
    """
    async with benchmark_targets("both") as targets:
        report = await run_benchmark(targets, calls=1)
    print(render_benchmark(report))
    assert not report.has_errors
    assert any(row.status == "ok" for row in report.results)
