from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)
# Only sharing/access failures on replacing the *optional live snapshot*.
# Disk full, missing directories, log write errors and unknown failures
# must propagate. WinError 5 can also be persistent ACL/AV interference.
_REPLACE_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.6)


def _windows_sharing_error(exc: OSError) -> bool:
    return getattr(exc, "winerror", None) in (5, 32, 33)


def _open_with_sharing_retry(path: Path, mode: str):
    # Retry only open, before any bytes have been written. Never repeat
    # a partially written journal entry or exclusive completion receipt.
    for attempt in range(len(_REPLACE_DELAYS) + 1):
        try:
            return path.open(mode, encoding="utf-8")
        except OSError as exc:
            if not _windows_sharing_error(exc) or attempt == len(_REPLACE_DELAYS):
                raise
            time.sleep(_REPLACE_DELAYS[attempt])


def _publish_live_status(status_file: Path, value: dict[str, Any]) -> str | None:
    temporary = status_file.with_name(
        f".{status_file.name}.{uuid.uuid4().hex}.tmp"
    )
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    created = False
    try:
        # A failure to create/write the temporary file is NOT a replace race.
        with temporary.open("x", encoding="utf-8") as handle:
            created = True
            handle.write(text)
        last_error: OSError | None = None
        for attempt in range(len(_REPLACE_DELAYS) + 1):
            try:
                temporary.replace(status_file)
                if last_error is not None:
                    return (
                        f"Live status replace recovered after {attempt} "
                        f"retry/retries: {last_error}"
                    )
                return None
            except OSError as exc:
                if not _windows_sharing_error(exc):
                    raise
                last_error = exc
                if attempt < len(_REPLACE_DELAYS):
                    time.sleep(_REPLACE_DELAYS[attempt])
        return f"Live status snapshot is stale; replace unavailable: {last_error}"
    finally:
        # Remove only this invocation's private temporary file.
        try:
            if created:
                temporary.unlink(missing_ok=True)
        except OSError as exc:
            if not _windows_sharing_error(exc):
                raise
            logger.warning("Cannot remove private status temporary file: %s", exc)


def write_json_status(
    status_file: Path,
    log_file: Path,
    value: dict[str, Any],
) -> str | None:
    """Publish best-effort live status, but require a separate audit record.

    A blocked Windows rename is harmless: the DB commit has already
    succeeded. The JSONL audit log and the per-pass final report are not
    optional. Never swallow a disk or audit log write failure.
    """
    status_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    warning = _publish_live_status(status_file, value)
    record = dict(value)
    if warning is not None:
        record["monitoring_warning"] = warning
        if "monitoring_warnings" in record:
            record["monitoring_warnings"] += 1
    try:
        handle = _open_with_sharing_retry(log_file, "a")
    except OSError as exc:
        if not _windows_sharing_error(exc):
            raise
        # Central journal is locked before any write. Preserve the audit
        # in a unique sibling receipt instead of stopping an otherwise
        # committed batch. Disk/write/unknown errors remain fatal.
        fallback = log_file.with_name(f"{log_file.name}.fallback-{uuid.uuid4().hex}.jsonl")
        notice = f"Primary audit journal unavailable; record saved to {fallback.name}: {exc}"
        if warning is None and "monitoring_warnings" in record:
            record["monitoring_warnings"] += 1
        warning = f"{warning}; {notice}" if warning else notice
        record["monitoring_warning"] = warning
        handle = _open_with_sharing_retry(fallback, "x")
    with handle:
        handle.write(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        )
        handle.flush()
    if warning is not None:
        logger.warning("%s", warning)
    return warning


def write_pass_report(
    path: Path | None, value: dict[str, Any], *, exit_code: int
) -> None:
    """A fresh report, never a reused/live status file.

    The coordinator reads it only after the process has exited. A missing,
    partial, stale or inconsistent report fails closed.
    """
    if path is None:
        return
    with _open_with_sharing_retry(path, "x") as handle:
        json.dump({**value, "exit_code": exit_code}, handle, ensure_ascii=False)
        handle.write("\n")
