from __future__ import annotations

from types import SimpleNamespace

import pytest

from packages.processing import attachments
from packages.processing import legacy_formats


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ordinary \u041f\u0440\u0438\u0432\u0435\u0442 \U0001f600", "ordinary \u041f\u0440\u0438\u0432\u0435\u0442 \U0001f600"),
        ("A\ud83d\ude00B", "A\U0001f600B"),
        ("A\ud800B\udc00C", "A\ufffdB\ufffdC"),
        ("A\x00B", "A\ufffdB"),
        ("\ud800\ud800\udc00\udfff", "\ufffd\U00010000\ufffd"),
        ("", ""),
    ],
)
def test_repair_unicode(raw, expected):
    assert attachments._repair_unicode(raw) == expected
    assert expected.encode("utf-8").decode("utf-8") == expected


@pytest.mark.parametrize(
    ("extension", "module", "name"),
    [
        (".pdf", attachments, "_extract_pdf"),
        (".docx", attachments, "_extract_docx"),
        (".xlsx", attachments, "_extract_xlsx"),
        (".xlsm", attachments, "_extract_xlsx"),
        (".pptx", attachments, "_extract_pptx"),
        (".xls", legacy_formats, "extract_xls"),
        (".vsdx", legacy_formats, "extract_vsdx"),
        (".txt", attachments, "_extract_text_file"),
    ],
)
def test_all_extractors_return_utf8_safe_text(tmp_path, monkeypatch, extension, module, name):
    path = tmp_path / "source.bin"
    path.write_bytes(b"fixture")
    raw = attachments.ExtractionResult(
        status="extracted",
        text="A\ud83d\ude00B\ud800C",
        method="test-parser",
        metadata={"truncated": False, "page_count": 1},
    )
    monkeypatch.setattr(module, name, lambda *args: raw)
    result = attachments.extract_attachment(
        path, max_bytes=1000, max_chars=1000,
        supported_extensions={extension}, filename_hint="example" + extension,
    )
    assert result.text == "A\U0001f600B\ufffdC"
    assert result.status == raw.status and result.method == raw.method
    assert result.metadata == {**raw.metadata, "unicode_repaired": True}
    assert "unicode_repaired" not in raw.metadata
    result.text.encode("utf-8", errors="strict")


def test_pdf_page_surrogates_can_be_saved(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"fixture")
    reader = SimpleNamespace(
        is_encrypted=False,
        pages=[SimpleNamespace(extract_text=lambda: "A\ud83d\ude00B\udfffC")],
    )
    monkeypatch.setattr(attachments, "PdfReader", lambda *args: reader)
    result = attachments.extract_document(
        path, max_bytes=1000, max_chars=1000, supported_extensions={".pdf"},
    )
    out = tmp_path / "output.txt"
    out.write_text(result.text, encoding="utf-8")
    assert out.read_text(encoding="utf-8") == result.text
    assert "A\U0001f600B\ufffdC" in result.text
    assert result.metadata["unicode_repaired"] is True


def test_valid_result_unchanged():
    result = attachments.ExtractionResult(
        status="extracted", text="valid \U0001f600", method="pypdf", metadata={"truncated": False}
    )
    assert attachments._safe_extraction_result(result) is result


def test_terminal_error_sanitized_without_changing_status():
    result = attachments.ExtractionResult(
        status="corrupt", text="", method="parser", metadata={}, error="invalid \ud800"
    )
    actual = attachments._safe_extraction_result(result)
    assert actual.status == "corrupt"
    assert actual.error == "invalid \ufffd"
    assert actual.metadata == {}


def test_parser_exception_can_be_stored(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"fixture")

    def fail(*args):
        raise ValueError("invalid \udfff")

    monkeypatch.setattr(attachments, "_extract_pdf", fail)
    with pytest.raises(attachments.AttachmentExtractionError) as caught:
        attachments.extract_attachment(
            path, max_bytes=1000, max_chars=1000, supported_extensions={".pdf"},
        )
    assert "\ufffd" in str(caught.value)
    str(caught.value).encode("utf-8")
