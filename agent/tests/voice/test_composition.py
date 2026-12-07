"""The production voice root, using a real LiveKit session and offline plugins."""

import asyncio
from dataclasses import replace

import pytest

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.storage import EntryPoint
from receptionist.core.models import EndedBy, Resolution
from receptionist.textmode.composition import Settings
from receptionist.voice.composition import (
    VoicePlugins,
    VoiceSettings,
    build_voice_call,
    deepgram_keyterms,
)
from receptionist.voice.owner_phone import ScriptedOwnerPhone
from receptionist.voice.session_options import EndpointingSettings
from tests.voice.fake_plugins import (
    CallerAudioInput,
    CallerScript,
    CollectingAudioOutput,
    FakeSTT,
    FakeTTS,
    FakeTurnDetector,
    FakeVAD,
)


def settings():
    return VoiceSettings(
        text=Settings.for_tests(),
        vendor_connect_seconds=0.1,
        endpointing=EndpointingSettings(0.05, 0.1),
    )


async def build(monkeypatch, *, tts_mode="ok", owner=None, entry_point=EntryPoint.VOICE_CONSOLE):
    script = CallerScript([])
    model = FakeChatModel(structured={ModelRole.SCREENER: []})
    monkeypatch.setattr("receptionist.textmode.composition.build_model", lambda *_: model)
    plugins = VoicePlugins(
        FakeSTT(script),
        FakeTTS(mode=tts_mode, seconds_per_char=0.001),
        FakeVAD(script),
        FakeTurnDetector(),
    )
    audio_in, audio_out = CallerAudioInput(script), CollectingAudioOutput()
    call = await build_voice_call(
        settings(),
        audio_in,
        audio_out,
        owner or ScriptedOwnerPhone("ignore", 0),
        plugins=plugins,
        entry_point=entry_point,
    )
    return call, plugins, audio_in, audio_out


@pytest.mark.parametrize("key", ["DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY"])
def test_missing_key_names_variable(monkeypatch, key):
    """Fails if absent vendor configuration becomes a late, unnamed live-call failure."""
    for name in ["DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY"]:
        monkeypatch.setenv(name, "test-only")
    monkeypatch.delenv(key)
    with pytest.raises(ValueError, match=key):
        VoiceSettings.from_environment()


async def test_session_closed_when_actor_ends(monkeypatch):
    """Fails if hangup leaks session/actor/directory work or changes the call outcome."""
    call, _, _, output = await build(monkeypatch)
    task = asyncio.create_task(call.run("+919901627703"))
    await asyncio.wait_for(call.ready.wait(), 2)
    closed = []
    call.session.on("close", closed.append)
    call.hang_up()
    result = await asyncio.wait_for(task, 3)
    assert result.ended_by is EndedBy.CALLER_HUNG_UP
    assert call.is_closed
    assert len(closed) == 1
    await output.aclose()


@pytest.mark.parametrize("tts_mode", ["fail", "hang"])
async def test_tts_connect_failure_ends_with_error_path(monkeypatch, tts_mode):
    """Fails if preflight failure starts a live voice, loses the finish/notice, or hangs."""
    call, plugins, _, output = await build(monkeypatch, tts_mode=tts_mode)
    result = await asyncio.wait_for(call.run("+919901627703"), 3)
    assert result.resolution is Resolution.UNRESOLVED
    assert result.ended_by is EndedBy.ERROR
    assert result.had_internal_error
    assert plugins.stt.frames_received == 0
    assert call.is_closed
    bundle = await call.stores.calls.load_for_post_call(result.call_id)
    assert bundle.call.ended_by is EndedBy.ERROR
    from receptionist.core.triage.types import NoticeKind

    assert [notice.kind for notice in await call.stores.notices.list_unseen()] == [NoticeKind.ERROR]
    await output.aclose()


