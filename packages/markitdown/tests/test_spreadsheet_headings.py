"""Worksheet names containing literal Markdown heading delimiters."""

import io

import openpyxl
import pytest

from markitdown import StreamInfo
from markitdown.converters import XlsxConverter


@pytest.mark.parametrize(
    ("sheet_name", "expected_heading"),
    [
        ("Plain", "## Plain"),
        ("Budget #", r"## Budget \#"),
        ("Budget ###", r"## Budget \###"),
        ("Budget # detail", "## Budget # detail"),
        ("Q1#", "## Q1#"),
        ("###", r"## \###"),
    ],
)
def test_xlsx_keeps_literal_hashes_in_sheet_heading(sheet_name, expected_heading):
    workbook = openpyxl.Workbook()
    workbook.active.title = sheet_name
    workbook.active.append(["Year", "Target"])
    workbook.active.append([2027, 42])
    stream = io.BytesIO()
    workbook.save(stream)
    workbook.close()
    stream.seek(0)

    result = XlsxConverter().convert(stream, StreamInfo(extension=".xlsx"))

    assert result.markdown.splitlines()[0] == expected_heading
