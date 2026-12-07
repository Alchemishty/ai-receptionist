"""LiveKit room tickets: the token must dispatch the agent with the caller number and grant
only its own room."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from livekit import api

from receptionist.adapters.livekit_rooms.rooms import LiveKitCallRooms, UnavailableCallRooms
from receptionist.brain.ports.live import CallRoomsUnavailable

URL, KEY, SECRET = "wss://example.livekit.cloud", "test-key", "test-secret-of-sufficient-length"


async def ticket_claims() -> tuple[api.Claims, str, datetime]:
    rooms = LiveKitCallRooms(URL, KEY, SECRET, token_ttl_seconds=600)
    ticket = await rooms.start("98200 12345", permit_id=None)
    claims = api.TokenVerifier(KEY, SECRET).verify(ticket.participant_token)
    assert ticket.livekit_url == URL
    return claims, ticket.room_name, ticket.expires_at


async def test_token_dispatches_agent_with_caller_number_metadata() -> None:
    """Fails if the room doesn't dispatch the receptionist, or the caller number doesn't reach
    it as typed (the agent normalises; the browser never sets the metadata)."""
    claims, _, _ = await ticket_claims()
    assert claims.room_config is not None
    dispatches = list(claims.room_config.agents)
    assert [d.agent_name for d in dispatches] == ["receptionist"]
    assert json.loads(dispatches[0].metadata) == {"caller_number": "98200 12345"}


async def test_token_grants_only_that_room() -> None:
    """Fails if the browser's token can join other rooms, publish data, administer rooms or
    outlive the configured TTL."""
    claims, room_name, expires_at = await ticket_claims()
    video = claims.video
    assert video is not None
    assert room_name.startswith("sim-") and len(room_name) == len("sim-") + 32
    assert (video.room_join, video.room, video.can_publish, video.can_subscribe) == (
        True,
        room_name,
        True,
        True,
    )
    assert video.can_publish_data is False
    assert not video.room_admin and not video.room_create and not video.room_list
    assert claims.identity.startswith("caller-")
    assert abs(expires_at - (datetime.now(UTC) + timedelta(seconds=600))) < timedelta(seconds=5)


async def test_each_call_gets_its_own_room() -> None:
    """Fails if two browser calls share a room (one caller would hear another's call)."""
    rooms = LiveKitCallRooms(URL, KEY, SECRET)
    first = await rooms.start("1", permit_id=None)
    second = await rooms.start("1", permit_id=None)
    assert first.room_name != second.room_name


def test_blank_configuration_is_refused() -> None:
    """Fails if a blank secret or URL builds rooms that LiveKit will reject later."""
    with pytest.raises(ValueError, match="api_secret"):
        LiveKitCallRooms(URL, KEY, " ")


async def test_unavailable_rooms_name_the_missing_variable() -> None:
    """Fails if an unconfigured API hides which LiveKit variable is missing."""
    with pytest.raises(CallRoomsUnavailable, match="LIVEKIT_API_SECRET"):
        await UnavailableCallRooms("LIVEKIT_API_SECRET").start("98200", permit_id=None)


async def test_permit_rides_in_server_set_dispatch_metadata() -> None:
    """Fails if a voice ticket's capacity permit doesn't reach the worker (it couldn't claim
    the reserved slot), or the metadata gains a permit when guards are off (Plan 3d Task 4)."""
    from receptionist.core.call_admission import PermitId

    rooms = LiveKitCallRooms(URL, KEY, SECRET, token_ttl_seconds=60)
    limited = await rooms.start("98200", permit_id=PermitId("permit-1"))
    claims = api.TokenVerifier(KEY, SECRET).verify(limited.participant_token)
    assert claims.room_config is not None
    assert json.loads(claims.room_config.agents[0].metadata) == {
        "caller_number": "98200",
        "permit_id": "permit-1",
    }
    open_ticket = await rooms.start("98200", permit_id=None)
    claims = api.TokenVerifier(KEY, SECRET).verify(open_ticket.participant_token)
    assert claims.room_config is not None
    assert json.loads(claims.room_config.agents[0].metadata) == {"caller_number": "98200"}
