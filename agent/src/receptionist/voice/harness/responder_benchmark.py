"""Bounded Responder measurements over ChatModel, including the adapter's exact usage rows.

No vendor construction here. A cache request is distinct from a measured cache read.
Warmups and failures never enter successful first-token percentiles.
"""

from __future__ import annotations

import asyncio
import math
import tempfile
from collections.abc import Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from receptionist.brain.ports.models import (
    FIRST_TOKEN_DEADLINE,
    ChatModel,
    ModelFailure,
    ModelUnavailable,
    TextRequest,
)
from receptionist.brain.ports.storage import CallStore, LlmCallRecord
from receptionist.core.config import TimeoutConfig
from receptionist.voice.latency import STAGE_BUDGETS_MS


@dataclass(frozen=True)
class BenchmarkTarget:
    route: str
    model_id: str
    label: str
    model: ChatModel
    records: CallStore
    request: TextRequest
    cache_prefix: bool = True


class BenchmarkSample(BaseModel):
    warmup: bool
    outcome: Literal["ok", "timeout", "unavailable", "error"]
    record: LlmCallRecord
    detail: str = ""


class BenchmarkResult(BaseModel):
    route: str
    model_id: str
    label: str
    cache_requested: bool
    status: Literal["ok", "unavailable", "error"]
    successful_samples: int
    samples: tuple[BenchmarkSample, ...]
    p50_ms: int | None
    p95_ms: int | None
    budget_ms_max: int
    over_budget: bool
    cache_read_samples: int
    cached_p50_ms: int | None
    cached_p95_ms: int | None
    request: TextRequest


class BenchmarkReport(BaseModel):
    calls_requested: int
    results: tuple[BenchmarkResult, ...]
    has_errors: bool


def _percentile(values: Sequence[int], quantile: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * quantile) - 1)]


def summarize(
    route: str,
    model_id: str,
    label: str,
    cache_requested: bool,
    samples: Sequence[BenchmarkSample],
    request: TextRequest,
) -> BenchmarkResult:
    measured = [row for row in samples if not row.warmup and row.outcome == "ok"]
    timings = [
        row.record.first_token_ms for row in measured if row.record.first_token_ms is not None
    ]
    cached = [
        row.record.first_token_ms
        for row in measured
        if row.record.cache_read_tokens > 0 and row.record.first_token_ms is not None
    ]
    status: Literal["ok", "unavailable", "error"] = "ok"
    if any(row.outcome in ("error", "timeout") for row in samples):
        status = "error"
    elif any(row.outcome == "unavailable" for row in samples):
        status = "unavailable"
    budget_ms_max = STAGE_BUDGETS_MS["responder_first_token_ms"][1]
    p95_ms = _percentile(timings, 0.95)
    return BenchmarkResult(
        route=route,
        model_id=model_id,
        label=label,
        cache_requested=cache_requested,
        status=status,
        successful_samples=len(measured),
        samples=tuple(samples),
        p50_ms=_percentile(timings, 0.5),
        p95_ms=p95_ms,
        budget_ms_max=budget_ms_max,
        over_budget=p95_ms is not None and p95_ms > budget_ms_max,
        cache_read_samples=len(cached),
        cached_p50_ms=_percentile(cached, 0.5),
        cached_p95_ms=_percentile(cached, 0.95),
        request=request,
    )


async def _consume(target: BenchmarkTarget, first_token: asyncio.Event) -> None:
    async with aclosing(target.model.stream_text(target.request)) as stream:
        async for chunk in stream:
            if chunk:
                first_token.set()
    if not first_token.is_set():
        raise ValueError(f"{target.label}: Responder returned no text")


