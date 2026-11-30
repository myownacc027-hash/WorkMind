"""Read-only comparison of openpyxl reader options on real queued spreadsheets.

Runs the production extractor with unchanged output limits. No jobs are
claimed, no extracted text is saved, and PostgreSQL/Qdrant are not modified.
Compare the former row conversion with the safe production optimization.
Optional dimension-reset experiments are diagnostic only.
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import or_, select, text
from sqlalchemy.orm import joinedload

from packages.common.config import get_settings
from packages.database.models import Attachment, ProcessingJob
from packages.database.session import SessionLocal
from packages.processing import attachments
from packages.storage import resolve_attachment_path


def select_files(*, limit: int, offset: int) -> list[tuple[Path | None, str]]:
    settings = get_settings()
    extensions = {".xlsx", ".xlsm"} & settings.attachment_supported_extensions
    if not extensions:
        raise RuntimeError("No XLSX/XLSM formats enabled.")
    # Use attachment creation order with a stable tie breaker. Do not
    # select unsupported formats or claim jobs. Ignore duplicate jobs.
    pending = (
        select(ProcessingJob.source_id)
        .where(
            ProcessingJob.job_type == "index_attachment",
            ProcessingJob.source_type == "attachment",
            ProcessingJob.status == "pending",
            ProcessingJob.available_at <= datetime.now(UTC),
        )
        .correlate(Attachment)
        .where(ProcessingJob.source_id == Attachment.id)
        .exists()
    )
    statement = (
        select(Attachment)
        .options(joinedload(Attachment.stored_object))
        .where(
            Attachment.processing_status == "queued",
            pending,
            or_(*(Attachment.filename.ilike("%" + ext) for ext in sorted(extensions))),
        )
        .order_by(Attachment.created_at, Attachment.id)
        .offset(offset)
        .limit(limit)
    )
    with SessionLocal() as session:
        session.execute(text("SET TRANSACTION READ ONLY"))
        return [
            (resolve_attachment_path(item), item.filename)
            for item in session.scalars(statement)
        ]


def legacy_row_values(row):
    values = [attachments._cell_text(value) for value in row]
    while values and not values[-1]:
        values.pop()
    return values


def extract_variant(
    path: Path,
    filename: str,
    *,
    settings,
    keep_links: bool | None,
    reset_dimensions: bool,
    legacy_rows: bool = False,
):
    original = attachments.load_workbook
    sheets: list[dict] = []

    def loader(*args, **kwargs):
        if keep_links is not None:
            kwargs["keep_links"] = keep_links
        workbook = original(*args, **kwargs)
        try:
            for sheet in workbook.worksheets:
                # Read only advertised dimensions, not worksheet content.
                sheets.append({
                    "max_row": sheet.max_row,
                    "max_column": sheet.max_column,
                })
                if reset_dimensions:
                    sheet.reset_dimensions()
        except BaseException:
            workbook.close()
            raise
        return workbook

    start = time.perf_counter()
    cpu_start = time.process_time()
    row_converter = legacy_row_values if legacy_rows else attachments._xlsx_row_values
    with (
        patch.object(attachments, "load_workbook", loader),
        patch.object(attachments, "_xlsx_row_values", row_converter),
    ):
        result = attachments.extract_attachment(
            path,
            max_bytes=settings.attachment_max_bytes,
            max_chars=settings.attachment_max_extracted_chars,
            supported_extensions=settings.attachment_supported_extensions,
            filename_hint=filename,
        )
    return result, time.perf_counter() - start, time.process_time() - cpu_start, sheets


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-files", type=int, default=12)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--experimental-dimensions", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.max_files <= 100 or args.offset < 0:
        parser.error("Invalid file count or offset.")

    settings = get_settings()
    inputs = select_files(limit=args.max_files, offset=args.offset)
    if not inputs:
        raise RuntimeError("No pending spreadsheets in the selected sample.")
    modes = [
        ("baseline", None, False),
        ("safe_empty_padding", None, False),
    ]
    if args.experimental_dimensions:
        modes.extend([
            ("without_external_links", False, False),
            ("without_external_links_reset_dimensions", False, True),
        ])
    totals = {
        label: {"seconds": 0.0, "cpu_seconds": 0.0, "compared": 0, "mismatches": 0}
        for label, _, _ in modes
    }
    skipped = 0
    for index, (path, filename) in enumerate(inputs, 1):
        if path is None or not path.is_file():
            skipped += 1
            print(json.dumps({"file": index, "status": "missing"}, ensure_ascii=True), flush=True)
            continue
        print(json.dumps({
            "stage": "file_started", "file": index, "of": len(inputs),
            "size_bytes": path.stat().st_size,
        }), flush=True)
        reference, seconds, cpu, sheets = extract_variant(
            path, filename, settings=settings, keep_links=None, reset_dimensions=False,
            legacy_rows=True,
        )
        # Fallback and non-extracted statuses do not establish that an
        # alternative reader is equivalent for real openpyxl text.
        if reference.status != "extracted" or reference.method != "openpyxl":
            skipped += 1
            print(json.dumps({
                "file": index, "status": reference.status, "method": reference.method,
                "baseline_seconds": round(seconds, 3), "comparison": "skipped",
            }, ensure_ascii=True), flush=True)
            continue
        base = totals["baseline"]
        base["seconds"] += seconds
        base["cpu_seconds"] += cpu
        base["compared"] += 1
        print(json.dumps({
            "file": index, "mode": "baseline", "seconds": round(seconds, 3),
            "cpu_seconds": round(cpu, 3), "chars": len(reference.text),
            "rows_with_values": reference.metadata.get("rows_with_values"),
            "truncated": reference.metadata.get("truncated"),
            "sheet_dimensions": sheets[:20], "sheet_count": len(sheets),
        }, ensure_ascii=True), flush=True)
        # Alternate the variant order between files to reduce systematic
        # file-cache effects. Baseline is always run first for equivalence.
        variants = modes[1:] if index % 2 else list(reversed(modes[1:]))
        for label, keep_links, reset_dimensions in variants:
            start = time.perf_counter()
            cpu_start = time.process_time()
            try:
                result, elapsed, cpu, _ = extract_variant(
                    path, filename, settings=settings,
                    keep_links=keep_links, reset_dimensions=reset_dimensions,
                )
                same = result == reference
                variant_status = result.status
            except Exception:
                elapsed = time.perf_counter() - start
                cpu = time.process_time() - cpu_start
                same = False
                variant_status = "exception"
            record = totals[label]
            record["seconds"] += elapsed
            record["cpu_seconds"] += cpu
            record["compared"] += 1
            record["mismatches"] += int(not same)
            print(json.dumps({
                "file": index, "mode": label, "seconds": round(elapsed, 3),
                "cpu_seconds": round(cpu, 3), "identical_result": same,
                "status": variant_status,
            }, ensure_ascii=True), flush=True)

    base = totals["baseline"]
    for label, record in totals.items():
        seconds = record["seconds"]
        record["speedup_vs_baseline"] = round(base["seconds"] / seconds, 3) if seconds else None
        record["seconds"] = round(seconds, 3)
        record["cpu_seconds"] = round(record["cpu_seconds"], 3)
    print(json.dumps({
        "scope": "read_only_spreadsheet_extraction",
        "offset": args.offset, "selected": len(inputs),
        "compared_files": base["compared"], "skipped_files": skipped,
        "results": totals,
        "warning": "Baseline ran first; OS file cache may favor later reads.",
    }, indent=2, ensure_ascii=True), flush=True)
    if base["compared"] == 0 or totals["safe_empty_padding"]["mismatches"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
