from __future__ import annotations

import hashlib
import math
import time
import uuid
from datetime import UTC, datetime
from itertools import islice
from typing import Callable, Iterable, Iterator, TypeVar

import structlog
from sqlalchemy import delete, select
from qdrant_client import models
from sqlalchemy.orm import Session

from packages.common.config import Settings
from packages.database.models import (
    Attachment,
    DocumentChunk,
    EmailMessage,
    ProcessingJob,
)
from packages.processing.attachments import extract_attachment
from apps.attachment_processor.extraction_policy import (
    extract_for_index,
    local_document_failure as _local_document_failure,
    retry_sharing,
)
from packages.processing.chunking import (
    build_attachment_document,
    chunk_text,
)
from packages.processing.embeddings import EmbeddingServiceUnavailable, embed_texts, embedding_service_status
from packages.search.read_retry import retry_qdrant_read
from apps.attachment_processor.qdrant_writes import (
    WRITE_TIMEOUT_SECONDS,
    delete_exact,
    upsert_exact,
    verify_payloads,
)
from packages.search.indexer import ensure_collection
from packages.search.qdrant import get_qdrant_client
from packages.storage import resolve_attachment_path, sha256_file

logger = structlog.get_logger(__name__)
T = TypeVar("T")


class AttachmentIntegrityError(RuntimeError):
    """Stop: source, queue, or index invariants are not satisfied."""


_TERMINAL_RESULTS = {"unsupported", "protected", "too_large", "empty_no_text", "corrupt", "deferred"}


def _embed_with_recovery(texts, *, settings):
    # The current transaction has not mutated Qdrant. Retry only
    # a confirmed unavailable embedding service, not malformed vectors.
    delays = (15, 45, 120)
    for attempt in range(len(delays) + 1):
        try:
            return embed_texts(texts)
        except EmbeddingServiceUnavailable:
            if attempt == len(delays):
                raise
            delay = delays[attempt]
            logger.warning("attachment_embedding_wait", attempt=attempt + 1, delay_seconds=delay)
            time.sleep(delay)
            health = embedding_service_status(timeout_seconds=10)
            if health.get("status") == "ready" and health.get("model") != settings.embedding_model:
                raise AttachmentIntegrityError("Embedding model changed during retry")


def _assert_no_deferred_points(session, settings, source_ids) -> None:
    if not source_ids:
        return
    client = get_qdrant_client(timeout=630)
    try:
        if not retry_qdrant_read(
            lambda: client.collection_exists(settings.qdrant_collection),
            action="deferred_collection_exists",
        ):
            if session.scalar(select(DocumentChunk.id)
                              .where(DocumentChunk.embedding_status == "indexed").limit(1)) is not None:
                raise AttachmentIntegrityError("Existing collection is missing during deferral")
            return
        query = models.Filter(must=[
            models.FieldCondition(key="source_id",
                                  match=models.MatchAny(any=sorted(map(str, source_ids))))
        ])
        count = retry_qdrant_read(
            lambda: client.count(collection_name=settings.qdrant_collection,
                                 count_filter=query, exact=True, timeout=600).count,
            action="verify_deferred_sources",
        )
        if count != 0:
            raise AttachmentIntegrityError("Deferred source already has Qdrant points")
    finally:
        client.close()


def _validate_vectors(rows, point_ids, vectors) -> None:
    if len(rows) != len(point_ids) or len(rows) != len(vectors):
        raise AttachmentIntegrityError("Chunk/vector/point counts differ")
    if len(set(point_ids)) != len(point_ids):
        raise AttachmentIntegrityError("Duplicate point IDs in attachment batch")
    if vectors:
        dimension = len(vectors[0])
        if dimension <= 0 or any(
            len(vector) != dimension or not all(math.isfinite(v) for v in vector)
            for vector in vectors
        ):
            raise AttachmentIntegrityError("Invalid embedding vectors")


def _batched(
    values: Iterable[T],
    size: int,
) -> Iterator[list[T]]:
    iterator = iter(values)
    while True:
        batch = list(islice(iterator, size))
        if not batch:
            return
        yield batch


def _claim_jobs(
    session: Session,
    *,
    batch_size: int,
) -> list[uuid.UUID]:
    jobs = list(
        session.scalars(
            select(ProcessingJob)
            .where(
                ProcessingJob.status == "pending",
                ProcessingJob.job_type == "index_attachment",
                ProcessingJob.source_type == "attachment",
                ProcessingJob.available_at <= datetime.now(UTC),
            )
            .order_by(ProcessingJob.created_at)
            .with_for_update(skip_locked=True)
            .limit(batch_size)
        )
    )
    now = datetime.now(UTC)
    for job in jobs:
        job.status = "processing"
        job.locked_at = now
        job.attempts += 1
    session.commit()
    return [job.id for job in jobs]


