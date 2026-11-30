"""The fast empty-row path must preserve the previous XLSX output contract."""
from __future__ import annotations

import zipfile
from datetime import date, datetime
from unittest.mock import patch

import pytest
from openpyxl import Workbook

from packages.processing import attachments


def legacy_values(row):
    values = [attachments._cell_text(value) for value in row]
    while values and not values[-1]:
        values.pop()
    return values


@pytest.mark.parametrize("row", [
    (),
    [],
    (None,) * 57,
    [None] * 57,
    (None, 0, False, " ", None),
    (None, "abc", None, date(2020, 1, 1), "  ", None),
    ("=SUM(A1:A5)", None, ""),
    (0, "", None),
    ("  ", "\t", None),
    (None, datetime(2026, 11, 30, 12, 0), 0.125, None),
    ("first", None, None, "last", None, None),
])
def test_row_values_match_legacy(row):
    assert attachments._xlsx_row_values(row) == legacy_values(row)


def test_empty_row_avoids_cell_conversion(monkeypatch):
    def unexpected(value):
        pytest.fail("Empty padding must not call _cell_text")

    monkeypatch.setattr(attachments, "_cell_text", unexpected)
    assert attachments._xlsx_row_values((None,) * 16384) == []


@pytest.mark.parametrize("dimension", ["A1:BE10001", "A1:B5", "A1:BE1000000"])
@pytest.mark.parametrize("max_chars", [40, 100000])
def test_workbook_output_preserves_dimensions_formulas_and_limits(tmp_path, dimension, max_chars):
    original = tmp_path / "original.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    sheet["A1"] = "header"
    sheet["C1"] = " trailing space "
    sheet["A3"] = 0
    sheet["B3"] = False
    sheet["C3"] = "=SUM(A1:A2)"
    sheet["E3"] = datetime(2026, 1, 1, 12, 30)
    sheet["A10000"] = "last"
    sheet["BE10001"].number_format = "0.00"
    workbook.create_sheet("Empty")
    workbook.save(original)
    workbook.close()

    # Deliberately retain or misstate the producer's dimensions. The
    # production optimization may not silently expose previously excluded
    # cells or alter row numbering, even when the declaration is wrong.
    candidate = tmp_path / "cas-object"
    from xml.etree import ElementTree

    with zipfile.ZipFile(original) as src, zipfile.ZipFile(candidate, "w") as dst:
        for member in src.infolist():
            content = src.read(member)
            if member.filename == "xl/worksheets/sheet1.xml":
                root = ElementTree.fromstring(content)
                tag = root.find("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}dimension")
                assert tag is not None
                tag.set("ref", dimension)
                content = ElementTree.tostring(root, encoding="utf-8")
            dst.writestr(member, content)

    with patch.object(attachments, "_xlsx_row_values", legacy_values):
        baseline = attachments._extract_xlsx(candidate, max_chars)
    actual = attachments._extract_xlsx(candidate, max_chars)
    assert baseline.method == actual.method == "openpyxl"
    assert actual == baseline
