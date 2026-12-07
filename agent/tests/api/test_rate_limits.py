"""Request limits on paid entry points (Plan 3d Task 5): SlowAPI shared groups with one
aggregate demo key, applied through route dependencies built from one limiter constructed by
the composition root. A refused request does no work; owner answers, hang-up, health, events
and pending cancellation are never limited."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from receptionist.api.app import create_app
from receptionist.api.learning import LearningUnavailable
from receptionist.api.rate_limits import RateGroup, RequestLimits
from receptionist.api.text_calls import TextCallStarted
from receptionist.brain.ports.live import RoomTicket
from receptionist.brain.ports.storage import ReviewAnswer
from receptionist.core.ids import CallId, RuleId
from tests.api.conftest import TEST_WEB_ORIGIN, client_for, deps_with

GENEROUS = {group: "1000/minute" for group in RateGroup}


def limits(**tight: str) -> RequestLimits:
    values: dict[RateGroup, str] = dict(GENEROUS)
    values.update({RateGroup(name): value for name, value in tight.items()})
    return RequestLimits(values)


class CountingTextCalls:
    def __init__(self) -> None:
        self.started = 0
        self.lines = 0
        self.hangups = 0

    async def start(self, raw_number: str) -> TextCallStarted:
        self.started += 1
        return TextCallStarted(CallId("live-1"), True)

    def submit_line(self, call_id: CallId, text: str) -> None:
        self.lines += 1

    def hang_up(self, call_id: CallId) -> None:
        self.hangups += 1

    @property
    def live_call_count(self) -> int:
        return 0


class CountingRooms:
    def __init__(self) -> None:
        self.started = 0

    async def start(self, caller_number: str, permit_id: str | None) -> RoomTicket:
        from datetime import UTC, datetime

        self.started += 1
        return RoomTicket("sim-1", "jwt", "wss://lk", datetime(2026, 11, 17, tzinfo=UTC))


class CountingLearning:
    """Records each paid call, then reports the model unavailable (503)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def apply_answer(self, review_id: str, answer: ReviewAnswer) -> object:
        self.calls.append(f"answer:{answer.choice}")
        raise LearningUnavailable("no model in this test")

    async def propose_from_text(self, instruction: str, origin: CallId | None = None) -> object:
        self.calls.append("rule")
        raise LearningUnavailable("no model in this test")

    async def propose_replacement(self, rule_id: RuleId, instruction: str) -> object:
        self.calls.append(f"edit:{rule_id}")
        raise LearningUnavailable("no model in this test")


def _assert_rate_limited(response: object, group: RateGroup) -> int:
    """The exact refusal: body, and a Retry-After equal to the wait the detail states."""
    assert response.status_code == 429, response.text  # type: ignore[attr-defined]  # httpx.Response
    retry_after = int(response.headers["retry-after"])  # type: ignore[attr-defined]
    assert retry_after >= 1
    assert response.json() == {  # type: ignore[attr-defined]
        "error": "rate_limited",
        "detail": (
            f"too many {group.value} requests on this demo; try again in {retry_after} seconds"
        ),
    }
    return retry_after


async def test_typed_and_voice_starts_share_one_budget() -> None:
    """Fails if typed and voice starts are counted separately (doubling the paid starts), or
    a refused start reaches the registry or signs a room ticket."""
    calls, rooms = CountingTextCalls(), CountingRooms()
    app = create_app(
        deps_with(text_calls=calls, rooms=rooms, rate_limits=limits(call_starts="2/minute"))
    )
    async with client_for(app) as http:
        typed = await http.post("/api/simulator/text-calls", json={"caller_number": "1"})
        voice = await http.post("/api/simulator/voice-calls", json={"caller_number": "1"})
        third = await http.post("/api/simulator/voice-calls", json={"caller_number": "1"})
    assert (typed.status_code, voice.status_code) == (201, 201)
    _assert_rate_limited(third, RateGroup.CALL_STARTS)
    assert (calls.started, rooms.started) == (1, 1)