def _payload(
    attachment: Attachment,
    message: EmailMessage,
    chunk: DocumentChunk,
) -> dict:
    occurred_at = message.received_at or message.sent_at
    return {
        "chunk_id": str(chunk.id),
        "source_type": "attachment",
        "source_id": str(attachment.id),
        "source_ref": f"workmind://attachment/{attachment.id}",
        "parent_source_id": str(message.id),
        "parent_source_ref": f"workmind://email/{message.id}",
        "thread_id": (
            str(message.thread_id)
            if message.thread_id
            else None
        ),
        "mailbox_id": str(message.mailbox_id),
        "filename": attachment.filename,
        "mime_type": attachment.mime_type,
        "subject": message.subject,
        "sender_name": message.sender_name,
        "sender_email": message.sender_email,
        "folder_path": message.folder_path,
        "source_date": (
            occurred_at.isoformat()
            if occurred_at
            else None
        ),
        "chunk_index": chunk.chunk_index,
        "text": chunk.text,
        "content_hash": chunk.content_hash,
    }


def attachment_chunks(attachment, message, text: str, settings: Settings):
    occurred_at = message.received_at or message.sent_at
    document = build_attachment_document(
        filename=attachment.filename,
        subject=message.subject,
        sender_name=message.sender_name,
        sender_email=message.sender_email,
        occurred_at=occurred_at.isoformat() if occurred_at else None,
        extracted_text=text,
    )
    return chunk_text(
        document, max_chars=settings.chunk_max_chars,
        overlap_chars=settings.chunk_overlap_chars,
    )


def attachment_point_id(source_id: uuid.UUID, index: int) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"workmind:attachment:{source_id}:{index}")


def _terminal_job(
    job: ProcessingJob,
    attachment: Attachment,
    *,
    status: str,
    error: str | None,
    metadata: dict,
    method: str | None,
) -> None:
    now = datetime.now(UTC)
    attachment.processing_status = status
    attachment.last_error = error
    attachment.metadata_json = metadata
    attachment.extraction_method = method
    attachment.processed_at = now
    attachment.extracted_chars = 0
    attachment.extracted_text_path = None
    attachment.page_count = metadata.get("page_count")
    attachment.sheet_count = metadata.get("sheet_count")
    job.status = "completed"
    job.completed_at = now
    job.last_error = error
    job.locked_at = None


