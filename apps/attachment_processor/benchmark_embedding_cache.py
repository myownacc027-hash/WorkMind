"""Read-only A/B model benchmark using a bounded sample of real queued attachments.

No jobs are claimed, no text files are written, and PostgreSQL/Qdrant are
not updated. A separate local model instance is loaded; run while workers
are idle. The result measures inference plus cache overhead, not indexing.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from array import array
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import or_, select, text
from sqlalchemy.orm import joinedload

from packages.common.config import get_settings
from packages.database.models import Attachment, EmailMessage, ProcessingJob
from packages.database.session import SessionLocal
from packages.processing.attachments import AttachmentExtractionError, extract_attachment
from packages.processing.chunking import build_attachment_document, chunk_text
from packages.processing.embedding_result_cache import ExactEmbeddingCache
from packages.processing.embeddings import _load_model
from packages.storage import resolve_attachment_path


def sample_texts(*, max_files: int, max_chunks: int, offset: int) -> tuple[list[str], dict]:
    settings = get_settings()
    extensions = sorted(settings.attachment_supported_extensions)
    if not extensions:
        raise RuntimeError("No attachment formats are enabled.")
    # Match the production queue order and format allowlist. Resolve storage
    # paths while the read-only SQL session is open; release before extraction.
    statement = (
        select(
            Attachment, EmailMessage.subject, EmailMessage.sender_name,
            EmailMessage.sender_email, EmailMessage.received_at, EmailMessage.sent_at,
        )
        .select_from(Attachment)
        .join(ProcessingJob, ProcessingJob.source_id == Attachment.id)
        .join(EmailMessage, EmailMessage.id == Attachment.message_id)
        .options(joinedload(Attachment.stored_object))
        .where(
            Attachment.processing_status == "queued",
            ProcessingJob.job_type == "index_attachment",
            ProcessingJob.source_type == "attachment",
            ProcessingJob.status == "pending",
            ProcessingJob.available_at <= datetime.now(UTC),
            or_(*(Attachment.filename.ilike("%" + ext) for ext in extensions)),
        )
        .order_by(ProcessingJob.created_at, ProcessingJob.id)
        .offset(offset)
        .limit(max_files)
    )
    inputs = []
    with SessionLocal() as session:
        session.execute(text("SET TRANSACTION READ ONLY"))
        for attachment, subject, name, email, received, sent in session.execute(statement):
            inputs.append((
                resolve_attachment_path(attachment), attachment.filename,
                subject, name, email, received or sent,
            ))

    texts: list[str] = []
    counts: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    started = time.monotonic()
    files_read = 0
    for path, filename, subject, name, email, occurred in inputs:
        if len(texts) >= max_chunks:
            break
        files_read += 1
        if path is None:
            statuses["missing_path"] += 1
            continue
        try:
            result = extract_attachment(
                path,
                max_bytes=settings.attachment_max_bytes,
                max_chars=settings.attachment_max_extracted_chars,
                supported_extensions=settings.attachment_supported_extensions,
                filename_hint=filename,
            )
        except AttachmentExtractionError:
            statuses["extraction_error"] += 1
            continue
        statuses[result.status] += 1
        if result.status != "extracted":
            continue
        document = build_attachment_document(
            filename=filename, subject=subject, sender_name=name, sender_email=email,
            occurred_at=occurred.isoformat() if occurred else None,
            extracted_text=result.text,
        )
        chunks = chunk_text(
            document, max_chars=settings.chunk_max_chars,
            overlap_chars=settings.chunk_overlap_chars,
        )
        selected = chunks[:max_chunks - len(texts)]
        texts.extend(chunk.text for chunk in selected)
        counts[Path(filename).suffix.lower()] += len(selected)
    return texts, {
        "files_selected": len(inputs),
        "files_read": files_read,
        "extraction_statuses": dict(statuses),
        "chunks_by_extension": dict(counts),
        "extraction_and_chunking_seconds": round(time.monotonic() - started, 3),
    }


def compare_vectors(expected: array, actual: list[float]) -> tuple[float, float]:
    if len(expected) != len(actual) or not actual:
        raise ValueError("Vector dimension changed.")
    if not all(math.isfinite(x) for x in actual):
        raise ValueError("Non-finite vector.")
    max_abs = max(abs(a - b) for a, b in zip(expected, actual, strict=True))
    dot = math.fsum(a * b for a, b in zip(expected, actual, strict=True))
    norm_a = math.fsum(a * a for a in expected)
    norm_b = math.fsum(b * b for b in actual)
    if not norm_a or not norm_b:
        raise ValueError("Zero norm vector.")
    return max_abs, dot / math.sqrt(norm_a * norm_b)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-files", type=int, default=128)
    parser.add_argument("--max-chunks", type=int, default=4096)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--cache-mib", type=int, default=256)
    args = parser.parse_args()
    if not (1 <= args.max_files <= 1000 and 1 <= args.max_chunks <= 16384
            and args.offset >= 0 and 1 <= args.cache_mib <= 2048):
        parser.error("Invalid sample size, offset or cache capacity.")

    settings = get_settings()
    texts, sample = sample_texts(max_files=args.max_files, max_chunks=args.max_chunks, offset=args.offset)
    if not texts:
        raise RuntimeError("The selected queued documents produced no chunks.")
    print(json.dumps({"stage": "sample_ready", "chunks": len(texts), **sample}, ensure_ascii=True), flush=True)

    started = time.monotonic()
    model = _load_model(settings.embedding_model, str(settings.embedding_cache_dir))

    def infer(batch: list[str]) -> list[list[float]]:
        return [vector.tolist() for vector in model.embed(batch)]

    infer(["WorkMind benchmark warmup"])
    model_load_seconds = time.monotonic() - started
    baseline: list[array] = []
    baseline_seconds = 0.0
    batch_size = 256
    for start in range(0, len(texts), batch_size):
        batch = texts[start:start + batch_size]
        t0 = time.monotonic()
        vectors = infer(batch)
        baseline_seconds += time.monotonic() - t0
        if len(vectors) != len(batch):
            raise ValueError("Baseline vector count mismatch.")
        for vector in vectors:
            if not vector or not all(math.isfinite(x) for x in vector):
                raise ValueError("Invalid baseline vector.")
            baseline.append(array("d", vector))
        print(f"baseline: {len(baseline)}/{len(texts)}", flush=True)

    cache = ExactEmbeddingCache(args.cache_mib * 1024 * 1024)
    optimized_seconds = 0.0
    max_abs_delta = 0.0
    min_cosine = 1.0
    for start in range(0, len(texts), batch_size):
        batch = texts[start:start + batch_size]
        t0 = time.monotonic()
        vectors = cache.embed(batch, infer)
        optimized_seconds += time.monotonic() - t0
        for expected, actual in zip(baseline[start:start + len(batch)], vectors, strict=True):
            delta, cosine = compare_vectors(expected, actual)
            max_abs_delta = max(max_abs_delta, delta)
            min_cosine = min(min_cosine, cosine)
        print(f"cached: {min(start + len(batch), len(texts))}/{len(texts)}", flush=True)

    ok = max_abs_delta <= 0.0001 and min_cosine >= 0.99999
    result = {
        "ok": ok,
        "scope": "local_model_inference_only_no_database_or_qdrant_writes",
        "model": settings.embedding_model,
        "offset": args.offset,
        **sample,
        "chunks": len(texts),
        "unique_exact_texts": len(set(texts)),
        "model_load_seconds": round(model_load_seconds, 3),
        "baseline_seconds": round(baseline_seconds, 3),
        "cached_seconds": round(optimized_seconds, 3),
        "inference_speedup": round(baseline_seconds / optimized_seconds, 3) if optimized_seconds else None,
        "baseline_chunks_per_second": round(len(texts) / max(baseline_seconds, 0.001), 2),
        "cached_chunks_per_second": round(len(texts) / max(optimized_seconds, 0.001), 2),
        "max_absolute_vector_delta": max_abs_delta,
        "minimum_cosine_similarity": min_cosine,
        "cache": cache.stats(),
    }
    print(json.dumps(result, indent=2, ensure_ascii=True))
    if not ok:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
