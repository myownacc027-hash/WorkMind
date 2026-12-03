from __future__ import annotations

import errno
import json
import uuid
import zipfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree

import pytest
from pypdf.errors import PdfReadError
from typer.testing import CliRunner

from apps.attachment_processor import common, main, worker
from packages.processing import attachments
from packages.processing.attachments import AttachmentExtractionError, ExtractionResult


def sharing_error(code=5):
    exc = PermissionError(errno.EACCES, "simulated Windows sharing failure")
    exc.winerror = code
    return exc


def test_live_status_retries_and_records_recovery(tmp_path, monkeypatch):
    snapshot = tmp_path / "status.json"
    journal = tmp_path / "status.jsonl"
    original = Path.replace
    calls = []

    def replace_once(self, target):
        calls.append(target)
        if len(calls) == 1:
            raise sharing_error()
        return original(self, target)

    monkeypatch.setattr(Path, "replace", replace_once)
    monkeypatch.setattr(common.time, "sleep", lambda _: None)
    warning = common.write_json_status(snapshot, journal, {"completed": 5})
    assert warning is not None and "recovered" in warning
    assert len(calls) == 2
    assert json.loads(snapshot.read_text(encoding="utf-8")) == {"completed": 5}
    assert json.loads(journal.read_text(encoding="utf-8"))["monitoring_warning"] == warning
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize("code", [5, 32, 33])
def test_locked_live_status_keeps_previous_snapshot_and_audits(tmp_path, monkeypatch, code):
    snapshot = tmp_path / "status.json"
    journal = tmp_path / "status.jsonl"
    snapshot.write_text('{"completed": 85}', encoding="utf-8")

    def locked(self, target):
        raise sharing_error(code)

    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr(common.time, "sleep", lambda _: None)
    warning = common.write_json_status(snapshot, journal, {"completed": 90})
    assert "stale" in warning
    assert json.loads(snapshot.read_text(encoding="utf-8"))["completed"] == 85
    audit = json.loads(journal.read_text(encoding="utf-8"))
    assert audit["completed"] == 90
    assert audit["monitoring_warning"] == warning
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.parametrize("exc", [OSError(errno.ENOSPC, "disk full"), sharing_error(112), PermissionError("unknown")])
def test_other_replace_failures_propagate(tmp_path, monkeypatch, exc):
    def fail(self, target):
        raise exc

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError):
        common.write_json_status(tmp_path / "status.json", tmp_path / "audit.jsonl", {})


def test_required_journal_failure_is_fatal(tmp_path, monkeypatch):
    snapshot = tmp_path / "status.json"
    journal = tmp_path / "audit.jsonl"
    original = Path.open
    monkeypatch.setattr(common.time, "sleep", lambda _: None)

    def fail_journal(self, *args, **kwargs):
        if self == journal or self.name.startswith("audit.jsonl.fallback-"):
            raise sharing_error()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_journal)
    with pytest.raises(PermissionError):
        common.write_json_status(snapshot, journal, {"completed": 5})


def test_pass_report_never_overwrites_existing_receipt(tmp_path):
    path = tmp_path / "pass.result.json"
    common.write_pass_report(path, {"completed": 5}, exit_code=2)
    with pytest.raises(FileExistsError):
        common.write_pass_report(path, {"completed": 10}, exit_code=2)
    assert json.loads(path.read_text(encoding="utf-8")) == {"completed": 5, "exit_code": 2}


def cli_settings(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        log_level="INFO",
        attachment_worker_status_file=tmp_path / "status.json",
        attachment_worker_log_file=tmp_path / "status.jsonl",
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "configure_logging", lambda _: None)
    monkeypatch.setattr(main, "_remaining", lambda: 10)
    return settings


def test_cli_bounded_pass_finishes_even_when_live_snapshot_is_locked(tmp_path, monkeypatch):
    settings = cli_settings(tmp_path, monkeypatch)
    settings.attachment_worker_status_file.write_text('{"old": true}', encoding="utf-8")
    receipt = tmp_path / "pass.result.json"

    def locked(self, target):
        raise sharing_error()

    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr(common.time, "sleep", lambda _: None)
    monkeypatch.setattr(main, "run_attachment_batch", lambda *a, **k: {
        "claimed": 5, "completed": 5, "failed": 0,
        "indexed": 1, "terminal": 4, "chunks": 6,
    })
    result = CliRunner().invoke(main.app, [
        "--batch-size", "5", "--until-empty", "--max-batches", "2",
        "--pass-report-file", str(receipt),
    ])
    assert result.exit_code == 2, result.output
    assert json.loads(settings.attachment_worker_status_file.read_text(encoding="utf-8")) == {"old": True}
    report = json.loads(receipt.read_text(encoding="utf-8"))
    assert report["exit_code"] == 2
    assert report["totals"]["completed"] == 10
    assert report["totals"]["batches"] == 2
    assert report["monitoring_warnings"] == 2
    assert len(settings.attachment_worker_log_file.read_text(encoding="utf-8").splitlines()) == 2