async def test_tts_connect_failure_traces_vendor_message(monkeypatch):
    """Fails if a vendor's startup refusal (e.g. Cartesia 402 out of credits) is traced only as
    its type name, so the call's trace can't say why voice failed."""
    call, _, _, output = await build(monkeypatch, tts_mode="fail")
    await asyncio.wait_for(call.run("+919901627703"), 3)
    tracer = call.background.tracer
    [connect] = tracer.named("voice_vendor_connect")
    [failed] = tracer.named("voice_start_failed")
    expected = "APIConnectionError: FakeTTS.synthesize failed: fail mode"
    assert connect.errors == [f"TTS connect: {expected}"]
    assert failed.errors == [expected]
    await output.aclose()


async def test_blocked_number_never_starts_session(monkeypatch):
    """Fails if blocking reads any input or starts audio vendors instead of a minimal call."""
    from receptionist.core.ids import NumberE164

    call, plugins, audio_input, output = await build(monkeypatch)
    await call.stores.blocks.block(NumberE164("+919990000999"), None)
    await call.directory.refresh_once()
    result = await call.run("+919990000999")
    assert result.resolution is Resolution.BLOCKED
    assert call.session is None
    assert (
        audio_input.frames_sent == plugins.stt.frames_received == plugins.vad.frames_received == 0
    )
    assert plugins.tts.synthesized == []
    bundle = await call.stores.calls.load_for_post_call(result.call_id)
    assert not bundle.call.was_answered
    assert bundle.turns == bundle.decisions == bundle.llm_calls == ()
    assert await call.stores.jobs.claim_next() is not None  # seeded transliteration job
    await output.aclose()


@pytest.mark.parametrize("choice", ["local", "cloud"])
async def test_composition_uses_configured_turn_detector(monkeypatch, choice):
    """Fails if default config or LiveKit auto-selection overrides the chosen detector."""
    from receptionist.voice.composition import build_turn_detector

    sentinel = object()
    built = []

    async def local():
        built.append("local")
        return sentinel

    monkeypatch.setattr("receptionist.voice.composition.LocalTurnDetector.load", local)
    monkeypatch.setattr(
        "receptionist.voice.composition.inference.TurnDetector",
        lambda **kw: (built.append(("cloud", kw)), sentinel)[1],
    )
    assert await build_turn_detector(choice) is sentinel
    assert built == (
        ["local"]
        if choice == "local"
        else [("cloud", {"version": "v1", "http_session": None, "local_fallback": False})]
    )


async def test_ctrl_c_during_ring_ends_call_with_notice(monkeypatch):
    """Fails if the console hangup loses an important interrupted ring's notice."""
    from receptionist.core.call.events import (
        CallerSpeechEnded,
        CallerSpeechStarted,
        CallerTurnFinal,
    )
    from receptionist.core.call.state import Phase
    from receptionist.core.triage.types import NoticeKind
    from tests.brain.test_screener import screened

    call, _, _, output = await build(monkeypatch)
    call.background.chat._structured[ModelRole.SCREENER] = [screened(purpose="personal")]
    call.background.chat._text = [["What is it about?"], ["Please hold."]]
    task = asyncio.create_task(call.run("+919901627703"))
    await asyncio.wait_for(call.ready.wait(), 2)
    call.actor.submit(CallerSpeechStarted())
    call.actor.submit(CallerSpeechEnded())
    call.actor.submit(CallerTurnFinal(1, "Please ask Aditya about our trip", "en"))
    async with asyncio.timeout(2):
        while call.actor.state.phase.phase is not Phase.HOLDING:
            await asyncio.sleep(0.01)
    call.hang_up()  # exactly the callback installed as SIGINT handler by the CLI
    result = await asyncio.wait_for(task, 3)
    assert result.ended_by is EndedBy.CALLER_HUNG_UP
    notices = await call.stores.notices.list_unseen()
    assert any(notice.kind is NoticeKind.MISSED_CALL for notice in notices)
    await output.aclose()


