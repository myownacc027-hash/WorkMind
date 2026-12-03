"""Reconcile a specifically identified aborted first-index attachment batch.

Dry run is the default. Apply only during exclusive maintenance, after
checking the failure log, a verified backup and all active writers.
No collection reset, deletion, automatic requeue or reindex of old chunks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import uuid
from datetime import UTC, datetime

from qdrant_client import models
from sqlalchemy import func, select

from apps.attachment_processor.worker import (
    AttachmentIntegrityError,
    _process_claimed_batch,
    attachment_chunks,
    attachment_point_id,
)
from packages.common.config import get_settings
from packages.common.logging import configure_logging
from packages.database.models import Attachment, DocumentChunk, EmailMessage, ProcessingJob
from packages.database.session import SessionLocal
from packages.processing.attachments import extract_attachment
from apps.attachment_processor.extraction_policy import extract_for_index
from apps.attachment_processor.parser_host import DEFAULT_PARSER_TIMEOUT_SECONDS, ParserHost
from packages.search.qdrant import get_qdrant_client
from packages.storage import resolve_attachment_path, sha256_file

FIELDS = ("source_type", "source_id", "chunk_index", "content_hash", "text")
MAX_RECOVERY_CHUNKS = 50_000
# Explicit server-side deadline, not just the HTTP client timeout.
RECOVERY_READ_TIMEOUT_SECONDS = 600
RECOVERY_LOOKUP_BATCH = 256


def require(condition, message: str) -> None:
    if not condition:
        raise AttachmentIntegrityError(message)


def identity(payload: dict) -> dict:
    require(all(key in payload for key in FIELDS), "Incomplete point payload")
    return {key: payload[key] for key in FIELDS}


def indexed_count(session) -> int:
    return int(session.scalar(
        select(func.count()).select_from(DocumentChunk).where(
            DocumentChunk.embedding_status == "indexed",
            DocumentChunk.qdrant_point_id.is_not(None),
        )
    ))


def exact_count(client, collection, *, count_filter=None) -> int:
    return int(client.count(
        collection_name=collection, count_filter=count_filter,
        exact=True, timeout=RECOVERY_READ_TIMEOUT_SECONDS,
    ).count)


def affected_points(client, collection, source_ids, *, expected, expected_count: int) -> dict[str, dict]:
    """Prove the affected-source set without a collection-wide ordered scroll.

    Direct lookup enumerates all reconstructed IDs, and a separate exact
    filtered count proves that no other point with an affected source ID
    exists. Include ALL source types in the count to detect collisions.
    """
    sources = set(map(str, source_ids))
    require(bool(sources), "Empty recovery source set")
    points = _retrieve_existing(client, collection, expected)
    require(len(points) == expected_count, "Unexpected number of reconstructed points found")
    require(all(p.get("source_id") in sources for p in points.values()),
            "A reconstructed point ID belongs to an unrelated source")

    query = models.Filter(must=[
        models.FieldCondition(key="source_id", match=models.MatchAny(any=sorted(sources)))
    ])
    print(f"Recovery: checking exact source count for {len(sources)} sources", flush=True)
    total = exact_count(client, collection, count_filter=query)
    require(total == len(points), "Unexpected affected-source points outside reconstructed IDs")
    return points


def validate_orphans(orphan_points, expected, *, expected_extra: int) -> None:
    require(len(orphan_points) == expected_extra, "Unexplained index count difference")
    for point_id, payload in orphan_points.items():
        require(point_id in expected, f"Unexpected orphan point ID: {point_id}")
        require(identity(payload) == expected[point_id], f"Orphan content differs: {point_id}")
        # The old chunk ID is from an aborted DB transaction.
        uuid.UUID(str(payload["chunk_id"]))


def _no_point_collisions(session, point_ids) -> None:
    if point_ids:
        require(session.scalar(
            select(DocumentChunk.id).where(
                DocumentChunk.qdrant_point_id.in_([uuid.UUID(key) for key in point_ids])
            ).limit(1)
        ) is None, "A planned point ID is already referenced in PostgreSQL")


def _retrieve_existing(client, collection, expected) -> dict[str, dict]:
    found = {}
    keys = sorted(expected)
    for start in range(0, len(keys), RECOVERY_LOOKUP_BATCH):
        page = client.retrieve(
            collection_name=collection, ids=keys[start:start + RECOVERY_LOOKUP_BATCH],
            with_payload=True, with_vectors=False,
            timeout=RECOVERY_READ_TIMEOUT_SECONDS,
        )
        for point in page:
            key = str(point.id)
            require(key in expected and key not in found, "Unexpected point lookup result")
            require(point.payload is not None, "Point payload missing")
            found[key] = point.payload
    return found


def _prepare(session, client, settings, job_ids, *, expected_db, expected_extra, apply, extractor=None):
    query = select(ProcessingJob).where(
        ProcessingJob.job_type == "index_attachment",
        ProcessingJob.source_type == "attachment",
        ProcessingJob.status.not_in(("pending", "completed")),
    ).order_by(ProcessingJob.id)
    if apply:
        query = query.with_for_update()
    jobs = list(session.scalars(query))
    require({job.id for job in jobs} == set(job_ids), "Unresolved job IDs differ")
    require(all(job.status == "processing" and job.locked_at and job.attempts > 0 for job in jobs),
            "Jobs are not the expected abandoned claims")
    source_ids = {job.source_id for job in jobs}
    require(len(source_ids) == len(jobs), "Duplicate sources in recovery batch")
    require(session.scalar(
        select(ProcessingJob.id).where(
            ProcessingJob.job_type == "index_attachment",
            ProcessingJob.source_type == "attachment",
            ProcessingJob.source_id.in_(source_ids),
            ProcessingJob.status == "pending",
        ).limit(1)
    ) is None, "Another pending job references a recovery source")

    db_before = indexed_count(session)
    require(db_before == expected_db, "PostgreSQL indexed count changed")
    collection = settings.qdrant_collection
    require(client.collection_exists(collection), "Collection missing")
    qdrant_before = exact_count(client, collection)
    require(qdrant_before - db_before == expected_extra, "Index difference changed")

    expected = {}
    summary = []
    for job in jobs:
        attachment = session.get(Attachment, job.source_id)
        require(attachment is not None and attachment.processing_status == "queued",
                "Attachment is not an unprocessed queued source")
        require(attachment.extracted_text_path is None,
                "Attachment already references extracted text")
        require(session.scalar(
            select(DocumentChunk.id).where(
                DocumentChunk.source_type == "attachment",
                DocumentChunk.source_id == job.source_id,
            ).limit(1)
        ) is None, "Recovery source already has PostgreSQL chunks")
        message = session.get(EmailMessage, attachment.message_id)
        require(message is not None, "Parent email missing")
        stored = attachment.stored_object
        path = resolve_attachment_path(attachment)
        require(stored is not None and path is not None and path.is_file(),
                "Verified CAS original required")
        require(path.stat().st_size == stored.size_bytes, "CAS file size changed")
        require(sha256_file(path) == stored.sha256, "CAS SHA-256 mismatch")
        result = extract_for_index(
            extractor or extract_attachment, path, max_bytes=settings.attachment_max_bytes,
            max_chars=settings.attachment_max_extracted_chars,
            supported_extensions=settings.attachment_supported_extensions,
            filename_hint=attachment.filename,
        )
        require(result.status in ("extracted", "unsupported", "empty_no_text", "too_large", "protected", "corrupt", "deferred"),
                f"Unsafe extraction status: {result.status}")
        chunks = attachment_chunks(attachment, message, result.text, settings) if result.status == "extracted" else []
        for chunk in chunks:
            key = str(attachment_point_id(attachment.id, chunk.index))
            require(key not in expected, "Duplicate planned point")
            expected[key] = {
                "source_type": "attachment", "source_id": str(attachment.id),
                "chunk_index": chunk.index, "text": chunk.text,
                "content_hash": hashlib.sha256(chunk.text.encode("utf-8", errors="replace")).hexdigest(),
            }
        require(len(expected) <= MAX_RECOVERY_CHUNKS, "Recovery exceeds bounded chunk count")
        summary.append({"job_id": str(job.id), "source_id": str(attachment.id),
                        "status": result.status, "planned_chunks": len(chunks)})

    print(f"Recovery: reconstructed {len(expected)} point IDs", flush=True)
    orphans = affected_points(
        client, collection, source_ids, expected=expected, expected_count=expected_extra,
    )
    validate_orphans(orphans, expected, expected_extra=expected_extra)
    _no_point_collisions(session, expected)
    old_chunk_ids = [uuid.UUID(str(p["chunk_id"])) for p in orphans.values()]
    require(len(set(old_chunk_ids)) == len(old_chunk_ids), "Duplicate old chunk IDs")
    if old_chunk_ids:
        require(session.scalar(select(DocumentChunk.id).where(
            DocumentChunk.id.in_(old_chunk_ids)
        ).limit(1)) is None, "An orphan payload references an existing DB row")
    plan = {
        "apply": apply, "database_before": db_before, "qdrant_before": qdrant_before,
        "verified_orphans": len(orphans), "planned_chunks": len(expected),
        "jobs": summary, "orphan_point_ids": sorted(orphans),
        "expected_after": db_before + len(expected),
    }
    return plan, expected, orphans, source_ids


def run_recovery(job_ids, *, expected_db: int, expected_extra: int, apply: bool,
                 parser_timeout_seconds: int = DEFAULT_PARSER_TIMEOUT_SECONDS):
    if parser_timeout_seconds:
        with ParserHost(parser_timeout_seconds) as parser:
            return _run_recovery(job_ids, expected_db=expected_db, expected_extra=expected_extra,
                                 apply=apply, extractor=parser.extract)
    return _run_recovery(job_ids, expected_db=expected_db, expected_extra=expected_extra, apply=apply)


def _run_recovery(job_ids, *, expected_db: int, expected_extra: int, apply: bool, extractor=None):
    settings = get_settings()
    configure_logging(settings.log_level)
    marker = settings.run_dir / "attachment-recovery-in-progress.json"
    require(not marker.exists(), "Unresolved recovery marker requires review")
    client = get_qdrant_client(timeout=RECOVERY_READ_TIMEOUT_SECONDS + 30)
    collection = settings.qdrant_collection
    try:
        with SessionLocal() as session:
            plan, expected, orphans, source_ids = _prepare(
                session, client, settings, job_ids,
                expected_db=expected_db, expected_extra=expected_extra, apply=apply,
                extractor=extractor,
            )
            # Do not print corporate payloads or text.
            print(json.dumps({key: value for key, value in plan.items() if key != "orphan_point_ids"}, indent=2), flush=True)
            if not apply:
                print("RECOVERY DRY RUN: PASS (no writes)", flush=True)
                return

            audit = settings.logs_dir / ("attachment-recovery-" + uuid.uuid4().hex)
            audit.mkdir(parents=False, exist_ok=False)
            with (audit / "plan.json").open("x", encoding="utf-8") as handle:
                json.dump({**plan, "created_at": datetime.now(UTC).isoformat()}, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            with marker.open("x", encoding="utf-8") as handle:
                json.dump({"audit": str(audit), "job_ids": sorted(map(str, job_ids))}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            print(f"Recovery audit: {audit}", flush=True)

            written = {}
            def check_reconstructed(payloads):
                require({key: identity(value) for key, value in payloads.items()} == expected,
                        "Reconstructed batch differs from preflight")
                require(_retrieve_existing(client, collection, expected) == orphans,
                        "Qdrant changed during recovery preparation")
                written.update(payloads)

            def check_before_commit(payloads):
                require(payloads == written, "Recovery payload set changed")
                require(affected_points(
                    client, collection, source_ids, expected=written, expected_count=len(written),
                ) == written,
                        "Recovery source payload mismatch before commit")
                require(exact_count(client, collection) == plan["expected_after"],
                        "Qdrant count differs before commit")
                require(indexed_count(session) == plan["expected_after"],
                        "Uncommitted PostgreSQL count differs")

            # Existing claims are replayed in one transaction. No reset of
            # attempts/status and no delete of any existing Qdrant point.
            result = _process_claimed_batch(
                session, job_ids=list(job_ids), settings=settings,
                recovery_orphans=orphans, recovery_prepared=check_reconstructed,
                recovery_written=check_before_commit,
                extractor=extractor,
            )
            require(result["completed"] == len(job_ids) and result["failed"] == 0,
                    "Unexpected recovery result")
        # A fresh transaction sees only committed DB rows.
        with SessionLocal() as session:
            after = indexed_count(session)
            require(after == plan["expected_after"], "Post-recovery DB count differs")
            done = list(session.scalars(select(ProcessingJob).where(
                ProcessingJob.id.in_(job_ids)
            )))
            require(len(done) == len(job_ids) and all(j.status == "completed" for j in done),
                    "Recovery claims not completed")
            rows = list(session.scalars(select(DocumentChunk).where(
                DocumentChunk.source_type == "attachment",
                DocumentChunk.source_id.in_(source_ids),
            )))
            actual = {str(row.qdrant_point_id): row for row in rows}
            require(len(actual) == len(rows) and set(actual) == set(written),
                    "Committed chunk IDs differ")
            for key, row in actual.items():
                payload = written[key]
                require(row.embedding_status == "indexed" and row.embedding_model == settings.embedding_model
                        and str(row.id) == payload["chunk_id"] and str(row.source_id) == payload["source_id"]
                        and row.chunk_index == payload["chunk_index"] and row.text == payload["text"]
                        and row.content_hash == payload["content_hash"], "Committed chunk payload differs")

        found = affected_points(
            client, collection, source_ids, expected=written, expected_count=len(written),
        )
        require(found == written, "Post-recovery Qdrant payload mismatch")
        qdrant_after = exact_count(client, collection)
        require(qdrant_after == after, "Post-recovery exact count mismatch")
        report = {"database_indexed_chunks": after, "qdrant_points": qdrant_after,
                  "count_delta": 0, "verified_affected_points": len(written),
                  "completed_jobs": len(job_ids)}
        with (audit / "result.json").open("x", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        marker.unlink()
        print(json.dumps(report, indent=2), flush=True)
        print("RECOVERY VERIFIED", flush=True)
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", action="append", type=uuid.UUID, required=True)
    parser.add_argument("--expected-db", type=int, required=True)
    parser.add_argument("--expected-extra", type=int, required=True)
    parser.add_argument("--apply", action="store_true", help="Apply after exclusive maintenance checks")
    parser.add_argument("--parser-timeout-seconds", type=int, default=DEFAULT_PARSER_TIMEOUT_SECONDS)
    args = parser.parse_args()
    require(0 < len(args.job_id) <= 50 and len(set(args.job_id)) == len(args.job_id),
            "Expected 1-50 distinct explicitly listed job IDs")
    require(args.expected_db >= 0 and 0 <= args.expected_extra <= MAX_RECOVERY_CHUNKS,
            "Invalid expected counts")
    require(0 <= args.parser_timeout_seconds <= 3600, "Invalid parser timeout")
    run_recovery(args.job_id, expected_db=args.expected_db,
                 expected_extra=args.expected_extra, apply=args.apply,
                 parser_timeout_seconds=args.parser_timeout_seconds)


if __name__ == "__main__":
    main()
