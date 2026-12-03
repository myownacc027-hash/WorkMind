"""Bounded replay of the exact same Qdrant mutation inside a live batch.

Never retry a whole attachment transaction after an uncertain commit.
"""
from __future__ import annotations

import time

import httpx
import structlog
from qdrant_client import models
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from packages.search.read_retry import retry_qdrant_read

logger = structlog.get_logger(__name__)

WRITE_TIMEOUT_SECONDS = 120
RETRY_DELAYS = (2, 5)
_RETRYABLE_TRANSPORT = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
_RETRYABLE_EXCEPTIONS = (ResponseHandlingException, UnexpectedResponse) + _RETRYABLE_TRANSPORT


class QdrantWriteNotConfirmed(RuntimeError):
    """The mutation may have applied; require reconciliation before resuming."""


def _transport_failure(exc: Exception) -> bool:
    cause = exc.source if isinstance(exc, ResponseHandlingException) else exc
    return isinstance(cause, _RETRYABLE_TRANSPORT) or (
        isinstance(cause, UnexpectedResponse) and cause.status_code in (408, 429, 502, 503, 504)
    )


def _completed_update(operation, *, action: str) -> bool:
    status = getattr(operation, "status", None)
    if status == models.UpdateStatus.COMPLETED:
        return True
    # Accepted but not applied. The *identical* mutation may be retried.
    if getattr(status, "value", status) == "wait_timeout":
        return False
    raise QdrantWriteNotConfirmed(f"{action} returned unexpected status: {status!r}")


def _retry_mutation(action, request, *, point_ids) -> bool:
    """Return whether a retry occurred; propagate unknown/permanent errors."""
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            result = request()
        except _RETRYABLE_EXCEPTIONS as exc:
            if not _transport_failure(exc):
                raise
            reason = str(exc)
        else:
            if _completed_update(result, action=action):
                if attempt:
                    logger.info("attachment_qdrant_write_recovered",
                                action=action, attempts=attempt + 1, points=len(point_ids))
                return bool(attempt)
            reason = "wait_timeout"
        logger.warning(
            "attachment_qdrant_write_unconfirmed", action=action,
            attempt=attempt + 1, points=len(point_ids), error=reason,
            first_point_id=str(point_ids[0]),
        )
        if attempt == len(RETRY_DELAYS):
            raise QdrantWriteNotConfirmed(
                f"{action}: no completed response after {attempt + 1} attempts"
            )
        time.sleep(RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")


def verify_payloads(client, *, collection: str, expected: dict[str, dict]) -> None:
    if not expected:
        return
    received = retry_qdrant_read(
        lambda: client.retrieve(
            collection_name=collection, ids=list(expected),
            with_payload=True, with_vectors=False, timeout=WRITE_TIMEOUT_SECONDS,
        ),
        action="verify_written_payloads",
    )
    actual = {str(point.id): point.payload for point in received}
    if set(actual) != set(expected) or any(
        actual[point_id] != payload for point_id, payload in expected.items()
    ):
        raise QdrantWriteNotConfirmed("Qdrant readback does not match written payloads")


def upsert_exact(client, *, collection: str, point_ids, vectors, payloads) -> None:
    # Construct once, including chunk_id from the uncommitted DB transaction.
    # All retries use exactly these IDs, vectors and payloads.
    points = [
        models.PointStruct(id=str(point_id), vector=list(vector), payload=payload)
        for point_id, vector, payload in zip(point_ids, vectors, payloads, strict=True)
    ]
    if not points:
        return
    if len({point.id for point in points}) != len(points):
        raise QdrantWriteNotConfirmed("Duplicate IDs in upsert request")
    retried = _retry_mutation(
        "upsert",
        lambda: client.upsert(
            collection_name=collection, points=points, wait=True,
            ordering=models.WriteOrdering.STRONG,
            timeout=WRITE_TIMEOUT_SECONDS,
        ),
        point_ids=point_ids,
    )
    if retried:
        verify_payloads(
            client, collection=collection,
            expected={str(point.id): point.payload for point in points},
        )


def delete_exact(client, *, collection: str, point_ids) -> None:
    if not point_ids:
        return
    # Reindexing may reuse deleted IDs. Do not retry an uncertain delete:
    # a late copy of that request could otherwise delete newly written points.
    result = client.delete(
        collection_name=collection,
        points_selector=models.PointIdsList(points=[str(point_id) for point_id in point_ids]),
        wait=True, ordering=models.WriteOrdering.STRONG,
        timeout=WRITE_TIMEOUT_SECONDS,
    )
    if not _completed_update(result, action="delete"):
        raise QdrantWriteNotConfirmed("Delete did not complete")
