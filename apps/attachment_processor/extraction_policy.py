"""Contain failures of the read-only document extractor, never of the index.

An unclassified *parser* failure is not proof of corruption. Defer that
original for later, only if the caller establishes CAS integrity and
there is no previously indexed content. No SQL/Qdrant operations belong
inside this exception boundary.
"""
from __future__ import annotations

import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import httpx
import structlog
from pypdf.errors import PdfReadError
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse
from sqlalchemy.exc import SQLAlchemyError

from packages.processing.attachments import (
    AttachmentExtractionError, ExtractionResult, _repair_unicode,
)
from packages.processing.embeddings import EmbeddingServiceError

logger = structlog.get_logger(__name__)
DOCUMENT_ERRORS = (PdfReadError, zipfile.BadZipFile, ElementTree.ParseError)
SYSTEM_ERRORS = (
    OSError, MemoryError, ImportError, SystemError,
    SQLAlchemyError, httpx.HTTPError, ResponseHandlingException,
    UnexpectedResponse, EmbeddingServiceError,
)
SHARING_DELAYS = (1, 3, 10)


def exception_chain(exc: BaseException):
    pending = [exc]
    seen = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        yield error
        if error.__cause__ is not None:
            pending.append(error.__cause__)
        if error.__context__ is not None:
            pending.append(error.__context__)
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)


def windows_sharing_failure(exc: BaseException) -> bool:
    """Retry explicit Win32 sharing/access errors, not every OSError."""
    errors = [item for item in exception_chain(exc) if isinstance(item, SYSTEM_ERRORS)]
    return bool(errors) and all(
        isinstance(item, OSError) and getattr(item, "winerror", None) in (5, 32, 33)
        for item in errors
    )


def retry_sharing(operation, *, action: str):
    for attempt in range(len(SHARING_DELAYS) + 1):
        try:
            return operation()
        except (OSError, AttachmentExtractionError) as exc:
            if not windows_sharing_failure(exc) or attempt == len(SHARING_DELAYS):
                raise
            delay = SHARING_DELAYS[attempt]
            logger.warning("attachment_file_sharing_retry", action=action,
                           attempt=attempt + 1, delay_seconds=delay)
            time.sleep(delay)


def local_document_failure(exc: AttachmentExtractionError) -> bool:
    return isinstance(exc.__cause__, DOCUMENT_ERRORS) and not any(
        isinstance(item, SYSTEM_ERRORS) or not isinstance(item, Exception)
        for item in exception_chain(exc)
    )


def _parser_location(exc: BaseException) -> str:
    frame = exc.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    if frame is None:
        return type(exc).__module__
    return str(frame.tb_frame.f_globals.get("__name__", "")) + ":" + frame.tb_frame.f_code.co_name


def parser_failure_result(exc: AttachmentExtractionError, *, filename_hint: str) -> ExtractionResult:
    """Classify only an exception explicitly wrapped by the read-only extractor."""
    cause = exc.__cause__
    if cause is None or any(
        isinstance(item, SYSTEM_ERRORS) or not isinstance(item, Exception)
        for item in exception_chain(exc)
    ):
        raise exc
    known = local_document_failure(exc)
    return ExtractionResult(
        status="corrupt" if known else "deferred",
        text="",
        method=None,
        metadata={
            "extension": Path(filename_hint).suffix.lower(),
            "parser_error": type(cause).__name__,
            "parser_location": _parser_location(cause),
            "retry_required": not known,
            "failure_stage": "read_only_extraction",
        },
        error=_repair_unicode(str(exc) if known else f"{type(cause).__name__}: {exc}")[:4000],
    )


def extract_for_index(extractor, path: Path, *, filename_hint: str, **kwargs) -> ExtractionResult:
    """Return a terminal/deferred parser result; propagate infrastructure errors."""
    try:
        return retry_sharing(
            lambda: extractor(path, filename_hint=filename_hint, **kwargs),
            action="extract",
        )
    except AttachmentExtractionError as exc:
        return parser_failure_result(exc, filename_hint=filename_hint)
