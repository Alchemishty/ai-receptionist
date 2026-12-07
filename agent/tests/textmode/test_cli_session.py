import io

from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.brain.ports.models import ModelRole
from receptionist.core.models import EndedBy, PurposeCategory, Resolution
from receptionist.textmode.cli import run_scripted
from receptionist.textmode.composition import Settings, build_text_runtime
from tests.brain.test_screener import screened


async def test_cli_delivery_call_resolves() -> None:
    """Fails if a scripted delivery call doesn't end resolved with the instructions spoken."""
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [screened(purpose=PurposeCategory.DELIVERY, org_name="Swiggy")]
        },
        # Screening runs before any Responder reply, so the first text is the instructions.
        text=[["Please leave it with security at Gate 2. Thank you!"]],
    )
    output = io.StringIO()
    text_runtime = await build_text_runtime(Settings.for_tests(), model=model, output=output)
    try:
        outcome = await run_scripted(
            text_runtime,
            "+919990000999",
            ["Hi, Swiggy delivery, where should I leave the order?", "ok"],
            output,
        )
    finally:
        await text_runtime.directory.close()
    assert outcome.resolution is Resolution.DELIVERY_RESOLVED
    assert "Gate 2" in output.getvalue()


async def test_cli_owner_accept_connects() -> None:
    """Fails if the text-mode owner console can't accept a handoff."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened()]},
        text=[["Hi!"], ["Let me check if he's free."]],
    )
    output = io.StringIO()
    text_runtime = await build_text_runtime(Settings.for_tests(), model=model, output=output)
    try:
        outcome = await run_scripted(
            text_runtime,
            "+919901627703",
            ["Hey, it's Rahul. Is Aditya around?", "/owner accept"],
            output,
        )
    finally:
        await text_runtime.directory.close()
    assert outcome.resolution is Resolution.CONNECTED
    assert "ringing" in output.getvalue().lower()


async def test_cli_hangup_ends_call() -> None:
    """Fails if /hangup doesn't end the call."""
    output = io.StringIO()
    text_runtime = await build_text_runtime(
        Settings.for_tests(), model=FakeChatModel(), output=output
    )
    try:
        outcome = await run_scripted(text_runtime, "+919990000999", ["/hangup"], output)
    finally:
        await text_runtime.directory.close()
    assert (outcome.resolution, outcome.ended_by) == (Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP)


async def test_text_runtime_greets_saved_contact_from_snapshot() -> None:
    """Fails if text mode answers before the directory snapshot loads, so a seeded contact
    is greeted as a stranger (the manual smoke test, runtime Task 11 step 4)."""
    output = io.StringIO()
    text_runtime = await build_text_runtime(
        Settings.for_tests(), model=FakeChatModel(), output=output
    )
    try:
        await run_scripted(text_runtime, "+919901627703", ["Hello?", "/hangup"], output)
    finally:
        await text_runtime.directory.close()
    assert "How can I help?" in output.getvalue()


async def test_cli_blocked_number_is_declined_unanswered() -> None:
    """Fails if text mode answers a blocked number (speaking to it) instead of printing that
    the call was declined, or leaves its call without the BLOCKED outcome (spec A6)."""
    from receptionist.core.ids import NumberE164

    output = io.StringIO()
    text_runtime = await build_text_runtime(
        Settings.for_tests(), model=FakeChatModel(), output=output
    )
    try:
        await text_runtime.stores.blocks.block(NumberE164("+919990000999"), None)
        assert await text_runtime.directory.refresh_once()
        outcome = await run_scripted(text_runtime, "+919990000999", ["hello?"], output)
    finally:
        await text_runtime.directory.close()
    assert outcome.resolution is Resolution.BLOCKED
    assert "(call declined: number is blocked)" in output.getvalue()
    assert "Receptionist:" not in output.getvalue()


async def test_cli_interrupt_stops_the_receptionist() -> None:
    """Fails if /interrupt doesn't reach the call as caller speech, so the receptionist keeps
    talking over the caller in text mode."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened()]},
        text=[["Sure, tell me more."]],
        first_token_delay_seconds=0.2,
    )
    output = io.StringIO()
    text_runtime = await build_text_runtime(Settings.for_tests(), model=model, output=output)
    try:
        await run_scripted(
            text_runtime, "+919990000999", ["Hello, who is this?", "/interrupt", "/hangup"], output
        )
    finally:
        await text_runtime.directory.close()
    events = [
        e.kind
        for e in (
            await text_runtime.stores.calls.load_for_post_call(text_runtime.actor.call_id)
        ).events
    ]
    assert events.count("CallerSpeechStarted") == 2 and events.count("CallerSpeechEnded") == 2


async def test_worker_drains_trace_writes_before_exit() -> None:
    """Fails if a one-shot worker exits with LLM-call and span writes still pending (I2)."""
    from receptionist.textmode.cli import run_worker
    from receptionist.textmode.composition import build_background

    class Draining(FakeChatModel):
        flushed = 0

        async def flush(self) -> None:
            Draining.flushed += 1

    background = await build_background(Settings.for_tests(), model=Draining())
    await run_worker(background, once=True)
    assert Draining.flushed == 1


async def test_interactive_end_of_input_hangs_up(monkeypatch) -> None:  # type: ignore[no-untyped-def]  # pytest fixture
    """Fails if the end of the tester's input (Ctrl-D, or a piped script running out) crashes
    the interactive call with EOFError instead of hanging up and ending it normally."""
    from receptionist.textmode import cli

    lines = iter(["Hello?"])

    def scripted_input(prompt: str = "") -> str:
        try:
            return next(lines)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", scripted_input)
    text_runtime = await build_text_runtime(
        Settings.for_tests(), model=FakeChatModel(), output=io.StringIO()
    )
    try:
        outcome = await cli._call(text_runtime, "+919990000999")
    finally:
        await text_runtime.directory.close()
    assert (outcome.resolution, outcome.ended_by) == (Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP)


async def test_post_call_job_scores_and_judges_the_call() -> None:
    """Fails if a finished real call isn't scored by the eval checks and judges after
    post-call (the owner's choice: every call is judged and shown in the trace view)."""
    from receptionist.evals.judges import JUDGE_PROMPTS, JudgeResponse
    from receptionist.textmode.cli import run_worker
    from tests.brain.test_post_call import analysis

    verdict = JudgeResponse(verdict="pass", reasoning="Fine.")
    model = FakeChatModel(
        structured={
            ModelRole.SCREENER: [screened(purpose=PurposeCategory.DELIVERY, org_name="Swiggy")],
            ModelRole.POST_CALL: [analysis()],
            ModelRole.EVAL_JUDGE: [verdict for _ in JUDGE_PROMPTS],
        },
        text=[["Sure, one second."], ["Please leave it with security at Gate 2. Thank you!"]],
    )
    output = io.StringIO()
    text_runtime = await build_text_runtime(Settings.for_tests(), model=model, output=output)
    try:
        outcome = await run_scripted(
            text_runtime, "+919990000999", ["Hi, Swiggy delivery, where do I leave it?"], output
        )
    finally:
        await text_runtime.directory.close()
    await run_worker(text_runtime.background, once=True)
    scores = await text_runtime.stores.eval_scores.for_call(outcome.call_id)
    by_name = {s.check_name: s.verdict.value for s in scores}
    assert by_name["trace_completeness"] == "pass"
    assert by_name["judge_warmth"] == "pass"
