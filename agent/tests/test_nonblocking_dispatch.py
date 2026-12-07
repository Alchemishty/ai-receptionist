"""The event loop never awaits I/O (runtime design §5 rules 1-3, §10), checked on the source.

`dispatch`, every executor command method and every `Timers` implementation must be plain
functions: no `async def`, `await`, `async with` or `async for`. `CallActor.run` may await
only its own queue and `close()`, and everything else it calls must be synchronous.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src" / "receptionist"
_ASYNC_NODES = (ast.AsyncFunctionDef, ast.Await, ast.AsyncWith, ast.AsyncFor)

# (file, class, command methods): every way a command reaches an executor.
COMMAND_METHODS = [
    (
        "voice/observation.py",
        "VoiceObservation",
        (
            "measure",
            "take",
            "on_user_state",
            "on_transcription",
            "caller_turn",
            "on_speech_created",
            "on_metrics",
        ),
    ),
    (
        "voice/observation.py",
        "ObservedActor",
        ("submit", "prepare_reply", "_log_event", "_dispatch", "_put_turn"),
    ),
    ("voice/observation.py", "_ObservedSink", ("put",)),
    ("voice/composition.py", "VoiceCall", ("hang_up",)),
    ("brain/call/actor.py", "CallActor", ("prepare_reply",)),
    (
        "brain/call/speech_supervisor.py",
        "SpeechSupervisor",
        ("prepare", "cancel_prepared", "start", "stop", "stop_all"),
    ),
    ("brain/call/effects.py", "EffectExecutor", ("ring", "cancel", "notify")),
    ("brain/call/write_queue.py", "WriteQueue", ("put", "hold_final", "release_final")),
    ("brain/call/screening_runner.py", "ScreeningRunner", ("run", "cancel", "cancel_all")),
    ("adapters/fakes/call_runtime.py", "FakeTimers", ("start", "cancel", "cancel_all")),
    ("textmode/timers.py", "ManualCallTimers", ("start", "cancel", "cancel_all")),
    (
        "voice/latency.py",
        "VoiceLatency",
        (
            "record_caller_turn",
            "begin_utterance",
            "record_first_audio",
            "record_barge_in",
            "record_playback_stopped",
            "record_llm_call",
            "record_metrics",
            "record_network",
            "take",
        ),
    ),
    ("adapters/asyncio_timers.py", "AsyncioCallTimers", ("start", "cancel", "cancel_all")),
    (
        "voice/event_bridge.py",
        "LiveKitEventBridge",
        (
            "attach",
            "detach",
            "_on_user_state",
            "_on_item_added",
            "on_turn_committed",
            "_on_transcription",
            "_on_transcription_timeout",
            "_on_close",
            "_on_error",
            "hang_up",
        ),
    ),
]


def _tree(relative: str) -> ast.Module:
    return ast.parse((SOURCE / relative).read_text(encoding="utf-8"))


def _class(tree: ast.Module, name: str) -> ast.ClassDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"class {name} not found")


def _method(cls: ast.ClassDef, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    for node in cls.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{cls.name}.{name} not found")


def _async_nodes(node: ast.AST) -> list[str]:
    return [
        f"{type(n).__name__} at line {getattr(n, 'lineno', '?')}"
        for n in ast.walk(node)
        if isinstance(n, _ASYNC_NODES)
    ]


def test_dispatch_module_never_awaits() -> None:
    """Fails if `brain/call/dispatch.py` gains an `async def`, `await`, `async with` or
    `async for`, so a command could hold the call's loop on I/O (§5 rule 3)."""
    found = _async_nodes(_tree("brain/call/dispatch.py"))
    assert found == [], f"dispatch.py awaits: {found}"


@pytest.mark.parametrize(("relative", "class_name", "methods"), COMMAND_METHODS)
def test_dispatch_paths_never_await(
    relative: str, class_name: str, methods: tuple[str, ...]
) -> None:
    """Fails if an executor's command method (or a Timers implementation) awaits anything,
    so dispatching that command could stall the call while an adapter hangs (§5, §10)."""
    cls = _class(_tree(relative), class_name)
    for name in methods:
        method = _method(cls, name)
        found = _async_nodes(method)
        assert found == [], f"{class_name}.{name} awaits: {found}"


def _awaited_target(node: ast.Await) -> str:
    call = node.value
    if not isinstance(call, ast.Call):
        return ast.unparse(call)
    return ast.unparse(call.func)


def test_actor_loop_awaits_only_queue_and_close() -> None:
    """Fails if `CallActor.run` awaits anything but its own queue and `close()`, uses
    `async with` / `async for`, or calls one of its own async functions without awaiting
    it, so the loop could block on I/O or silently drop work (§5 rule 1)."""
    tree = _tree("brain/call/actor.py")
    actor = _class(tree, "CallActor")
    run = _method(actor, "run")
    assert isinstance(run, ast.AsyncFunctionDef)
    awaited = [_awaited_target(n) for n in ast.walk(run) if isinstance(n, ast.Await)]
    assert sorted(set(awaited)) == ["self._queue.get", "self.close"], awaited
    assert not [n for n in ast.walk(run) if isinstance(n, ast.AsyncWith | ast.AsyncFor)]

    async_names = {n.name for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)} - {
        "close"
    }
    called: set[str] = set()
    for node in ast.walk(run):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and ast.unparse(func.value) == "self":
                called.add(func.attr)
            elif isinstance(func, ast.Name):
                called.add(func.id)
    assert called, "run calls nothing: the guard would pass vacuously"
    assert called & async_names == set(), f"run calls async functions {called & async_names}"
