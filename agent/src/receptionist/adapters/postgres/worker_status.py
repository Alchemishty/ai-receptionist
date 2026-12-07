"""The voice worker's presence row (`worker_status`), read by the API's health check."""

from __future__ import annotations

import asyncpg

from receptionist.adapters.postgres.errors import storage_errors


class PostgresWorkerHeartbeat:
    def __init__(self, pool: asyncpg.Pool, worker_id: str, agent_name: str) -> None:
        if not worker_id.strip() or not agent_name.strip():
            raise ValueError("worker_id and agent_name: required for a worker heartbeat")
        self._pool = pool
        self._worker_id = worker_id
        self._agent_name = agent_name

    async def beat(self) -> None:
        with storage_errors("worker_heartbeat"):
            await self._pool.execute(
                "INSERT INTO worker_status (worker_id, agent_name, last_seen_at)"
                " VALUES ($1, $2, now()) ON CONFLICT (worker_id) DO UPDATE"
                " SET agent_name = EXCLUDED.agent_name, last_seen_at = EXCLUDED.last_seen_at",
                self._worker_id,
                self._agent_name,
            )
