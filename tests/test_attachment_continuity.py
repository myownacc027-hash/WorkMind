"""Fault injection for document isolation, watchdog and safe read retries."""
from __future__ import annotations

import json
import sys
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from qdrant_client.http.exceptions import ResponseHandlingException
from sqlalchemy.exc import OperationalError, IntegrityError, TimeoutError as PoolTimeout
from typer.testing import CliRunner

from apps.attachment_processor import extraction_policy as policy, worker
from apps.attachment_processor.parser_host import ParserHost, ParserHostError
from apps.index_admin import main as index_admin
from packages.database import read_retry as db_read
from packages.processing import embeddings
from packages.processing.attachments import AttachmentExtractionError
from packages.search import read_retry as qdrant_read


def wrapped(cause):
    error = AttachmentExtractionError("fixture parser error")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("cause", [
    AssertionError("format invariant"), ValueError("invalid input"),
    IndexError("truncated"), RuntimeError("parser failure"), TypeError("unknown shape"),
])
def test_unclassified_read_only_parser_errors_are_deferred(cause):
    result = policy.parser_failure_result(wrapped(cause), filename_hint="fixture.xls")
    assert result.status == "deferred"
    assert result.text == ""
    assert result.metadata["retry_required"] is True
    assert result.metadata["parser_error"] == type(cause).__name__


@pytest.mark.parametrize("cause", [
    OSError("disk"), MemoryError(), ImportError("dependency"),
    SystemError("runtime"), IntegrityError("statement", {}, Exception("db")),
    httpx.ReadTimeout("network"), embeddings.EmbeddingServiceError("wrong model"),
])
def test_infrastructure_errors_are_never_deferred(cause):
    with pytest.raises(AttachmentExtractionError):
        policy.parser_failure_result(wrapped(cause), filename_hint="fixture.pdf")


def test_nested_system_error_remains_fatal():
    cause = RuntimeError("fallback parser failed")
    cause.__cause__ = OSError("read failure")
    with pytest.raises(AttachmentExtractionError):
        policy.parser_failure_result(wrapped(cause), filename_hint="fixture.docx")


def test_unwrapped_exception_is_not_a_document_failure():
    with pytest.raises(AttachmentExtractionError):
        policy.parser_failure_result(AttachmentExtractionError("unknown boundary"), filename_hint="fixture.xls")


def test_transient_windows_sharing_retries_only_read_operation(monkeypatch):
    error = PermissionError("locked")
    error.winerror = 32
    operation = Mock(side_effect=[wrapped(error), "ok"])
    monkeypatch.setattr(policy.time, "sleep", lambda _: None)
    assert policy.retry_sharing(operation, action="test") == "ok"
    assert operation.call_count == 2


def test_qdrant_read_retry_does_not_change_operation(monkeypatch):
    monkeypatch.setattr(qdrant_read.time, "sleep", lambda _: None)
    operation = Mock(side_effect=[ResponseHandlingException(httpx.ReadTimeout("lost")), 42])
    events = []
    assert qdrant_read.retry_qdrant_read(operation, action="test", on_retry=events.append) == 42
    assert operation.call_count == 2
    assert len(events) == 1


def test_qdrant_invalid_response_never_retried(monkeypatch):
    operation = Mock(side_effect=ResponseHandlingException(ValueError("invalid response")))
    with pytest.raises(ResponseHandlingException):
        qdrant_read.retry_qdrant_read(operation, action="test")
    operation.assert_called_once()


def test_db_read_retry_is_bounded_and_fresh(monkeypatch):
    monkeypatch.setattr(db_read.time, "sleep", lambda _: None)
    operation = Mock(side_effect=[PoolTimeout("pool"), 9])
    assert db_read.retry_database_read(operation, action="test") == 9
    assert operation.call_count == 2
    operation = Mock(side_effect=OperationalError("select", {}, Exception("offline")))
    with pytest.raises(OperationalError):
        db_read.retry_database_read(operation, action="test")
    assert operation.call_count == 4


def test_database_integrity_error_never_retried():
    operation = Mock(side_effect=IntegrityError("select", {}, Exception("integrity")))
    with pytest.raises(IntegrityError):
        db_read.retry_database_read(operation, action="test")
    operation.assert_called_once()


def test_embedding_recovers_before_index_writes(monkeypatch):
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)
    call = Mock(side_effect=[embeddings.EmbeddingServiceUnavailable("offline"), [[1.0, 0.0]]])
    monkeypatch.setattr(worker, "embed_texts", call)
    monkeypatch.setattr(worker, "embedding_service_status", lambda **kw: {"status": "ready", "model": "expected"})
    assert worker._embed_with_recovery(["fixture"], settings=SimpleNamespace(embedding_model="expected")) == [[1.0, 0.0]]
    assert call.call_count == 2


