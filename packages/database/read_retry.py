"""Retry idempotent read-only queries with a fresh session per attempt.

The operation must create and close its own session. This helper must
never wrap a transaction that writes, a claim, a flush, or a commit.
"""
from __future__ import annotations

import time

import structlog
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, TimeoutError

logger = structlog.get_logger(__name__)
READ_DELAYS = (2, 10, 30)


def retry_database_read(operation, *, action: str, on_retry=None):
    for attempt in range(len(READ_DELAYS) + 1):
        try:
            return operation()
        except (DBAPIError, TimeoutError) as exc:
            transient = isinstance(exc, (OperationalError, InterfaceError, TimeoutError)) or (
                isinstance(exc, DBAPIError) and exc.connection_invalidated
            )
            if not transient or attempt == len(READ_DELAYS):
                raise
            delay = READ_DELAYS[attempt]
            event = {"action": action, "attempt": attempt + 1, "delay_seconds": delay,
                     "error_type": type(exc).__name__}
            if on_retry is None:
                logger.warning("database_read_retry", **event)
            else:
                on_retry(event)
            time.sleep(delay)