@pytest.mark.parametrize("greeting_only", [False, True])
async def test_stage_timings_and_speculation_are_wired_through_real_session(
    monkeypatch, greeting_only
):
    """Fails if the root drops correlation or actual audio stages. Under screening-first,
    the Responder runs only after screening succeeds, so the SdkDouble must return a valid
    screener response."""
    from typing import cast

    import anthropic

    from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
    from receptionist.brain.llm_schemas import SparseClaimEdits, SparseClaimUpdate
    from receptionist.brain.ports.storage import Speaker
    from receptionist.core.models import PurposeCategory
    from tests.adapters.sdk_double import ParsedResponse, SdkDouble
    from tests.voice.fake_plugins import FinalTranscript, SpeechEnd, SpeechStart

    sdk = SdkDouble()
    sdk.stream_chunks = ["Please leave it with security."]
    sdk.parse_response = ParsedResponse(
        SparseClaimEdits.from_update(
            SparseClaimUpdate(
                purpose=PurposeCategory.DELIVERY,
                purpose_summary="parcel at the gate",
                purpose_confidence=0.9,
                flags=["has_concrete_reason"],
            )
        )
    )

    def model(settings, stores):
        return AnthropicChatModel(
            cast(anthropic.AsyncAnthropic, sdk), settings.models, stores.calls
        )

    monkeypatch.setattr("receptionist.textmode.composition.build_model", model)
    script = CallerScript(
        [
            SpeechStart(0.02),
            SpeechEnd(0.12),
            FinalTranscript(
                0.20, "Hello?" if greeting_only else "I have a parcel at the gate.", "en"
            ),
        ]
    )
    plugins = VoicePlugins(
        FakeSTT(script), FakeTTS(seconds_per_char=0.001), FakeVAD(script), FakeTurnDetector()
    )
    output = CollectingAudioOutput()
    call = await build_voice_call(
        replace(settings(), endpointing=EndpointingSettings(0.3, 0.5)),
        CallerAudioInput(script),
        output,
        ScriptedOwnerPhone("ignore", 0),
        plugins=plugins,
    )
    turns = []
    call.actor.observation.on_turn = lambda *args: turns.append(args)
    task = asyncio.create_task(call.run("+919901627703"))
    async with asyncio.timeout(5):
        while not any(turn[0] is Speaker.AGENT for turn in turns):
            await asyncio.sleep(0.01)
        script.begin()
        while sum(turn[0] is Speaker.AGENT for turn in turns) < 2:
            await asyncio.sleep(0.01)
    call.hang_up()
    result = await asyncio.wait_for(task, 3)
    bundle = await call.stores.calls.load_for_post_call(result.call_id)
    agent_turn = [turn for turn in bundle.turns if turn.speaker is Speaker.AGENT][-1]
    reply = "How can I help?" if greeting_only else "Please leave it with security."
    assert agent_turn.text == f"This is Aaditya's AI assistant, answering for him. {reply}"
    assert agent_turn.turn_index == 1
    assert call.actor._speech.speculative_hits == 0
    expected_stages = {
        "first_audio_ms",
        "vad_end_ms",
        "endpointing_ms",
        "stt_final_ms",
        "tts_first_audio_ms",
        "caller_finished_to_first_audio_ms",
    }
    if greeting_only:
        assert not bundle.llm_calls
    else:
        expected_stages.add("responder_first_token_ms")
        [record] = [row for row in bundle.llm_calls if row.role == "responder"]
        assert agent_turn.latency_ms["responder_first_token_ms"] == record.first_token_ms
    assert set(agent_turn.latency_ms) == expected_stages
    assert call.actor.observation._sdk_speeches
    await output.aclose()


async def test_terminal_answer_connects_real_voice_call(monkeypatch):
    """Fails if the threaded owner answer cannot finish a real session/actor handoff."""
    import io

    from receptionist.core.call.events import (
        CallerSpeechEnded,
        CallerSpeechStarted,
        CallerTurnFinal,
    )
    from receptionist.voice.owner_phone import TerminalOwnerPhone
    from tests.brain.test_screener import screened

    owner = TerminalOwnerPhone(io.StringIO(), io.StringIO("a\n"))
    call, _, _, output = await build(monkeypatch, owner=owner)
    call.background.chat._structured[ModelRole.SCREENER] = [screened(purpose="personal")]
    call.background.chat._text = [["What is it about?"], ["Please hold."], ["Connecting you."]]
    task = asyncio.create_task(call.run("+919901627703"))
    await asyncio.wait_for(call.ready.wait(), 2)
    call.actor.submit(CallerSpeechStarted())
    call.actor.submit(CallerSpeechEnded())
    call.actor.submit(CallerTurnFinal(1, "About our trip", "en"))
    async with asyncio.timeout(2):
        while owner._ringing_id is None:
            await asyncio.sleep(0.01)
    owner.start()
    result = await asyncio.wait_for(task, 3)
    assert result.resolution is Resolution.CONNECTED
    assert result.ended_by is EndedBy.AGENT
    assert call.is_closed
    await owner.aclose()
    await output.aclose()