async def test_rule_parsing_bucket_covers_every_parser_entry_point() -> None:
    """Fails if any paid parser path escapes the shared budget: new rules, edits of different
    rule ids, ordinary and custom review answers, and company alias suggestions."""
    learning = CountingLearning()

    class CountingOrgs:
        suggested = 0

        async def suggest(self, name: str) -> tuple[str, ...]:
            CountingOrgs.suggested += 1
            return ()

        async def confirm_alias(self, org_id: object, alias: str) -> tuple[object, ...]:
            return ()

    app = create_app(
        deps_with(
            learning=learning, orgs=CountingOrgs(), rate_limits=limits(rule_parsing="5/minute")
        )
    )
    async with client_for(app) as http:
        allowed = [
            await http.post("/api/rules", json={"instruction": "block loan calls"}),
            await http.post("/api/rules/r1/edit", json={"instruction": "x"}),
            await http.post("/api/rules/r2/edit", json={"instruction": "y"}),
            await http.post("/api/reviews/rv1/answer", json={"choice": "custom", "free_text": "z"}),
            await http.get("/api/memory/orgs/suggest", params={"name": "HDFC"}),
        ]
        refused = [
            await http.post("/api/reviews/rv2/answer", json={"choice": "no_change"}),
            await http.post("/api/rules/r3/edit", json={"instruction": "w"}),
            await http.get("/api/memory/orgs/suggest", params={"name": "ICICI"}),
        ]
    assert all(r.status_code != 429 for r in allowed), [r.status_code for r in allowed]
    for response in refused:
        _assert_rate_limited(response, RateGroup.RULE_PARSING)
    assert "edit:r3" not in learning.calls and CountingOrgs.suggested == 1


async def test_typed_turn_flood_is_refused_without_reaching_the_call() -> None:
    """Fails if a script can post typed lines (each a paid model turn) without bound."""
    calls = CountingTextCalls()
    app = create_app(deps_with(text_calls=calls, rate_limits=limits(typed_turns="3/minute")))
    async with client_for(app) as http:
        responses = [
            await http.post("/api/simulator/text-calls/live-1/lines", json={"text": "hi"})
            for _ in range(5)
        ]
    assert [r.status_code for r in responses][:3] == [202, 202, 202]
    _assert_rate_limited(responses[3], RateGroup.TYPED_TURNS)
    _assert_rate_limited(responses[4], RateGroup.TYPED_TURNS)
    assert calls.lines == 3


async def test_speech_previews_are_limited() -> None:
    """Fails if name previews (paid TTS) can be requested without bound."""
    app = create_app(deps_with(rate_limits=limits(speech_previews="1/minute")))
    async with client_for(app) as http:
        first = await http.post("/api/speech/preview", json={"text": "Asha"})
        second = await http.post("/api/speech/preview", json={"text": "Asha"})
    assert first.status_code == 503  # no Cartesia key in this test: allowed through
    _assert_rate_limited(second, RateGroup.SPEECH_PREVIEWS)


async def test_contact_work_shares_one_budget_and_a_refused_reset_does_nothing() -> None:
    """Fails if contact import, contact edits and Reset to demo (each can queue paid
    transliteration) aren't one budget, or a refused reset or import still runs."""
    app = create_app(deps_with(rate_limits=limits(contact_work="2/minute")))
    contact = {
        "display_name": "Asha",
        "relationship": None,
        "tags": [],
        "is_vip": False,
        "notes": None,
        "spoken_form_override": None,
    }
    async with client_for(app) as http:
        imported = await http.post(
            "/api/onboarding/contacts", params={"filename": "c.csv"}, content=b"name,phone\n"
        )
        edited = await http.put("/api/memory/contacts/missing", json=contact)
        reset = await http.post("/api/onboarding/reset-demo")  # _NoDemoReset raises if run
        again = await http.post(
            "/api/onboarding/contacts", params={"filename": "c.csv"}, content=b"name,phone\n"
        )
    assert imported.status_code != 429 and edited.status_code != 429
    _assert_rate_limited(reset, RateGroup.CONTACT_WORK)
    _assert_rate_limited(again, RateGroup.CONTACT_WORK)


