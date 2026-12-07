"""Translate asyncpg errors into the storage port's typed errors (runtime design §7.4).

`brain` never imports asyncpg; it sees only `TransientStorageError` (ask again) and
`PermanentStorageError` (asking again can't help). Errors from our own code pass through.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import asyncpg
from asyncpg.exceptions._base import DataError as ClientDataError

from receptionist.brain.ports.storage import (
    PermanentStorageError,
    StorageError,
    TransientStorageError,
)

# SQLSTATE classes 08 (connection), 40 (transaction rollback: deadlock, serialisation),
# 53 (insufficient resources) and 57 (operator intervention: shutdown, statement timeout).
_TRANSIENT_SERVER_ERRORS: tuple[type[asyncpg.PostgresError], ...] = (
    asyncpg.PostgresConnectionError,
    asyncpg.TransactionRollbackError,
    asyncpg.InsufficientResourcesError,
    asyncpg.OperatorInterventionError,
)


def translate_storage_error(error: BaseException, operation: str) -> StorageError | None:
    """The typed error for a driver failure in `operation`, or None if it isn't one."""
    description = f"{operation} failed: {type(error).__name__}: {error}"
    if isinstance(error, _TRANSIENT_SERVER_ERRORS):
        return TransientStorageError(description)
    if isinstance(error, asyncpg.PostgresError | ClientDataError):
        return PermanentStorageError(description)
    if isinstance(error, asyncpg.InterfaceError | OSError):
        # Closed connection or pool, refused or reset socket, or a driver timeout.
        return TransientStorageError(description)
    return None


@contextmanager
def storage_errors(operation: str) -> Iterator[None]:
    """Re-raise driver errors inside the block as the port's typed errors."""
    try:
        yield
    except Exception as error:
        translated = translate_storage_error(error, operation)
        if translated is None:
            raise
        raise translated from error
