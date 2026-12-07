"""asyncpg errors become the port's typed storage errors (runtime design §7.4)."""

import asyncpg
import pytest

from receptionist.adapters.postgres.errors import translate_storage_error
from receptionist.adapters.postgres.stores import postgres_stores
from receptionist.brain.ports.storage import (
    EntryPoint,
    NewCall,
    PermanentStorageError,
    TransientStorageError,
)
from receptionist.core.ids import CallId
from tests.adapters.postgres.conftest import STORE_POLICY
from tests.contracts.storage_contract import T0, llm_call_record


@pytest.mark.parametrize(
    "error",
    [
        asyncpg.ConnectionDoesNotExistError("connection was closed"),
        asyncpg.ConnectionFailureError("server closed the connection"),
        asyncpg.DeadlockDetectedError("deadlock detected"),
        asyncpg.SerializationError("could not serialize access"),
        asyncpg.TooManyConnectionsError("too many clients"),
        asyncpg.QueryCanceledError("canceling statement due to statement timeout"),
        asyncpg.AdminShutdownError("terminating connection"),
        asyncpg.CannotConnectNowError("the database system is starting up"),
        asyncpg.InterfaceError("connection is closed"),
        ConnectionRefusedError("connection refused"),
        TimeoutError(),
    ],
    ids=lambda e: type(e).__name__,
)
def test_outage_errors_are_transient(error: Exception) -> None:
    """Fails if a lost connection, timeout, deadlock or serialisation failure is treated as
    permanent, so the write queue drops a row it should have retried."""
    translated = translate_storage_error(error, "append_turn")
    assert isinstance(translated, TransientStorageError)
    assert "append_turn" in str(translated) and type(error).__name__ in str(translated)


@pytest.mark.parametrize(
    "error",
    [
        asyncpg.UniqueViolationError("duplicate key value"),
        asyncpg.ForeignKeyViolationError("violates foreign key constraint"),
        asyncpg.CheckViolationError("violates check constraint"),
        asyncpg.NotNullViolationError("null value in column"),
        asyncpg.InvalidTextRepresentationError("invalid input syntax"),
        asyncpg.UndefinedColumnError("column does not exist"),
        asyncpg.exceptions.DataError("invalid input for query argument"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_constraint_and_type_errors_are_permanent(error: Exception) -> None:
    """Fails if a constraint, foreign-key or type violation is retried as if the database
    were down, wasting the attempts and opening the outage breaker for a bad row."""
    translated = translate_storage_error(error, "append_turn")
    assert isinstance(translated, PermanentStorageError)
    assert "append_turn" in str(translated) and type(error).__name__ in str(translated)


def test_client_side_data_error_is_permanent() -> None:
    """Fails if asyncpg's client-side encoding error (an InterfaceError subclass) is retried
    like a closed connection: the same row can never be encoded."""
    from asyncpg.exceptions._base import DataError as ClientDataError

    translated = translate_storage_error(ClientDataError("invalid input"), "append_event")
    assert isinstance(translated, PermanentStorageError)


def test_programming_errors_are_not_translated() -> None:
    """Fails if a bug in our own code (a KeyError, a TypeError) is disguised as a storage
    error and retried or dropped quietly instead of surfacing."""
    assert translate_storage_error(KeyError("x"), "append_turn") is None
    assert translate_storage_error(TypeError("x"), "append_turn") is None


@pytest.mark.db
async def test_postgres_constraint_violation_is_permanent(pg_pool: asyncpg.Pool) -> None:
    """Fails if a constraint violation forced on the real database comes out of the adapter
    as a raw asyncpg error, so `brain` would have to import asyncpg to classify it."""
    calls = postgres_stores(pg_pool, STORE_POLICY).calls
    call_id = CallId("call-a")
    await calls.create(NewCall(call_id, None, "anon", None, "v1", T0, entry_point=EntryPoint.TEXT))
    with pytest.raises(PermanentStorageError, match="CheckViolationError"):
        await calls.append_llm_call(call_id, llm_call_record(result="not-a-result"))


@pytest.mark.db
async def test_postgres_closed_pool_is_transient(pg_pool: asyncpg.Pool) -> None:
    """Fails if losing the database (here: the pool is closed) comes out of the adapter as a
    raw asyncpg error instead of a transient one the write queue retries."""
    calls = postgres_stores(pg_pool, STORE_POLICY).calls
    await pg_pool.close()
    with pytest.raises(TransientStorageError):
        await calls.create(
            NewCall(CallId("call-a"), None, "anon", None, "v1", T0, entry_point=EntryPoint.TEXT)
        )
