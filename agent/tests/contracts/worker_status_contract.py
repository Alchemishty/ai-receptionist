"""The real worker-heartbeat read and its API double agree on newest-wins and agent scope."""

from datetime import UTC, datetime, timedelta

from receptionist.brain.ports.read_model import CallReadModel

SEEN_AT = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)


def heartbeats() -> tuple[tuple[str, str, datetime], ...]:
    """(worker id, agent name, last seen)."""
    return (
        ("worker-a", "receptionist", SEEN_AT - timedelta(minutes=5)),
        ("worker-b", "receptionist", SEEN_AT),
        ("worker-c", "other-agent", SEEN_AT + timedelta(minutes=1)),
    )


async def contract_worker_last_seen(reader: CallReadModel) -> None:
    """Fails if health reports an older worker's heartbeat, another agent's, or invents one."""
    assert await reader.worker_last_seen("receptionist") == SEEN_AT
    assert await reader.worker_last_seen("never-ran") is None
