"""Pivot output ranges can be present without materialized cells."""

import io
import zipfile

import openpyxl
import pytest
from defusedxml.common import EntitiesForbidden
from defusedxml import ElementTree as ET
from openpyxl.pivot.cache import (
    CacheDefinition,
    CacheField,
    CacheSource,
    WorksheetSource,
)
from openpyxl.pivot.table import Location, TableDefinition

from markitdown import ArchiveLimits, StreamInfo
from markitdown.converters import XlsxConverter
from markitdown.converter_utils._xlsx_pivots import _saved_cells


def _workbook(*, value=None, pivot=True, ref="A3:B7", source_name="SourceData"):
    workbook = openpyxl.Workbook()
    source = workbook.active
    source.title = source_name
    source.append(["Region", "Revenue"])
    source.append(["North", 10])
    summary = workbook.create_sheet("Summary")
    summary["A1"] = "Revenue by region"
    if value is not None:
        summary["A3"] = value
    if pivot:
        cache = CacheDefinition(
            cacheSource=CacheSource(
                type="worksheet",
                worksheetSource=WorksheetSource(ref="A1:B2", sheet=source_name),
            ),
            cacheFields=[CacheField(name="Region"), CacheField(name="Revenue")],
            recordCount=1,
        )
        table = TableDefinition(
            name="RegionRevenue",
            cacheId=1,
            dataCaption="Values",
            location=Location(
                ref=ref, firstHeaderRow=1, firstDataRow=1, firstDataCol=1
            ),
        )
        table.cache = cache
        summary.add_pivot(table)
    result = io.BytesIO()
    workbook.save(result)
    workbook.close()
    return result.getvalue()


def _convert(data):
    return (
        XlsxConverter()
        .convert(io.BytesIO(data), StreamInfo(extension=".xlsx"))
        .markdown
    )


def test_empty_pivot_output_reports_name_range_and_source():
    output = _convert(_workbook())
    assert "RegionRevenue" in output
    assert "A3:B7" in output
    assert "SourceData" in output
    assert "no saved" in output.lower()


@pytest.mark.parametrize("value", ["North", 0, False])
def test_populated_pivot_output_does_not_report_it_missing(value):
    assert "no saved" not in _convert(_workbook(value=value)).lower()


def test_ordinary_empty_sheet_has_no_pivot_notice():
    assert "no saved" not in _convert(_workbook(pivot=False)).lower()


def test_large_declared_empty_range_is_handled_without_expanding_cells():
    output = _convert(_workbook(ref="A3:XFD1048576"))
    assert "no saved" in output.lower()


def test_missing_pivot_cache_does_not_prevent_the_sheet_from_converting():
    source = zipfile.ZipFile(io.BytesIO(_workbook()))
    output = io.BytesIO()
    with source, zipfile.ZipFile(output, "w") as target:
        for entry in source.infolist():
            if not entry.filename.startswith("xl/pivotCache/"):
                target.writestr(entry, source.read(entry))
    markdown = _convert(output.getvalue())
    assert "RegionRevenue" in markdown
    assert "no saved" in markdown.lower()


def test_unreadable_pivot_metadata_does_not_prevent_sheet_conversion():
    source = zipfile.ZipFile(io.BytesIO(_workbook()))
    output = io.BytesIO()
    with source, zipfile.ZipFile(output, "w") as target:
        for entry in source.infolist():
            content = source.read(entry)
            if entry.filename == "xl/pivotTables/pivotTable1.xml":
                content = b"<broken"
            target.writestr(entry, content)
    markdown = _convert(output.getvalue())
    assert "Revenue by region" in markdown
    assert "no saved" not in markdown.lower()


def test_pivots_and_image_hook_share_archive_entry_budget():
    class ImageConverter(XlsxConverter):
        def _image_to_html(self, image_stream, stream_info, **kwargs):
            return None

    data = _workbook()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        limits = ArchiveLimits(max_entries=len(archive.infolist()))
    result = ImageConverter().convert(
        io.BytesIO(data), StreamInfo(extension=".xlsx"), archive_limits=limits
    )
    assert "RegionRevenue" in result.markdown


def test_source_name_with_backticks_stays_inside_a_code_span():
    markdown = _convert(_workbook(source_name="Data`source"))
    assert "source: `` Data`source ``" in markdown


def test_pivot_xml_entities_are_rejected():
    source = zipfile.ZipFile(io.BytesIO(_workbook()))
    output = io.BytesIO()
    with source, zipfile.ZipFile(output, "w") as target:
        for entry in source.infolist():
            content = source.read(entry)
            if entry.filename == "xl/pivotTables/pivotTable1.xml":
                content = b'<!DOCTYPE x [<!ENTITY injected "value">]><x>&injected;</x>'
            target.writestr(entry, content)
    with pytest.raises(EntitiesForbidden):
        _convert(output.getvalue())


def test_unusable_cell_coordinate_does_not_claim_the_pivot_is_empty():
    root = ET.fromstring(
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row><c r="invalid"><v>1</v></c></row></sheetData></worksheet>'
    )
    assert _saved_cells(root) is None
