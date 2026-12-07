"""Our local console command owns asyncio, stdin and Ctrl-C; no LiveKit CLI/job.

`run-scripts` runs the scripted audio calls (voice design §7.2) and prints/writes the report.
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal

from receptionist.brain.ports.storage import Speaker
from receptionist.core.models import Resolution
from receptionist.voice.benchmark.composition import RouteChoice, benchmark_targets
from receptionist.voice.composition import (
    VoiceSettings,
    build_console_devices,
    build_voice_call,
    check_worker_schema,
)
from receptionist.voice.harness.composition import RUN_REPORT_DIRECTORY, harness_vendors
from receptionist.voice.harness.report import (
    ScriptResult,
    TurnDetectorChoice,
    build_report,
    render_report,
    write_report,
)
from receptionist.voice.harness.responder_benchmark import (
    render_benchmark,
    run_benchmark,
    write_benchmark_report,
)
from receptionist.voice.harness.runner import run_script
from receptionist.voice.harness.script import CallScript
from receptionist.voice.harness.scripts import SCRIPTS


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog="receptionist-voice")
    commands = result.add_subparsers(dest="command", required=True)
    console = commands.add_parser("console")
    console.add_argument("--number", required=True)
    console.add_argument("--input-device", type=int)
    console.add_argument("--output-device", type=int)
    console.add_argument("--turn-detector", choices=["local", "cloud"], default="local")
    scripts = commands.add_parser("run-scripts")
    scripts.add_argument("--turn-detector", choices=["local", "cloud", "both"], default="local")
    scripts.add_argument("--repeat", type=_positive_int, default=1)
    scripts.add_argument("--script", choices=[script.name for script in SCRIPTS])
    benchmark = commands.add_parser("benchmark-responder")
    benchmark.add_argument("--route", choices=["anthropic", "bedrock", "both"], default="anthropic")
    benchmark.add_argument("--calls", type=_positive_int, default=10)
    benchmark.add_argument("--max-output-tokens", type=_positive_int, default=150)
    benchmark.add_argument("--prompt-repetitions", type=_positive_int, default=1)
    worker = commands.add_parser("worker", help="LiveKit worker for browser voice calls")
    worker.add_argument("--dev", action="store_true", help="LiveKit dev mode (local use)")
    return result


def run_worker(dev: bool) -> int:
    """Hand over to LiveKit's runner (`dev` or `start`), which owns the process from here."""
    from livekit.agents import cli as livekit_cli

    from receptionist.voice.worker import build_server

    settings = VoiceSettings.from_environment()
    asyncio.run(check_worker_schema(settings))  # SchemaMismatch before registering or prewarm
    server = build_server(settings)
    sys.argv = [sys.argv[0], "dev" if dev else "start"]
    livekit_cli.run_app(server)
    return 0


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError(f"value must be >= 1, got {value}")
    return value


def select_scripts(name: str | None) -> tuple[CallScript, ...]:
    if name is None:
        return SCRIPTS
    chosen = tuple(script for script in SCRIPTS if script.name == name)
    if not chosen:
        raise ValueError(f"--script {name!r}: no such script")
    return chosen


def detectors_for(choice: str) -> tuple[TurnDetectorChoice, ...]:
    if choice == "both":
        return ("local", "cloud")
    if choice == "local":
        return ("local",)
    if choice == "cloud":
        return ("cloud",)
    raise ValueError(f"--turn-detector {choice!r}: expected local, cloud or both")


async def run_scripts(
    detectors: Sequence[TurnDetectorChoice], repeat: int, scripts: Sequence[CallScript]
) -> int:
    settings = VoiceSettings.from_environment()
    started_at = datetime.now(UTC).isoformat()
    results: list[ScriptResult] = []
    async with harness_vendors(settings) as vendors:
        for detector in detectors:
            for script in scripts:
                for repeat_index in range(repeat):
                    print(f"running {detector}/{script.name}#{repeat_index} ...", flush=True)
                    try:
                        result = await run_script(
                            script, settings, detector, vendors=vendors, repeat_index=repeat_index
                        )
                    except Exception as error:
                        # The run broke (vendor down, quota): recorded as a failed script,
                        # never as passed, and the remaining scripts still run.
                        result = ScriptResult(
                            script=script.name,
                            turn_detector=detector,
                            repeat_index=repeat_index,
                            checks=(),
                            error=f"{type(error).__name__}: {error}",
                        )
                    print(f"  {'PASS' if result.passed else 'FAIL'}", flush=True)
                    results.append(result)
    report = build_report(results, started_at)
    print(render_report(report), flush=True)
    print(f"report: {write_report(report, RUN_REPORT_DIRECTORY)}", flush=True)
    return 0 if report.passed else 1


async def console(
    number: str,
    input_device: int | None,
    output_device: int | None,
    turn_detector: Literal["local", "cloud"],
) -> int:
    settings = replace(VoiceSettings.from_environment(), turn_detector=turn_detector)
    # Fail before constructing/opening an actor if either device is unavailable.
    devices = await build_console_devices(input_device, output_device)
    loop = asyncio.get_running_loop()
    handler_installed = False
    try:
        if not devices.echo_available:
            print("Echo cancellation is unavailable: headphones are required.", file=sys.stderr)
        call = await build_voice_call(settings, devices.mic, devices.speaker, devices.owner)

        def print_turn(speaker: Speaker, text: str, latency_ms: Mapping[str, int]) -> None:
            timings = ", ".join(f"{stage}={value}" for stage, value in latency_ms.items())
            print(f"{speaker.value}: {text}" + (f" [{timings}]" if timings else ""), flush=True)

        call.actor.observation.on_turn = print_turn
        loop.add_signal_handler(signal.SIGINT, call.hang_up)
        handler_installed = True
        devices.owner.start()
        result = await call.run(number)
        if result.resolution is Resolution.BLOCKED:
            print("(call declined: number is blocked)", flush=True)
        else:
            print(f"(call ended: {result.resolution.value} / {result.ended_by.value})", flush=True)
        return 0
    finally:
        if handler_installed:
            loop.remove_signal_handler(signal.SIGINT)
        await devices.aclose()


async def benchmark_responder(
    route: RouteChoice,
    calls: int,
    max_output_tokens: int,
    prompt_repetitions: int,
) -> int:
    async with benchmark_targets(
        route,
        max_output_tokens=max_output_tokens,
        prompt_repetitions=prompt_repetitions,
    ) as targets:
        report = await run_benchmark(targets, calls)
    path = write_benchmark_report(report, RUN_REPORT_DIRECTORY)
    print(render_benchmark(report), flush=True)
    print(f"report: {path}", flush=True)
    if report.has_errors:
        return 1
    return 0 if any(row.status == "ok" for row in report.results) else 2


def main() -> None:
    args = parser().parse_args()
    try:
        if args.command == "worker":
            result = run_worker(args.dev)
        elif args.command == "benchmark-responder":
            result = asyncio.run(
                benchmark_responder(
                    args.route,
                    args.calls,
                    args.max_output_tokens,
                    args.prompt_repetitions,
                )
            )
        elif args.command == "run-scripts":
            result = asyncio.run(
                run_scripts(
                    detectors_for(args.turn_detector), args.repeat, select_scripts(args.script)
                )
            )
        else:
            result = asyncio.run(
                console(args.number, args.input_device, args.output_device, args.turn_detector)
            )
    except (ValueError, RuntimeError, LookupError) as error:  # LookupError: no owner profile
        print(f"receptionist-voice: {error}", file=sys.stderr)
        raise SystemExit(1) from error
    raise SystemExit(result)