async def test_plugin_construction_uses_caller_keyterms_and_owned_http(monkeypatch):
    """Fails if vendor construction loses keyterms or requires a hidden job HTTP session."""
    from receptionist.voice.composition import CARTESIA_MODEL, CARTESIA_VOICE_ID, build_plugins
    from tests.core.factories import caller_file

    built = {}

    def construct(kind):
        def constructor(**kwargs):
            built[kind] = kwargs
            return kind

        return constructor

    monkeypatch.setattr("receptionist.voice.composition.deepgram.STT", construct("stt"))
    monkeypatch.setattr("receptionist.voice.composition.cartesia.TTS", construct("tts"))
    monkeypatch.setattr("receptionist.voice.composition.silero.VAD.load", construct("vad"))
    http, detector = object(), object()
    file = replace(caller_file(), keyterms=("Rahul", "Asha"))
    plugins = build_plugins(settings(), file, http, detector)
    assert built == {
        "stt": {
            "model": "nova-3",
            "language": "multi",
            "keyterms": ["Rahul", "Asha"],
            "base_url": "https://api.in.deepgram.com/v1/listen",
            "http_session": http,
        },
        "tts": {
            "model": CARTESIA_MODEL,
            "voice": CARTESIA_VOICE_ID,
            "language": None,
            "http_session": http,
        },
        "vad": {"min_silence_duration": 0.25},
    }
    assert plugins.turn_detection is detector


async def test_deepgram_keyterms_exclude_devanagari_terms(monkeypatch):
    """Fails if a Devanagari keyterm (a contact saved in Hindi script) reaches Deepgram: with
    `language=multi` one such term made Deepgram label plain English finals `hi`, so English
    callers got Hindi replies and a Hindi disclosure (vfix finding 1). Romanised Indian
    names and brands must still be sent."""
    from receptionist.voice.composition import build_plugins
    from tests.core.factories import caller_file

    built = {}

    def stt(**kwargs):
        built.update(kwargs)
        return "stt"

    monkeypatch.setattr("receptionist.voice.composition.deepgram.STT", stt)
    monkeypatch.setattr("receptionist.voice.composition.cartesia.TTS", lambda **_: "tts")
    monkeypatch.setattr("receptionist.voice.composition.silero.VAD.load", lambda **_: "vad")
    terms = ("Aasha Rao", "Rahul Sharma", "अंजलि शर्मा", "Swiggy", "Raahul Mehta")
    build_plugins(settings(), replace(caller_file(), keyterms=terms), object(), object())
    assert built["keyterms"] == ["Aasha Rao", "Rahul Sharma", "Swiggy", "Raahul Mehta"]


def test_deepgram_keyterms_drop_mixed_script_terms() -> None:
    """Fails if a mixed-script keyterm ("Dr. शर्मा") reaches Deepgram: any Devanagari
    character in a term drops the whole term, as one Devanagari term flips English finals to
    `hi` (vfix). Pins the current behaviour; the brain sends a romanised form when it has one
    (vfix review M2)."""
    assert deepgram_keyterms(["Dr. शर्मा", "Dr. Sharma", "Rahul शर्मा Ji"]) == ["Dr. Sharma"]