async def test_owner_controls_hangup_health_events_and_cancel_stay_open_when_exhausted() -> None:
    """Fails if exhausting every paid budget also blocks hanging up, answering the owner's
    ring, health, or cancelling a pending ticket (the demo must stay controllable)."""
    calls = CountingTextCalls()
    exhausted = limits(**{group.value: "1/hour" for group in RateGroup})
    app = create_app(deps_with(text_calls=calls, rate_limits=exhausted))
    async with client_for(app) as http:
        await http.post("/api/simulator/text-calls", json={"caller_number": "1"})
        refused = await http.post("/api/simulator/text-calls", json={"caller_number": "1"})
        hangups = [await http.post("/api/simulator/text-calls/live-1/hangup") for _ in range(3)]
        ring = await http.post("/api/rings/r-missing/answer", json={"accept": True})
        health = [await http.get("/api/health") for _ in range(3)]
        cancels = [await http.post("/api/simulator/voice-calls/p-1/cancel") for _ in range(3)]
    _assert_rate_limited(refused, RateGroup.CALL_STARTS)
    assert [r.status_code for r in hangups] == [202, 202, 202]
    assert ring.status_code != 429
    assert [r.status_code for r in health] == [200, 200, 200]
    assert [r.status_code for r in cancels] == [200, 200, 200]


async def test_rate_limit_refusal_is_readable_cross_origin() -> None:
    """Fails if the browser can't read a 429 (missing CORS headers) or its Retry-After."""
    app = create_app(deps_with(rate_limits=limits(speech_previews="1/minute")))
    async with client_for(app) as http:
        await http.post("/api/speech/preview", json={"text": "a"})
        refused = await http.post(
            "/api/speech/preview", json={"text": "a"}, headers={"Origin": TEST_WEB_ORIGIN}
        )
    assert refused.status_code == 429
    assert refused.headers["access-control-allow-origin"] == TEST_WEB_ORIGIN
    assert "retry-after" in refused.headers["access-control-expose-headers"].casefold()
    assert 1 <= int(refused.headers["retry-after"]) <= 60


def test_malformed_limit_strings_are_refused_by_group() -> None:
    """Fails if a typo in a configured limit silently disables it (SlowAPI only logs bad
    strings), instead of refusing to start and naming the group."""
    values: Mapping[RateGroup, str] = {**GENEROUS, RateGroup.SPEECH_PREVIEWS: "20 per fortnight"}
    with pytest.raises(ValueError, match="speech_previews"):
        RequestLimits(values)
    with pytest.raises(ValueError, match="contact_work"):
        RequestLimits({g: v for g, v in GENEROUS.items() if g is not RateGroup.CONTACT_WORK})


async def test_retry_after_follows_the_exhausted_hour_window() -> None:
    """Fails if Retry-After reports the minute window when the hour budget is the one used up
    (the browser would invite a retry that is refused again)."""
    app = create_app(deps_with(rate_limits=limits(speech_previews="5/minute;2/hour")))
    async with client_for(app) as http:
        for _ in range(2):
            await http.post("/api/speech/preview", json={"text": "a"})
        refused = await http.post("/api/speech/preview", json={"text": "a"})
    assert _assert_rate_limited(refused, RateGroup.SPEECH_PREVIEWS) > 60


async def test_refused_import_queues_no_transliteration() -> None:
    """Fails if a contact import refused by the contact budget still queues paid
    transliteration jobs."""
    from receptionist.adapters.fakes.storage import InMemoryJobQueue

    jobs = InMemoryJobQueue()
    app = create_app(deps_with(jobs=jobs, rate_limits=limits(contact_work="1/minute")))
    csv = b"name,phones\nZorawar Singh,+919990000555\n"
    async with client_for(app) as http:
        first = await http.post(
            "/api/onboarding/contacts", params={"filename": "c.csv"}, content=csv
        )
        queued = await jobs.claim_next()
        refused = await http.post(
            "/api/onboarding/contacts", params={"filename": "d.csv"}, content=csv
        )
    assert first.status_code == 200 and queued is not None
    _assert_rate_limited(refused, RateGroup.CONTACT_WORK)
    assert await jobs.claim_next() is None


def test_slowapi_switched_off_by_its_own_settings_refuses_to_start(monkeypatch) -> None:
    """Fails if `RATELIMIT_ENABLED=false` (read by SlowAPI from the environment or a .env
    file) silently turns every limit into a no-op instead of refusing to start (Task 5
    review I1)."""
    monkeypatch.setenv("RATELIMIT_ENABLED", "false")
    with pytest.raises(ValueError, match="RATELIMIT_"):
        RequestLimits(dict(GENEROUS))