def _process_claimed_batch(
    session: Session,
    *,
    job_ids: list[uuid.UUID],
    settings: Settings,
    recovery_orphans: dict[str, dict] | None = None,
    recovery_prepared: Callable[[dict[str, dict]], None] | None = None,
    recovery_written: Callable[[dict[str, dict]], None] | None = None,
    extractor=None,
) -> dict[str, int]:
    jobs = [
        session.get(ProcessingJob, job_id)
        for job_id in job_ids
    ]
    if any(job is None or job.status != "processing" for job in jobs):
        raise AttachmentIntegrityError("Claimed attachment job is missing or changed")

    if len({job.source_id for job in jobs}) != len(jobs):
        raise AttachmentIntegrityError("Duplicate attachment sources in claimed batch")

    rows: list[DocumentChunk] = []
    row_contexts: list[tuple[Attachment, EmailMessage]] = []
    old_point_ids: list[uuid.UUID] = []
    successful_jobs: list[tuple[ProcessingJob, Attachment]] = []
    attachment_row_counts: dict[uuid.UUID, int] = {}
    failed_jobs = 0
    terminal_without_chunks = 0
    deferred_jobs = 0
    deferred_source_ids = []

    for job in jobs:
        attachment = session.get(Attachment, job.source_id)
        if attachment is None:
            raise AttachmentIntegrityError(f"Attachment row missing: {job.source_id}")

        message = session.get(EmailMessage, attachment.message_id)
        if message is None:
            raise AttachmentIntegrityError(f"Parent email missing: {attachment.id}")

        existing = list(
            session.scalars(
                select(DocumentChunk).where(
                    DocumentChunk.source_type == "attachment",
                    DocumentChunk.source_id == attachment.id,
                )
            )
        )
        if recovery_orphans is not None and existing:
            raise AttachmentIntegrityError("Recovery cannot replace existing DB chunks")
        path = resolve_attachment_path(attachment)
        if path is None or not path.is_file():
            raise AttachmentIntegrityError(f"Archived attachment missing: {attachment.id}")
        if attachment.stored_object is not None and (
            path.stat().st_size != attachment.stored_object.size_bytes
        ):
            raise AttachmentIntegrityError(f"Archived attachment size mismatch: {attachment.id}")
        if recovery_orphans is not None and (
            attachment.stored_object is None
            or sha256_file(path) != attachment.stored_object.sha256
        ):
            raise AttachmentIntegrityError(f"Recovery CAS hash mismatch: {attachment.id}")
        attachment.processing_status = "processing"
        attachment.last_error = None

        result = extract_for_index(
            extractor or extract_attachment, path,
            max_bytes=settings.attachment_max_bytes,
            max_chars=settings.attachment_max_extracted_chars,
            supported_extensions=settings.attachment_supported_extensions,
            filename_hint=attachment.filename,
        )

        if result.status != "extracted":
            if existing or result.status not in _TERMINAL_RESULTS:
                raise AttachmentIntegrityError(
                    f"Cannot safely finalize attachment {attachment.id}: {result.status}"
                )
            if result.status in ("corrupt", "deferred"):
                # A deferred document is a durable non-indexed outcome,
                # not permission to hide a missing or damaged CAS original.
                stored = attachment.stored_object
                if result.status == "deferred" and stored is None:
                    raise AttachmentIntegrityError(f"Deferred document has no verified CAS reference: {attachment.id}")
                if recovery_orphans is None and stored is not None and (
                    retry_sharing(lambda: sha256_file(path), action="verify_rejected_original") != stored.sha256
                ):
                    raise AttachmentIntegrityError(f"Corrupt document CAS hash mismatch: {attachment.id}")
                if result.status == "deferred":
                    deferred_jobs += 1
                    deferred_source_ids.append(attachment.id)
                logger.warning(
                    "attachment_document_deferred" if result.status == "deferred" else "attachment_document_error",
                    job_id=str(job.id),
                    attachment_id=str(attachment.id),
                    parser_error=result.metadata.get("parser_error"),
                    parser_location=result.metadata.get("parser_location"),
                    error=result.error,
                )
            _terminal_job(
                job,
                attachment,
                status=result.status,
                error=result.error,
                metadata=result.metadata,
                method=result.method,
            )
            terminal_without_chunks += 1
            continue

        # No old index is removed until extraction has succeeded.
        old_point_ids.extend(
            chunk.qdrant_point_id for chunk in existing if chunk.qdrant_point_id
        )
        if existing:
            session.execute(
                delete(DocumentChunk).where(
                    DocumentChunk.source_type == "attachment",
                    DocumentChunk.source_id == attachment.id,
                )
            )

        output_path = (
            settings.attachment_text_dir
            / f"{attachment.id}.txt"
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        retry_sharing(
            lambda: output_path.write_text(result.text, encoding="utf-8"),
            action="write_extracted_text",
        )

        chunks = attachment_chunks(attachment, message, result.text, settings)

        attachment.extracted_text_path = str(output_path)
        attachment.extraction_method = result.method
        attachment.extracted_chars = len(result.text)
        attachment.page_count = result.metadata.get("page_count")
        attachment.sheet_count = result.metadata.get("sheet_count")
        attachment.metadata_json = result.metadata
        attachment.last_error = None

        attachment_row_counts[attachment.id] = len(chunks)
        for chunk in chunks:
            chunk_hash = hashlib.sha256(
                chunk.text.encode(
                    "utf-8",
                    errors="replace",
                )
            ).hexdigest()
            row = DocumentChunk(
                source_type="attachment",
                source_id=attachment.id,
                chunk_index=chunk.index,
                text=chunk.text,
                content_hash=chunk_hash,
                qdrant_point_id=attachment_point_id(attachment.id, chunk.index),
                embedding_model=settings.embedding_model,
                embedding_status="processing",
                metadata_json={
                    "filename": attachment.filename,
                    "message_id": str(message.id),
                    "subject": message.subject,
                },
            )
            session.add(row)
            rows.append(row)
            row_contexts.append((attachment, message))

        successful_jobs.append((job, attachment))

    if recovery_orphans is None:
        _assert_no_deferred_points(session, settings, deferred_source_ids)
    session.flush()
    # Compute new payloads before first index mutation.
    point_ids = [
        row.qdrant_point_id
        for row in rows
        if row.qdrant_point_id
    ]
    payloads = [
        _payload(attachment, message, row)
        for (attachment, message), row in zip(
            row_contexts,
            rows,
            strict=True,
        )
    ]
    if recovery_orphans is not None:
        expected = dict(zip(map(str, point_ids), payloads, strict=True))
        for point_id, old in recovery_orphans.items():
            current = expected.get(point_id)
            # Old chunk_id came from an aborted DB transaction; all other
            # identity/content fields must agree with fresh extraction.
            if current is None or any(
                current.get(key) != old.get(key)
                for key in ("source_type", "source_id", "chunk_index", "content_hash", "text")
            ):
                raise AttachmentIntegrityError(
                    f"Recovery point does not match reconstructed source: {point_id}"
                )
        if recovery_prepared is not None:
            recovery_prepared(expected)

    # Complete inference before the first external index mutation.
    vectors: list[list[float]] = []
    for text_batch in _batched([row.text for row in rows], 256):
        vectors.extend(_embed_with_recovery(text_batch, settings=settings))
    _validate_vectors(rows, point_ids, vectors)
    if rows or old_point_ids:
        qdrant = get_qdrant_client(timeout=WRITE_TIMEOUT_SECONDS)
        if not retry_qdrant_read(
            lambda: qdrant.collection_exists(settings.qdrant_collection), action="collection_exists",
        ):
            if old_point_ids or session.scalar(
                select(DocumentChunk.id)
                .where(DocumentChunk.embedding_status == "indexed")
                .limit(1)
            ) is not None:
                raise AttachmentIntegrityError("Existing Qdrant collection is missing")
            if recovery_orphans is not None:
                raise AttachmentIntegrityError("Recovery collection is missing")
            ensure_collection(qdrant, vector_size=len(vectors[0]))
        delete_exact(qdrant, collection=settings.qdrant_collection, point_ids=old_point_ids)

    for start in range(0, len(rows), 512):
        end = start + 512
        upsert_exact(
            qdrant,
            collection=settings.qdrant_collection,
            point_ids=point_ids[start:end],
            vectors=vectors[start:end],
            payloads=payloads[start:end],
        )
        if recovery_orphans is not None:
            verify_payloads(
                qdrant, collection=settings.qdrant_collection,
                expected=dict(zip(map(str, point_ids[start:end]), payloads[start:end], strict=True)),
            )

    now = datetime.now(UTC)
    for row in rows:
        row.embedding_status = "indexed"
    for job, attachment in successful_jobs:
        attachment.processing_status = (
            "indexed"
            if attachment_row_counts.get(attachment.id, 0) > 0
            else "empty_no_text"
        )
        attachment.processed_at = now
        if (
            settings.knowledge_extraction_auto_queue
            and attachment.processing_status == "indexed"
        ):
            from packages.knowledge.extraction import try_enqueue_indexed_source

            try_enqueue_indexed_source(
                session,
                source_type="attachment",
                source_id=attachment.id,
                settings=settings,
                reason="attachment_indexed",
            )
        job.status = "completed"
        job.completed_at = now
        job.last_error = None
        job.locked_at = None

    if recovery_written is not None:
        session.flush()
        recovery_written(dict(zip(map(str, point_ids), payloads, strict=True)))
    session.commit()
    logger.info(
        "attachment_batch_completed",
        jobs=len(jobs),
        indexed=len(successful_jobs),
        terminal=terminal_without_chunks,
        deferred=deferred_jobs,
        failed=failed_jobs,
        chunks=len(rows),
    )
    return {
        "completed": len(jobs) - failed_jobs,
        "failed": failed_jobs,
        "indexed": len(successful_jobs),
        "terminal": terminal_without_chunks,
        "deferred": deferred_jobs,
        "chunks": len(rows),
    }


def run_attachment_batch(
    session_factory,
    *,
    settings: Settings,
    batch_size: int,
    extractor=None,
) -> dict[str, int]:
    run_dir = getattr(settings, "run_dir", None)
    if run_dir is not None and (run_dir / "attachment-recovery-in-progress.json").exists():
        raise AttachmentIntegrityError("Unresolved attachment recovery marker requires review")
    with session_factory() as session:
        unresolved = session.scalar(
            select(ProcessingJob.id)
            .where(
                ProcessingJob.job_type == "index_attachment",
                ProcessingJob.source_type == "attachment",
                ProcessingJob.status.not_in(("pending", "completed")),
            )
            .limit(1)
        )
        if unresolved is not None:
            raise AttachmentIntegrityError(
                f"Unresolved attachment job requires review: {unresolved}"
            )
        job_ids = _claim_jobs(
            session,
            batch_size=batch_size,
        )

    if not job_ids:
        return {
            "claimed": 0,
            "completed": 0,
            "failed": 0,
            "indexed": 0,
            "terminal": 0,
            "deferred": 0,
            "chunks": 0,
        }

    try:
        with session_factory() as session:
            result = _process_claimed_batch(
                session,
                job_ids=job_ids,
                settings=settings,
                extractor=extractor,
            )
        return {
            "claimed": len(job_ids),
            **result,
        }
    except Exception:
        # A Qdrant mutation or PostgreSQL commit may already have taken
        # effect. Never rewrite claims, retry the batch, or continue on
        # an unknown outcome. Claims left in processing block resumption
        # until an operator reconciles the affected IDs and both stores.
        logger.exception(
            "attachment_batch_fatal",
            job_ids=[str(job_id) for job_id in job_ids],
        )
        raise