def test_deepgram_keyterms_bound_total_size_preserving_priority() -> None:
    """Fails if a large directory exceeds the STT request budget or drops the owner
    and saved caller before lower-priority directory hints; terms must never be split."""
    from receptionist.voice.composition import DEEPGRAM_KEYTERM_BUDGET_BYTES

    terms = ["Aditya", "Rahul Sharma", *(f"Contact {i} Longsurname" for i in range(100))]
    bounded = deepgram_keyterms(terms)
    assert bounded[:2] == terms[:2]
    assert len(bounded) < len(terms)
    assert bounded == [term for term in terms if term in bounded]
    assert sum(len(term.encode("utf-8")) + 1 for term in bounded) <= DEEPGRAM_KEYTERM_BUDGET_BYTES


def test_deepgram_keyterm_budget_counts_utf8_and_skips_oversized_terms() -> None:
    """Fails if non-ASCII terms exceed the byte budget, an oversized hint hides later
    usable hints, or a boundary term is truncated into an unrelated name."""
    from receptionist.voice.composition import DEEPGRAM_KEYTERM_BUDGET_BYTES

    assert deepgram_keyterms(["x" * (DEEPGRAM_KEYTERM_BUDGET_BYTES - 1), "y"]) == [
        "x" * (DEEPGRAM_KEYTERM_BUDGET_BYTES - 1)
    ]
    assert deepgram_keyterms(["x" * DEEPGRAM_KEYTERM_BUDGET_BYTES, "Aditya"]) == ["Aditya"]
    assert deepgram_keyterms(["é" * (DEEPGRAM_KEYTERM_BUDGET_BYTES // 2), "Rahul"]) == ["Rahul"]


def test_deepgram_keyterm_budget_omits_blanks_and_counts_filtered_terms_only() -> None:
    """Fails if blank or excluded Devanagari hints consume the STT budget and crowd
    out usable romanised names."""
    assert deepgram_keyterms(["", " ", "अ" * 500, "Rahul Sharma"]) == ["Rahul Sharma"]


async def test_resource_cleanup_continues_after_vendor_close_failure(monkeypatch):
    """Fails if one vendor's cleanup exception leaks every later session/background resource."""
    call, plugins, _, output = await build(monkeypatch)
    closed = []

    async def broken_close():
        raise RuntimeError("STT close failed")

    async def tts_close():
        closed.append("tts")

    original_close = call.directory.close

    async def directory_close():
        closed.append("directory")
        await original_close()

    monkeypatch.setattr(plugins.stt, "aclose", broken_close)
    monkeypatch.setattr(plugins.tts, "aclose", tts_close)
    monkeypatch.setattr(call.directory, "close", directory_close)
    task = asyncio.create_task(call.run("+919901627703"))
    await asyncio.wait_for(call.ready.wait(), 2)
    call.hang_up()
    result = await asyncio.wait_for(task, 3)
    assert result.ended_by is EndedBy.CALLER_HUNG_UP
    assert closed == ["tts", "directory"]
    assert not call.is_closed  # cleanup failure is not presented as complete
    await output.aclose()


async def test_external_task_cancellation_preserves_call_finish(monkeypatch):
    """Fails if cancellation interrupts actor close before its finish and post-call writes."""
    call, _, _, output = await build(monkeypatch)
    task = asyncio.create_task(call.run("+919901627703"))
    await asyncio.wait_for(call.ready.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    bundle = await call.stores.calls.load_for_post_call(call.actor.call_id)
    assert bundle.call.ended_by is EndedBy.CALLER_HUNG_UP
    assert bundle.call.ended_at is not None
    assert call.is_closed
    await output.aclose()


@pytest.mark.parametrize("kind, expected_turn", [("directive", 1), ("hold_reminder", 0)])
async def test_queued_measurement_uses_cause_not_newest_turn(monkeypatch, kind, expected_turn):
    """Fails if newer caller activity relabels queued replies or timers acquire reply latency."""
    from receptionist.adapters.system_clock import SystemClock
    from receptionist.brain.call.actor import CallActor
    from receptionist.core.call.commands import FixedSpeech, Speak
    from receptionist.core.call.events import CallerTurnFinal
    from receptionist.core.call.state import UtteranceIntent, UtteranceKind
    from receptionist.core.directive import Goal
    from receptionist.voice.latency import VoiceLatency

    call, _, _, output = await build(monkeypatch)
    actor = call.actor
    await actor.open("+919990000101")
    actor.observation.latency = VoiceLatency(
        SystemClock(), call.background.tracer, actor.call_id, call.settings.text.timeouts
    )
    original = actor._stamp(CallerTurnFinal(1, "First caller turn", "en"))
    actor._log_event(original)  # instrument the cause, without running a business transition
    actor._state = replace(
        actor.state,
        phase=replace(actor.state.phase, latest_turn_index=2),
        floor=replace(
            actor.state.floor,
            current=UtteranceIntent("queued", UtteranceKind(kind), Goal.LEARN_PURPOSE, False, None),
        ),
    )
    begins = []
    monkeypatch.setattr(
        actor.observation.latency,
        "begin_utterance",
        lambda utterance, turn: begins.append((utterance, turn)),
    )
    # This test isolates the root's observation; it never speaks the synthetic command.
    monkeypatch.setattr(CallActor, "_dispatch", lambda *args: None)
    actor._dispatch(Speak("queued", FixedSpeech("A queued line."), None, original.event_id))
    assert begins == [("queued", expected_turn)]
    await actor.close()
    await call.directory.close()
    await call.background.flush()
    await output.aclose()


@pytest.mark.parametrize("entry_point", [EntryPoint.VOICE_CONSOLE, EntryPoint.SCRIPTED])
async def test_voice_composition_records_its_entry_point(monkeypatch, entry_point):
    """Fails if console/scripted calls are stored as text or lose the selected entry point."""
    call, _, _, output = await build(monkeypatch, entry_point=entry_point)
    task = asyncio.create_task(call.run("+919901627703"))
    await asyncio.wait_for(call.ready.wait(), 2)
    call.hang_up()
    result = await asyncio.wait_for(task, 3)
    bundle = await call.stores.calls.load_for_post_call(result.call_id)
    assert bundle.call.entry_point is entry_point
    await output.aclose()


async def test_no_owner_profile_raises_lookup_error_before_building_background(monkeypatch):
    """Fails if a call before onboarding builds the background (model client, pool) it then
    leaks, or surfaces as anything but LookupError naming the missing profile."""
    from receptionist.voice import composition

    def must_not_build(*args, **kwargs):
        raise AssertionError("the background must not be built without an owner profile")

    monkeypatch.setattr(composition, "build_background", must_not_build)
    unseeded = VoiceSettings(text=Settings(database=None, seed_in_memory=False))
    with pytest.raises(LookupError, match="owner profile"):
        await build_voice_call(
            unseeded,
            CallerAudioInput(CallerScript([])),
            CollectingAudioOutput(),
            ScriptedOwnerPhone("ignore", 0),
        )


@pytest.mark.parametrize("value", ["", "unknown", "KRISP"])
def test_invalid_room_voice_isolation_names_variable(monkeypatch, value):
    """Fails if a misspelled cleanup selection silently starts a differently processed call."""
    for name in ["DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY"]:
        monkeypatch.setenv(name, "test-only")
    monkeypatch.setenv("ROOM_VOICE_ISOLATION", value)
    with pytest.raises(ValueError, match="ROOM_VOICE_ISOLATION"):
        VoiceSettings.from_environment()


@pytest.mark.parametrize("value", ["off", "krisp"])
def test_room_voice_isolation_selection_from_environment(monkeypatch, value):
    """Fails if the opted-in cleanup is ignored, or if a disabled candidate is enabled."""
    for name in ["DEEPGRAM_API_KEY", "CARTESIA_API_KEY", "ANTHROPIC_API_KEY"]:
        monkeypatch.setenv(name, "test-only")
    monkeypatch.setenv("ROOM_VOICE_ISOLATION", value)
    assert VoiceSettings.from_environment().room_voice_isolation == value


def test_room_voice_isolation_default_is_off():
    """Fails if an unaccepted isolation model is activated for existing calls by default."""
    assert settings().room_voice_isolation == "off"
