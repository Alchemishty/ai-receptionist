"""Voice console validation and local I/O fail before answering a call."""

import pytest

from receptionist.voice.cli import parser
from receptionist.voice.local_audio import AudioDeviceError, MicInput


def test_console_argument_contract():
    """Fails if the console command loses caller/device/detector configuration."""
    args = parser().parse_args(
        [
            "console",
            "--number",
            "+919990000101",
            "--input-device",
            "9",
            "--output-device",
            "7",
            "--turn-detector",
            "cloud",
        ]
    )
    assert (args.number, args.input_device, args.output_device, args.turn_detector) == (
        "+919990000101",
        9,
        7,
        "cloud",
    )


def test_console_fails_loudly_without_input_device(monkeypatch):
    """Fails if an absent mic can be constructed and later answer a silent call."""

    def unavailable(**kwargs):
        raise RuntimeError("OS reports no microphone")

    monkeypatch.setattr("receptionist.voice.local_audio.sd.check_input_settings", unavailable)
    with pytest.raises(AudioDeviceError, match=r"input device 999.*OS reports no microphone"):
        MicInput(999)


async def test_terminal_owner_accept_connects():
    """Fails if a stdin reader submits on its own thread or loses the current ring id."""
    import asyncio
    import io

    from receptionist.core.call.commands import HandoffCard
    from receptionist.core.call.events import OwnerAnswered
    from receptionist.core.ids import CallId
    from receptionist.voice.owner_phone import TerminalOwnerPhone

    loop = asyncio.get_running_loop()
    events = []
    owner = TerminalOwnerPhone(io.StringIO(), io.StringIO("a\n"))
    owner.bind(lambda event: events.append((asyncio.get_running_loop(), event)))
    await owner.ring(
        CallId("call"), "ring-1", 1, HandoffCard("Rahul", None, "number_match", "trip", ())
    )
    owner.start()
    async with asyncio.timeout(1):
        while not events:
            await asyncio.sleep(0.01)
    await owner.aclose()
    assert events == [(loop, OwnerAnswered("ring-1"))]


def test_console_checks_devices_before_building_actor(monkeypatch):
    """Fails if a broken device can open a live call before local audio validation."""
    import asyncio

    from receptionist.voice import cli

    calls = []
    monkeypatch.setattr(
        cli.VoiceSettings,
        "from_environment",
        lambda: cli.VoiceSettings(
            text=__import__(
                "receptionist.textmode.composition", fromlist=["Settings"]
            ).Settings.for_tests()
        ),
    )
    monkeypatch.setattr(cli, "build_voice_call", lambda *args: calls.append(args))

    def unavailable(*args):
        raise AudioDeviceError("input device 9: OS device missing")

    async def device_failure(*args):
        unavailable()

    monkeypatch.setattr(cli, "build_console_devices", device_failure)
    with pytest.raises(AudioDeviceError, match="input device 9"):
        asyncio.run(cli.console("+919990000101", 9, None, "local"))
    assert calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("vendor_connect_seconds", 0),
        ("vendor_connect_seconds", float("nan")),
        ("vad_min_silence_seconds", -1),
        ("cartesia_voice_id", " "),
        ("turn_detector", "auto"),
    ],
)
def test_voice_configuration_rejects_bad_named_inputs(field, value):
    """Fails if malformed voice settings silently create a different or unbounded pipeline."""
    from receptionist.textmode.composition import Settings
    from receptionist.voice.composition import VoiceSettings

    with pytest.raises(ValueError, match=field):
        VoiceSettings(text=Settings.for_tests(), **{field: value})