def test_cli_critical_error_produces_no_success_report(tmp_path, monkeypatch):
    cli_settings(tmp_path, monkeypatch)
    receipt = tmp_path / "pass.result.json"
    monkeypatch.setattr(main, "run_attachment_batch", Mock(side_effect=worker.AttachmentIntegrityError("index write failed")))
    result = CliRunner().invoke(main.app, [
        "--until-empty", "--max-batches", "2", "--pass-report-file", str(receipt),
    ])
    assert result.exit_code != 0 and result.exit_code != 2
    assert not receipt.exists()
    assert isinstance(result.exception, worker.AttachmentIntegrityError)


@pytest.mark.parametrize("cause", [PdfReadError("pdf"), zipfile.BadZipFile("zip"), ElementTree.ParseError("xml")])
def test_recognized_document_failure(cause):
    exc = AttachmentExtractionError("bad document")
    exc.__cause__ = cause
    assert worker._local_document_failure(exc)


@pytest.mark.parametrize("cause", [None, OSError("disk"), MemoryError(), ValueError("unknown"), RuntimeError("unknown")])
def test_unclassified_failure_is_not_document_error(cause):
    exc = AttachmentExtractionError("unknown")
    exc.__cause__ = cause
    assert not worker._local_document_failure(exc)


@pytest.mark.parametrize("points,vectors", [
    ([], [[1.0]]),
    (["a"], []),
    (["a"], [[float("nan")]]),
    (["a"], [[float("inf")]]),
    (["a"], [[]]),
])
def test_bad_vector_cardinality_or_values_stop_before_index(points, vectors):
    with pytest.raises(worker.AttachmentIntegrityError):
        worker._validate_vectors([object()], points, vectors)


def test_bad_vector_dimensions_and_duplicate_ids_stop():
    with pytest.raises(worker.AttachmentIntegrityError):
        worker._validate_vectors([1, 2], ["a", "b"], [[1.0], [1.0, 2.0]])
    with pytest.raises(worker.AttachmentIntegrityError):
        worker._validate_vectors([1, 2], ["a", "a"], [[1.0], [2.0]])
    worker._validate_vectors([1, 2], ["a", "b"], [[1.0], [2.0]])


def test_unknown_batch_failure_never_requeues_or_attempts_second_transaction(monkeypatch):
    job_id = uuid.uuid4()
    claim = Mock()
    claim.scalar.return_value = None
    write = Mock()
    factory = Mock(side_effect=[nullcontext(claim), nullcontext(write)])
    monkeypatch.setattr(worker, "_claim_jobs", Mock(return_value=[job_id]))
    monkeypatch.setattr(worker, "_process_claimed_batch", Mock(side_effect=RuntimeError("uncertain Qdrant write")))
    with pytest.raises(RuntimeError, match="uncertain Qdrant write"):
        worker.run_attachment_batch(factory, settings=object(), batch_size=5)
    assert factory.call_count == 2
    write.commit.assert_not_called()


def test_unresolved_claim_blocks_new_work(monkeypatch):
    claim = Mock()
    claim.scalar.return_value = uuid.uuid4()
    claim_jobs = Mock()
    monkeypatch.setattr(worker, "_claim_jobs", claim_jobs)
    with pytest.raises(worker.AttachmentIntegrityError, match="requires review"):
        worker.run_attachment_batch(lambda: nullcontext(claim), settings=object(), batch_size=5)
    claim_jobs.assert_not_called()


