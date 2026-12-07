"""Call capacity through a real voice worker parent and job process (Plan 3d Task 4): the
request hook claims the ticket's slot for the LiveKit job, the job releases it after the room
is deleted, and a replayed token starts no second call. Run with a worker started with
guardrails on, against the same scratch database:

    cd agent && set -a && . ./.env && set +a && \\
        DATABASE_URL=... DEMO_LIMITS_ENABLED=true uv run receptionist-voice worker --dev
    DATABASE_URL=... DEMO_LIMITS_ENABLED=true \\
        uv run pytest -m live tests/voice/live/test_room_capacity_live.py -s

No caller audio is published or stored: the caller joins, waits for the greeting's status,
and leaves.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from livekit import rtc

from receptionist.adapters.livekit_rooms.rooms import LiveKitCallRooms
from receptionist.adapters.postgres.call_admission import PostgresCallAdmission
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.adapters.postgres.read_model import PostgresCallReadModel
from receptionist.core.call_admission import AdmissionConfig, CallTransport, SlotPhase

pytestmark = pytest.mark.live

CALLER_NUMBER = "+919990000101"
TIMEOUT_SECONDS = 60.0
WORKER_ALIVE = timedelta(seconds=45)


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.fail(f"{name}: required for the live capacity test")
    return value


async def _wait(probe, label: str):  # type: ignore[no-untyped-def]  # small polling helper
    async with asyncio.timeout(TIMEOUT_SECONDS):
        while True:
            value = await probe()
            if value:
                return value
            await asyncio.sleep(0.2)
    raise AssertionError(label)


async def _join(ticket_url: str, token: str) -> tuple[rtc.Room, dict[str, str]]:
    room, attributes = rtc.Room(), {}

    def on_attributes(_: object, participant: rtc.Participant) -> None:
        attributes.update(participant.attributes)

    room.on("participant_attributes_changed", on_attributes)
    await room.connect(ticket_url, token)
    return room, attributes


def _agent_attributes(room: rtc.Room, seen: dict[str, str]) -> dict[str, str]:
    """Attributes from change events plus those already set when we looked."""
    merged = dict(seen)
    for participant in room.remote_participants.values():
        merged.update(participant.attributes)
    return merged


async def test_worker_claims_releases_and_refuses_a_replayed_token() -> None:
    """Fails if a real job runs without binding the ticket's slot to its LiveKit job id, keeps
    the slot after the call and room are gone, or a replayed participant token starts a
    second call (L82)."""
    database_url = _required("DATABASE_URL")
    rooms = LiveKitCallRooms(
        _required("LIVEKIT_URL"),
        _required("LIVEKIT_API_KEY"),
        _required("LIVEKIT_API_SECRET"),
        token_ttl_seconds=60,
    )
    pool: asyncpg.Pool = await create_pool(PostgresTarget(database_url))
    try:
        last_seen = await PostgresCallReadModel(pool).worker_last_seen("receptionist")
        if last_seen is None or datetime.now(UTC) - last_seen > WORKER_ALIVE:
            pytest.skip("no live voice worker heartbeat on this DATABASE_URL")
        store = PostgresCallAdmission(pool, AdmissionConfig(2, 60, 30))
        await store.provision()
        permit = await store.reserve(CallTransport.VOICE_ROOM)
        ticket = await rooms.start(CALLER_NUMBER, permit_id=permit.permit_id)
        calls_before = await pool.fetchval("SELECT count(*) FROM calls")

        room, attributes = await _join(ticket.livekit_url, ticket.participant_token)

        async def answered() -> bool:
            return _agent_attributes(room, attributes).get("call_status") == "answered"

        await _wait(answered, "the call was answered")
        (slot,) = [s for s in await store.slots() if s.slot_number == permit.slot_number]
        print(f"claimed slot={slot}")
        assert slot.phase is SlotPhase.ACTIVE
        assert slot.owner_id is not None and slot.owner_id.startswith("AJ_")
        call_id = _agent_attributes(room, attributes)["call_id"]
        await room.disconnect()

        async def released() -> bool:
            views = [s for s in await store.slots() if s.slot_number == permit.slot_number]
            ended = await pool.fetchval("SELECT ended_at FROM calls WHERE call_id = $1", call_id)
            return ended is not None and views[0].phase is SlotPhase.FREE

        await _wait(released, "the slot was released after the call and room ended")
        print("released after hang-up")

        replay, replay_attributes = await _join(ticket.livekit_url, ticket.participant_token)
        # Either LiveKit dispatches no job for the re-created room (observed on LiveKit Cloud,
        # 2026-11-17), or the job finds it owns no slot and closes the room ("failed"). Both
        # must start no second call and leave both slots free.
        await asyncio.sleep(20)
        status = _agent_attributes(replay, replay_attributes).get("call_status")
        print(f"replay outcome call_status={status!r} state={replay.connection_state}")
        await replay.disconnect()
        assert status in (None, "failed")
        assert await pool.fetchval("SELECT count(*) FROM calls") == calls_before + 1
        assert [s.phase for s in await store.slots()].count(SlotPhase.FREE) == 2
    finally:
        await pool.close()
