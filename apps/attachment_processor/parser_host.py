"""Reusable read-only parser subprocess with a per-document deadline.

The child never opens a DB session or calls Qdrant/embedding services.
A timeout only terminates this owned child, never a document writer.
This is process isolation for reliability, not a security sandbox.
"""
from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import traceback
import uuid
from dataclasses import asdict
from pathlib import Path

import structlog

from apps.attachment_processor.extraction_policy import extract_for_index
from packages.processing.attachments import ExtractionResult, extract_attachment

logger = structlog.get_logger(__name__)
DEFAULT_PARSER_TIMEOUT_SECONDS = 600


class ParserHostError(RuntimeError):
    """Parser process/protocol/system failure; not a document rejection."""


def _encode(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"


def _child_main() -> int:
    protocol = sys.stdout.buffer
    # Third-party parser diagnostics must never enter the response stream.
    sys.stdout = sys.stderr
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
            result = extract_for_index(
                extract_attachment, Path(request["path"]),
                max_bytes=request["max_bytes"], max_chars=request["max_chars"],
                supported_extensions=set(request["supported_extensions"]),
                filename_hint=request["filename_hint"],
            )
            response = {"id": request["id"], "result": asdict(result)}
            protocol.write(_encode(response))
            protocol.flush()
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            # Do not keep a parser with an infrastructure/protocol failure.
            protocol.write(_encode({
                "id": request.get("id") if isinstance(locals().get("request"), dict) else None,
                "fatal": {"type": type(exc).__name__, "message": str(exc)[:4000]},
            }))
            protocol.flush()
            return 1
    return 0


class ParserHost:
    def __init__(self, timeout_seconds: float = DEFAULT_PARSER_TIMEOUT_SECONDS, *, _command=None):
        if timeout_seconds <= 0:
            raise ValueError("Parser timeout must be positive")
        self.timeout_seconds = timeout_seconds
        self._command = _command or [
            sys.executable, "-u", "-m", "apps.attachment_processor.parser_host",
        ]
        self._process = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _start(self):
        if self._process is not None:
            if self._process.poll() is not None:
                code = self._process.returncode
                self.close()
                raise ParserHostError(f"Parser subprocess unexpectedly exited: {code}")
            return self._process
        self._process = subprocess.Popen(
            self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=None, shell=False,
        )
        return self._process

    def _stop(self, thread=None):
        process = self._process
        if process is None:
            return
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive():
                raise ParserHostError("Parser I/O did not stop after child termination")
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()
        self._process = None

    def close(self):
        self._stop()

    def extract(self, path: Path, *, filename_hint: str, max_bytes: int,
                max_chars: int, supported_extensions: set[str]) -> ExtractionResult:
        extension = Path(filename_hint).suffix.lower()
        # The overwhelmingly common unsupported files need no subprocess.
        if extension not in supported_extensions:
            return extract_for_index(
                extract_attachment, path, filename_hint=filename_hint,
                max_bytes=max_bytes, max_chars=max_chars,
                supported_extensions=supported_extensions,
            )
        process = self._start()
        request_id = uuid.uuid4().hex
        request = _encode({
            "id": request_id, "path": str(path), "filename_hint": filename_hint,
            "max_bytes": max_bytes, "max_chars": max_chars,
            "supported_extensions": sorted(supported_extensions),
        })
        result_queue = queue.Queue(maxsize=1)

        def exchange():
            try:
                assert process.stdin is not None and process.stdout is not None
                process.stdin.write(request)
                process.stdin.flush()
                result_queue.put(process.stdout.readline())
            except Exception as exc:
                result_queue.put(exc)

        # The deadline covers both pipe I/O and extraction. Terminating
        # the child releases a blocked reader/writer before it is reused.
        thread = threading.Thread(target=exchange, name="attachment-parser-io", daemon=True)
        thread.start()
        try:
            reply = result_queue.get(timeout=self.timeout_seconds)
        except queue.Empty:
            self._stop(thread)
            logger.warning("attachment_parser_timeout", extension=extension,
                           timeout_seconds=self.timeout_seconds)
            return ExtractionResult(
                status="deferred", text="", method=None,
                metadata={
                    "extension": extension, "parser_error": "ParserTimeout",
                    "failure_stage": "read_only_extraction", "retry_required": True,
                    "timeout_seconds": self.timeout_seconds,
                },
                error=f"Read-only parser exceeded {self.timeout_seconds:g} seconds; deferred.",
            )
        except BaseException:
            self._stop(thread)
            raise
        thread.join(timeout=5)
        if thread.is_alive():
            self._stop(thread)
            raise ParserHostError("Parser I/O thread failed to finish")
        try:
            if isinstance(reply, Exception):
                raise ParserHostError("Parser subprocess communication failed") from reply
            if not reply:
                raise ParserHostError(f"Parser subprocess exited without result: {process.poll()}")
            response = json.loads(reply)
            if not isinstance(response, dict) or response.get("id") != request_id:
                raise ParserHostError("Parser response does not match request")
            if "fatal" in response:
                raise ParserHostError(f"Parser infrastructure failure: {response['fatal']}")
            result = response["result"]
            if not isinstance(result, dict):
                raise ParserHostError("Invalid parser result")
            if not isinstance(result.get("status"), str) or not isinstance(result.get("text"), str) \
                    or not isinstance(result.get("metadata"), dict):
                raise ParserHostError("Invalid parser result fields")
            if len(result["text"]) > max_chars:
                raise ParserHostError("Parser exceeded extraction character limit")
            return ExtractionResult(**result)
        except Exception:
            self.close()
            raise


if __name__ == "__main__":
    sys.exit(_child_main())