def batch_fixture(tmp_path, monkeypatch):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"fixture")
    jobs = [
        SimpleNamespace(id=uuid.uuid4(), source_id=uuid.uuid4(), status="processing", attempts=1)
        for _ in range(2)
    ]
    items = {
        job.source_id: SimpleNamespace(
            id=job.source_id, message_id=uuid.uuid4(),
            filename="sample.pdf", stored_object=None,
        ) for job in jobs
    }
    by_id = {job.id: job for job in jobs}
    session = Mock()
    session.get.side_effect = lambda cls, key: (
        by_id[key] if cls is worker.ProcessingJob
        else items[key] if cls is worker.Attachment
        else SimpleNamespace(id=key)
    )
    session.scalars.return_value = []
    monkeypatch.setattr(worker, "resolve_attachment_path", lambda _: path)
    qdrant = Mock()
    monkeypatch.setattr(worker, "get_qdrant_client", qdrant)
    settings = SimpleNamespace(
        attachment_max_bytes=1000,
        attachment_max_extracted_chars=1000,
        attachment_supported_extensions={".pdf"},
    )
    return jobs, items, session, qdrant, settings


def test_local_corruption_does_not_block_next_document(tmp_path, monkeypatch):
    jobs, items, session, qdrant, settings = batch_fixture(tmp_path, monkeypatch)
    error = AttachmentExtractionError("invalid PDF structure")
    error.__cause__ = PdfReadError("invalid PDF")
    monkeypatch.setattr(worker, "extract_attachment", Mock(side_effect=[
        error, ExtractionResult(status="unsupported", text="", method=None, metadata={}, error="format"),
    ]))
    result = worker._process_claimed_batch(
        session, job_ids=[j.id for j in jobs], settings=settings,
    )
    assert result["completed"] == result["terminal"] == 2
    assert result["failed"] == result["chunks"] == 0
    assert items[jobs[0].source_id].processing_status == "corrupt"
    assert jobs[0].last_error == "invalid PDF structure"
    assert items[jobs[1].source_id].processing_status == "unsupported"
    assert all(j.status == "completed" for j in jobs)
    session.commit.assert_called_once()
    qdrant.assert_not_called()


def test_local_parse_failure_must_not_erase_existing_index(tmp_path, monkeypatch):
    jobs, items, session, qdrant, settings = batch_fixture(tmp_path, monkeypatch)
    session.scalars.return_value = [SimpleNamespace(qdrant_point_id=uuid.uuid4())]
    monkeypatch.setattr(worker, "extract_attachment", Mock(return_value=ExtractionResult(
        status="corrupt", text="", method=None, metadata={}, error="invalid",
    )))
    with pytest.raises(worker.AttachmentIntegrityError):
        worker._process_claimed_batch(session, job_ids=[jobs[0].id], settings=settings)
    session.execute.assert_not_called()
    session.commit.assert_not_called()
    qdrant.assert_not_called()


def test_missing_original_is_not_unsupported_or_corrupt(tmp_path, monkeypatch):
    jobs, items, session, qdrant, settings = batch_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(worker, "resolve_attachment_path", lambda _: tmp_path / "missing.pdf")
    extractor = Mock()
    monkeypatch.setattr(worker, "extract_attachment", extractor)
    with pytest.raises(worker.AttachmentIntegrityError, match="Archived attachment missing"):
        worker._process_claimed_batch(session, job_ids=[jobs[0].id], settings=settings)
    extractor.assert_not_called()
    session.commit.assert_not_called()
    qdrant.assert_not_called()


@pytest.mark.parametrize("extension,loader", [(".xlsx", "load_workbook"), (".docx", "Document"), (".pdf", "PdfReader")])
def test_parser_does_not_mask_storage_failure(tmp_path, monkeypatch, extension, loader):
    path = tmp_path / ("sample" + extension)
    path.write_bytes(b"fixture")
    monkeypatch.setattr(attachments, loader, Mock(side_effect=OSError(errno.EIO, "read error")))
    with pytest.raises(AttachmentExtractionError) as raised:
        attachments.extract_attachment(
            path, max_bytes=1000, max_chars=1000, supported_extensions={extension},
        )
    assert isinstance(raised.value.__cause__, OSError)


