"""`CallRooms` over LiveKit: one new room per browser voice call, joined with a short-lived
participant token whose room configuration dispatches the receptionist agent (web design
§4.5). The caller number reaches the agent as dispatch metadata set here, never by the
browser."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

from livekit import api

from receptionist.brain.ports.live import CallRoomsUnavailable, RoomTicket
from receptionist.core.call_admission import PermitId

DEFAULT_AGENT_NAME = "receptionist-one-model"
DEFAULT_TOKEN_TTL_SECONDS = 600


class LiveKitCallRooms:
    def __init__(
        self,
        livekit_url: str,
        api_key: str,
        api_secret: str,
        agent_name: str = DEFAULT_AGENT_NAME,
        token_ttl_seconds: int = DEFAULT_TOKEN_TTL_SECONDS,
    ) -> None:
        for name, value in [
            ("livekit_url", livekit_url),
            ("api_key", api_key),
            ("api_secret", api_secret),
            ("agent_name", agent_name),
        ]:
            if not value.strip():
                raise ValueError(f"{name}: required for LiveKit call rooms")
        if token_ttl_seconds <= 0:
            raise ValueError(f"token_ttl_seconds: must be > 0, got {token_ttl_seconds}")
        self._livekit_url = livekit_url
        self._api_key = api_key
        self._api_secret = api_secret
        self._agent_name = agent_name
        self._token_ttl = timedelta(seconds=token_ttl_seconds)

    async def start(self, caller_number: str, permit_id: PermitId | None) -> RoomTicket:
        if not caller_number.strip():
            raise ValueError("caller_number: must not be blank")
        room_name = f"sim-{uuid.uuid4().hex}"
        metadata = {"caller_number": caller_number}
        if permit_id is not None:
            metadata["permit_id"] = permit_id
        dispatch = api.RoomAgentDispatch(agent_name=self._agent_name, metadata=json.dumps(metadata))
        token = (
            api.AccessToken(self._api_key, self._api_secret)
            .with_identity(f"caller-{uuid.uuid4().hex}")
            .with_ttl(self._token_ttl)
            .with_grants(
                api.VideoGrants(
                    room_join=True,
                    room=room_name,
                    can_publish=True,
                    can_subscribe=True,
                    can_publish_data=False,
                )
            )
            .with_room_config(api.RoomConfiguration(agents=[dispatch]))
        )
        return RoomTicket(
            room_name, token.to_jwt(), self._livekit_url, datetime.now(UTC) + self._token_ttl
        )


class UnavailableCallRooms:
    """Stands in when LiveKit isn't configured: the API still serves everything else."""

    def __init__(self, missing_variable: str) -> None:
        self._detail = f"{missing_variable}: required for browser voice calls is not set"

    async def start(self, caller_number: str, permit_id: PermitId | None) -> RoomTicket:
        raise CallRoomsUnavailable(self._detail)