async def test_console_ctrl_c_uses_normal_hangup_and_removes_handler(monkeypatch, capsys):
    """Fails if the CLI cancels the actor task or leaves its SIGINT/stdin resources installed."""
    import asyncio
    from types import SimpleNamespace

    from receptionist.core.models import EndedBy, Resolution
    from receptionist.textmode.composition import Settings
    from receptionist.voice import cli

    calls, handlers = [], []
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb: handlers.append((sig, cb)))
    monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: calls.append(("remove", sig)))

    class Device:
        def __init__(self, *args):
            pass

        async def aclose(self):
            calls.append("device closed")

    class Owner(Device):
        def start(self):
            calls.append("stdin started")

    class Call:
        actor = SimpleNamespace(observation=SimpleNamespace(on_turn=None))

        def hang_up(self):
            calls.append("hangup")

        async def run(self, number):
            handlers[0][1]()
            return SimpleNamespace(
                resolution=Resolution.UNRESOLVED, ended_by=EndedBy.CALLER_HUNG_UP
            )

    async def build(*args):
        return Call()

    monkeypatch.setattr(
        cli.VoiceSettings, "from_environment", lambda: cli.VoiceSettings(text=Settings.for_tests())
    )
    from receptionist.voice.composition import ConsoleDevices

    async def devices(*args):
        return ConsoleDevices(Device(), Device(), Owner(), False)

    monkeypatch.setattr(cli, "build_console_devices", devices)
    monkeypatch.setattr(cli, "build_voice_call", build)
    assert await cli.console("+919990000101", None, None, "local") == 0
    assert calls[0:2] == ["stdin started", "hangup"]
    assert calls[-3:] == ["device closed"] * 3
    assert "headphones are required" in capsys.readouterr().err


async def test_console_factory_closes_mic_if_speaker_cannot_open(monkeypatch):
    """Fails if validating the second device leaks a live microphone handle."""
    from receptionist.voice import composition

    closed = []

    class Mic:
        def __init__(self, device):
            assert device == 3

        async def aclose(self):
            closed.append("mic")

    def missing(device):
        raise AudioDeviceError(f"output device {device}: OS speaker missing")

    monkeypatch.setattr(composition, "MicInput", Mic)
    monkeypatch.setattr(composition, "SpeakerOutput", missing)
    with pytest.raises(AudioDeviceError, match="output device 4"):
        await composition.build_console_devices(3, 4)
    assert closed == ["mic"]


def test_run_scripts_argument_contract():
    """Fails if run-scripts loses its documented flags, accepts a repeat count below one, or
    accepts an unknown script name instead of failing naming it."""
    from receptionist.voice.cli import detectors_for

    args = parser().parse_args(
        ["run-scripts", "--turn-detector", "both", "--repeat", "2", "--script", "blocked_number"]
    )
    assert (args.command, args.turn_detector, args.repeat, args.script) == (
        "run-scripts",
        "both",
        2,
        "blocked_number",
    )
    defaults = parser().parse_args(["run-scripts"])
    assert (defaults.turn_detector, defaults.repeat, defaults.script) == ("local", 1, None)
    assert detectors_for("both") == ("local", "cloud")
    from receptionist.voice.cli import select_scripts

    with pytest.raises(ValueError, match="no_such_script"):
        select_scripts("no_such_script")
    for bad in (["--repeat", "0"], ["--script", "no_such_script"], ["--turn-detector", "x"]):
        with pytest.raises(SystemExit):
            parser().parse_args(["run-scripts", *bad])