@pytest.mark.parametrize("valid_hash", [True, False])
def test_parser_rejection_requires_intact_cas_when_present(tmp_path, monkeypatch, valid_hash):
    import hashlib

    jobs, items, session, qdrant, settings = batch_fixture(tmp_path, monkeypatch)
    attachment = items[jobs[0].source_id]
    attachment.stored_object = SimpleNamespace(
        size_bytes=len(b"fixture"),
        sha256=hashlib.sha256(b"fixture" if valid_hash else b"altered").hexdigest(),
    )
    monkeypatch.setattr(worker, "extract_attachment", Mock(side_effect=[
        ExtractionResult(status="corrupt", text="", method="xlrd",
                         metadata={"parser_error": "xlrd.book.unpack_SST_table:AssertionError"},
                         error="Rejected SST"),
        ExtractionResult(status="unsupported", text="", method=None, metadata={}),
    ]))
    if valid_hash:
        result = worker._process_claimed_batch(session, job_ids=[j.id for j in jobs], settings=settings)
        assert result["completed"] == 2 and result["terminal"] == 2
        assert attachment.processing_status == "corrupt"
        assert jobs[0].last_error == "Rejected SST"
        session.commit.assert_called_once()
    else:
        with pytest.raises(worker.AttachmentIntegrityError, match="CAS hash mismatch"):
            worker._process_claimed_batch(session, job_ids=[j.id for j in jobs], settings=settings)
        session.commit.assert_not_called()
    qdrant.assert_not_called()
    assert (tmp_path / "sample.pdf").read_bytes() == b"fixture"


def test_locked_primary_audit_uses_exclusive_fallback(tmp_path, monkeypatch):
    snapshot = tmp_path / "status.json"
    journal = tmp_path / "audit.jsonl"
    original = Path.open
    monkeypatch.setattr(common.time, "sleep", lambda _: None)

    def locked_primary(self, *args, **kwargs):
        if self == journal:
            raise sharing_error()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", locked_primary)
    warning = common.write_json_status(snapshot, journal, {"completed": 5, "monitoring_warnings": 0})
    assert "Primary audit journal unavailable" in warning
    fallback, = tmp_path.glob("audit.jsonl.fallback-*.jsonl")
    record = json.loads(fallback.read_text(encoding="utf-8"))
    assert record["completed"] == 5
    assert record["monitoring_warnings"] == 1
    assert record["monitoring_warning"] == warning


@pytest.mark.parametrize("existing_qdrant_points", [0, 1])
def test_unexpected_parser_failure_deferred_only_if_no_existing_index(
    tmp_path, monkeypatch, existing_qdrant_points,
):
    import hashlib

    jobs, items, session, factory, settings = batch_fixture(tmp_path, monkeypatch)
    attachment = items[jobs[0].source_id]
    attachment.stored_object = SimpleNamespace(
        size_bytes=len(b"fixture"), sha256=hashlib.sha256(b"fixture").hexdigest(),
    )
    settings.qdrant_collection = "test_only"
    client = factory.return_value
    client.collection_exists.return_value = True
    client.count.return_value = SimpleNamespace(count=existing_qdrant_points)
    error = AttachmentExtractionError("unexpected malformed data")
    error.__cause__ = AssertionError("a new parser assertion")
    monkeypatch.setattr(worker, "extract_attachment", Mock(side_effect=[
        error, ExtractionResult(status="unsupported", text="", method=None, metadata={}),
    ]))
    if existing_qdrant_points:
        with pytest.raises(worker.AttachmentIntegrityError, match="already has Qdrant points"):
            worker._process_claimed_batch(session, job_ids=[j.id for j in jobs], settings=settings)
        session.commit.assert_not_called()
    else:
        result = worker._process_claimed_batch(session, job_ids=[j.id for j in jobs], settings=settings)
        assert result["completed"] == 2 and result["deferred"] == 1
        assert result["indexed"] == result["chunks"] == result["failed"] == 0
        assert attachment.processing_status == "deferred"
        assert attachment.metadata_json["retry_required"] is True
        assert jobs[0].status == "completed"
        assert jobs[0].last_error
        session.commit.assert_called_once()
    client.count.assert_called_once()
    assert client.count.call_args.kwargs["exact"] is True
    client.upsert.assert_not_called()
    client.delete.assert_not_called()
    assert (tmp_path / "sample.pdf").read_bytes() == b"fixture"


def test_unexpected_parser_failure_without_cas_reference_is_fatal(tmp_path, monkeypatch):
    jobs, items, session, factory, settings = batch_fixture(tmp_path, monkeypatch)
    error = AttachmentExtractionError("bad input")
    error.__cause__ = ValueError("unexpected parser failure")
    monkeypatch.setattr(worker, "extract_attachment", Mock(side_effect=error))
    with pytest.raises(worker.AttachmentIntegrityError, match="no verified CAS"):
        worker._process_claimed_batch(session, job_ids=[jobs[0].id], settings=settings)
    session.commit.assert_not_called()
    factory.assert_not_called()
