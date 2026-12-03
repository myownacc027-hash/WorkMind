"""Bounded retry for read-only Qdrant requests.

Never apply this helper to an upsert, delete, collection creation or
database commit. A successful response is still validated by the caller.
"""
from __future__ import annotations

import time

import httpx
import structlog
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

logger = structlog.get_logger(__name__)
READ_RETRY_DELAYS = (2, 10, 30)
_TRANSPORT = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
_READ_ERRORS = _TRANSPORT + (ResponseHandlingException, UnexpectedResponse)


def is_transient_read_error(exc: Exception) -> bool:
    cause = exc.source if isinstance(exc, ResponseHandlingException) else exc
    if isinstance(cause, _TRANSPORT):
        return True
    return isinstance(cause, UnexpectedResponse) and cause.status_code in (408, 429, 502, 503, 504)


def retry_qdrant_read(operation, *, action: str, on_retry=None):
    for attempt in range(len(READ_RETRY_DELAYS) + 1):
        try:
            return operation()
        except _READ_ERRORS as exc:
            if not is_transient_read_error(exc) or attempt == len(READ_RETRY_DELAYS):
                raise
            delay = READ_RETRY_DELAYS[attempt]
            event = {"action": action, "attempt": attempt + 1,
                     "delay_seconds": delay, "error_type": type(exc).__name__}
            if on_retry is None:
                logger.warning("qdrant_read_retry", **event)
            else:
                on_retry(event)
            time.sleep(delay)