def test_embedding_model_change_is_fatal(monkeypatch):
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)
    call = Mock(side_effect=embeddings.EmbeddingServiceUnavailable("offline"))
    monkeypatch.setattr(worker, "embed_texts", call)
    monkeypatch.setattr(worker, "embedding_service_status", lambda **kw: {"status": "ready", "model": "other"})
    with pytest.raises(worker.AttachmentIntegrityError, match="model changed"):
        worker._embed_with_recovery(["fixture"], settings=SimpleNamespace(embedding_model="expected"))
    call.assert_called_once()


def _extract(host, path, filename):
    return host.extract(path, filename_hint=filename, max_bytes=100000,
                        max_chars=10000, supported_extensions={".txt"})


def test_real_parser_host_roundtrip_and_reuse(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_text("Test Cyrillic: \u041f\u0440\u0438\u0432\u0435\u0442", encoding="utf-8")
    with ParserHost(30) as host:
        first = _extract(host, path, "sample.txt")
        assert first.status == "extracted"
        assert "\u041f\u0440\u0438\u0432\u0435\u0442" in first.text
        process = host._process
        second = _extract(host, path, "sample.txt")
        assert second == first
        assert host._process is process
    assert process.poll() is not None


def _fake_command(script):
    # Avoid Windows venv redirector for the synthetic process as well.
    ready = 'import os,json; print(json.dumps({"ready":True,"pid":os.getpid()}),flush=True)\n'
    return [getattr(sys, "_base_executable", sys.executable), "-S", "-u", "-c", ready + script]


def test_parser_timeout_kills_only_owned_reader_and_next_document_continues(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"fixture")
    script = """
import json, sys, time
for line in sys.stdin:
    r = json.loads(line)
    if r["filename_hint"] == "slow.txt":
        time.sleep(120)
    sys.stderr.write("parser diagnostic\\n")
    sys.stderr.flush()
    print(json.dumps({"id": r["id"], "result": {"status": "extracted", "text": "ok",
        "method": "test", "metadata": {}, "error": None}}), flush=True)
"""
    with ParserHost(2, _command=_fake_command(script)) as host:
        timed_out = _extract(host, path, "slow.txt")
        assert timed_out.status == "deferred"
        assert timed_out.metadata["parser_error"] == "ParserTimeout"
        assert host._process is None
        next_result = _extract(host, path, "fast.txt")
        assert next_result.status == "extracted" and next_result.text == "ok"
    assert path.read_bytes() == b"fixture"


def test_unknown_parser_process_exit_is_not_marked_corrupt(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"fixture")
    with ParserHost(10, _command=_fake_command("import sys; sys.stdin.readline(); sys.exit(7)")) as host:
        with pytest.raises(ParserHostError, match="exited without result"):
            _extract(host, path, "sample.txt")


def test_parser_protocol_wrong_id_is_fatal(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"fixture")
    with ParserHost(10, _command=_fake_command(
        "import sys; sys.stdin.readline(); print('{\"id\":\"wrong\"}', flush=True)",
    )) as host:
        with pytest.raises(ParserHostError, match="does not match"):
            _extract(host, path, "sample.txt")


@pytest.mark.parametrize("exact_count", [1, 2])
def test_index_check_confirms_approximate_mismatch_and_preserves_real_failure(monkeypatch, exact_count):
    row = SimpleNamespace(id=uuid.uuid4(), source_id=uuid.uuid4(),
                          source_type="attachment", qdrant_point_id=uuid.uuid4())
    session = Mock()
    session.scalar.return_value = 1
    session.execute.return_value.all.return_value = [row]
    monkeypatch.setattr(index_admin, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(index_admin, "get_settings", lambda: SimpleNamespace(qdrant_collection="test"))
    client = Mock()
    client.collection_exists.return_value = True
    client.get_collection.return_value = SimpleNamespace(points_count=2)
    client.retrieve.return_value = [SimpleNamespace(id=row.qdrant_point_id, payload={
        "chunk_id": str(row.id), "source_id": str(row.source_id), "source_type": row.source_type,
    })]
    client.count.return_value = SimpleNamespace(count=exact_count)
    monkeypatch.setattr(index_admin, "get_qdrant_client", lambda **kw: client)
    result = CliRunner().invoke(index_admin.app, ["check", "--sample-size", "1"])
    value = json.loads(result.output)
    assert value["ok"] is (exact_count == 1)
    assert value["count_delta"] == exact_count - 1
    assert result.exit_code == (0 if exact_count == 1 else 1)
    assert client.count.call_args.kwargs["exact"] is True


def test_parser_startup_timeout_is_not_a_document_deferral(tmp_path, monkeypatch):
    from apps.attachment_processor import parser_host
    monkeypatch.setattr(parser_host, "STARTUP_TIMEOUT_SECONDS", 1)
    path = tmp_path / "sample.txt"
    path.write_bytes(b"fixture")
    command = [getattr(sys, "_base_executable", sys.executable), "-S", "-u", "-c", "import time; time.sleep(120)"]
    with ParserHost(2, _command=command) as host:
        with pytest.raises(ParserHostError, match="startup timed out"):
            _extract(host, path, "sample.txt")
        assert host._process is None