async def _call(
    target: BenchmarkTarget,
    timeouts: TimeoutConfig,
) -> tuple[Literal["ok", "timeout", "unavailable", "error"], str]:
    first_token = asyncio.Event()
    consuming = asyncio.create_task(_consume(target, first_token))
    first = asyncio.create_task(first_token.wait())
    try:
        done, _ = await asyncio.wait(
            {consuming, first},
            timeout=timeouts.responder_first_token_deadline_ms / 1000,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            consuming.cancel(FIRST_TOKEN_DEADLINE)
            await asyncio.gather(consuming, return_exceptions=True)
            return "timeout", "Responder first-token deadline exceeded"
        await asyncio.wait_for(consuming, timeout=timeouts.responder_stream_seconds)
        return "ok", ""
    except ModelUnavailable as error:
        return "unavailable", str(error)  # adapter message has only model id/status, no vendor body
    except TimeoutError:
        return "timeout", "Responder stream deadline exceeded"
    except (ModelFailure, ValueError) as error:
        return "error", type(error).__name__
    finally:
        first.cancel()
        if not consuming.done():
            consuming.cancel()
        await asyncio.gather(first, consuming, return_exceptions=True)


async def run_benchmark(
    models: Sequence[BenchmarkTarget],
    calls: int,
    *,
    timeouts: TimeoutConfig | None = None,
) -> BenchmarkReport:
    if calls < 1:
        raise ValueError(f"calls must be positive, got {calls}")
    if not models:
        raise ValueError("models must contain at least one benchmark target")
    limits = timeouts or TimeoutConfig()
    results: list[BenchmarkResult] = []
    for target in models:
        samples: list[BenchmarkSample] = []
        seen: set[str] = set()
        for index in range(calls + 1):
            try:
                outcome, detail = await _call(target, limits)
            finally:
                # Also drain on caller cancellation; no cancelled stream loses its usage row.
                async with asyncio.timeout(limits.write_drain_seconds):
                    await target.model.flush()
            async with asyncio.timeout(limits.write_drain_seconds):
                records = await target.records.unattached_llm_calls(calls + 1)
            fresh = [row for row in records if row.llm_call_id not in seen]
            if len(fresh) != 1:
                raise ValueError(f"{target.label}: expected one LLM record, got {len(fresh)}")
            record = fresh[0]
            seen.add(record.llm_call_id)
            if outcome == "ok" and (record.result != "ok" or record.first_token_ms is None):
                raise ValueError(f"{target.label}: successful stream has invalid timing/record")
            samples.append(
                BenchmarkSample(warmup=index == 0, outcome=outcome, record=record, detail=detail)
            )
            if outcome == "unavailable":
                break
        results.append(
            summarize(
                target.route,
                target.model_id,
                target.label,
                target.cache_prefix,
                samples,
                target.request,
            )
        )
    return BenchmarkReport(
        calls_requested=calls,
        results=tuple(results),
        has_errors=any(row.status == "error" for row in results),
    )


def render_benchmark(report: BenchmarkReport) -> str:
    lines = [
        "Responder first token (ms), budget 300-800; warmup excluded",
        "route/model | cache requested | status | successful/N | "
        "p50/p95 | cache reads | cached p50/p95",
    ]
    for result in report.results:
        lines.append(
            f"  {result.label}: max_output_tokens={result.request.max_output_tokens}, "
            f"prompt_characters={len(result.request.system_prefix)}, "
            f"prompt_version={result.request.prompt_version}"
        )
        timings = f"{result.p50_ms}/{result.p95_ms}" if result.p50_ms is not None else "unmeasured"
        cached = (
            f"{result.cached_p50_ms}/{result.cached_p95_ms}"
            if result.cached_p50_ms is not None
            else "unmeasured"
        )
        lines.append(
            f"{result.route}/{result.model_id} | {result.cache_requested} | {result.status} | "
            f"{result.successful_samples}/{report.calls_requested} | "
            f"{timings}{' OVER' if result.over_budget else ''} | "
            f"{result.cache_read_samples} | {cached}"
        )
        for sample in result.samples:
            if sample.detail:
                lines.append(f"  {sample.outcome}: {sample.detail}")
    return "\n".join(lines)


def write_benchmark_report(report: BenchmarkReport, directory: Path) -> Path:
    """Publish a complete report atomically; a failed write never leaves a final JSON file."""
    serialized = report.model_dump_json(indent=2)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    destination = directory / f"responder-{stamp}.json"
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix=".responder-", suffix=".tmp", delete=False
    ) as temporary:
        temporary_path = Path(temporary.name)
    try:
        temporary_path.write_text(serialized, encoding="utf-8")
        temporary_path.replace(destination)
    finally:
        temporary_path.unlink(missing_ok=True)
    return destination