async def test_run_scripts_reports_failures_and_broken_runs(monkeypatch, tmp_path, capsys):
    """Fails if a script whose run raised is dropped or counted as passed, if the remaining
    scripts stop running, or if the JSON report is not written / the exit code hides it."""
    import json
    from contextlib import asynccontextmanager

    from receptionist.voice import cli
    from receptionist.voice.harness.checks import CheckResult
    from receptionist.voice.harness.report import ScriptResult

    @asynccontextmanager
    async def vendors(settings):
        yield object()

    ran = []

    async def run_script(script, settings, detector, *, vendors, repeat_index):
        ran.append((detector, script.name, repeat_index))
        if script.name == "delivery_hinglish":
            raise ConnectionError("vendor down")
        stages = {"caller_finished_to_first_audio_ms": 900}
        from receptionist.voice.harness.checks import TurnStages

        return ScriptResult(
            script=script.name,
            turn_detector=detector,
            repeat_index=repeat_index,
            checks=(CheckResult(name="expectation", passed=True, detail="ok"),),
            turns=(TurnStages(turn_index=1, stages=stages, had_filler=False, is_first_reply=True),),
        )

    monkeypatch.setattr(cli.VoiceSettings, "from_environment", classmethod(lambda cls: None))
    monkeypatch.setattr(cli, "harness_vendors", vendors)
    monkeypatch.setattr(cli, "run_script", run_script)
    monkeypatch.setattr(cli, "RUN_REPORT_DIRECTORY", tmp_path)
    scripts = cli.select_scripts(None)[:2]
    assert await cli.run_scripts(("local", "cloud"), 1, scripts) == 1
    assert ran == [
        ("local", "saved_contact_message_en", 0),
        ("local", "delivery_hinglish", 0),
        ("cloud", "saved_contact_message_en", 0),
        ("cloud", "delivery_hinglish", 0),
    ]
    [written] = list(tmp_path.iterdir())
    report = json.loads(written.read_text())
    assert report["passed"] is False
    broken = [s for s in report["scripts"] if s["script"] == "delivery_hinglish"]
    assert [s["error"] for s in broken] == ["ConnectionError: vendor down"] * 2
    assert all(s["passed"] is False for s in broken)
    printed = capsys.readouterr().out
    assert "RUN FAILED" in printed and f"report: {written}" in printed


def test_benchmark_cli_contract():
    """Fails if the benchmark loses route/count controls or experimental settings aren't
    explicit."""
    args = parser().parse_args(["benchmark-responder", "--route", "both", "--calls", "10"])
    assert (args.route, args.calls, args.max_output_tokens, args.prompt_repetitions) == (
        "both",
        10,
        150,
        1,
    )
    with pytest.raises(SystemExit):
        parser().parse_args(["benchmark-responder", "--calls", "0"])


@pytest.mark.parametrize(("flags", "mode"), [(["--dev"], "dev"), ([], "start")])
def test_worker_command_hands_the_built_server_to_livekit(monkeypatch, flags, mode):
    """Fails if `receptionist-voice worker` doesn't build the worker from the environment, or
    starts LiveKit in the wrong mode (dev for local use, start otherwise)."""
    import sys

    from receptionist.voice import cli, worker

    server = object()
    built: list[object] = []
    ran: list[tuple[object, list[str]]] = []
    monkeypatch.setattr(cli.VoiceSettings, "from_environment", classmethod(lambda cls: "settings"))

    async def check_worker_schema(settings):
        built.append(("schema checked", settings))

    monkeypatch.setattr(cli, "check_worker_schema", check_worker_schema)

    def build_server(settings):
        built.append(settings)
        return server

    monkeypatch.setattr(worker, "build_server", build_server)
    monkeypatch.setattr(
        "livekit.agents.cli.run_app", lambda served: ran.append((served, list(sys.argv[1:])))
    )
    monkeypatch.setattr(sys, "argv", ["receptionist-voice", "worker", *flags])
    assert cli.parser().parse_args(["worker", *flags]).dev is (mode == "dev")
    assert cli.run_worker(mode == "dev") == 0
    assert built == [("schema checked", "settings"), "settings"]  # checked before registering
    assert ran == [(server, [mode])]


def test_console_without_owner_profile_exits_with_message(monkeypatch, capsys):
    """Fails if the console before onboarding crashes with a traceback instead of the CLI's
    one-line error naming the missing profile."""
    import sys

    from receptionist.voice import cli

    async def no_profile(*args, **kwargs):
        raise LookupError("no owner profile saved; complete onboarding or run receptionist-seed")

    monkeypatch.setattr(cli, "console", no_profile)
    monkeypatch.setattr(sys, "argv", ["receptionist-voice", "console", "--number", "+919990000101"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 1
    assert "receptionist-voice: no owner profile saved" in capsys.readouterr().err
