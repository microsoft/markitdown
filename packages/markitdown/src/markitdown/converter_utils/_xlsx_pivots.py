"""Find pivot output ranges that have no saved worksheet values."""

import re
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree as ET
from openpyxl.utils.cell import (
    column_index_from_string,
    coordinate_from_string,
    range_boundaries,
)
from openpyxl.utils.exceptions import CellCoordinatesException

from .._archive import ArchiveReader
from ._xlsx_images import _NS, _REL_ID, _relationships


def _code(value: str) -> str:
    value = re.sub(r"[\r\n]+", " ", value)
    fence = "`" * (max((len(run) for run in re.findall(r"`+", value)), default=0) + 1)
    return f"{fence} {value} {fence}"


def _saved_cells(root):
    cells = []
    for cell in root.findall("s:sheetData/s:row/s:c", _NS):
        value = cell.find("s:v", _NS)
        inline = cell.find("s:is", _NS)
        if not (
            (value is not None and value.text)
            or (inline is not None and "".join(inline.itertext()))
        ):
            continue
        try:
            column, row = coordinate_from_string(cell.attrib["r"])
            cells.append((column_index_from_string(column), row))
        except (KeyError, ValueError, CellCoordinatesException):
            # A value without a usable coordinate cannot safely establish an empty range.
            return None
    return cells


def empty_pivot_notices(archive: ArchiveReader) -> dict[str, list[str]]:
    """Read bounded OOXML parts; do not infer why an output range is empty."""
    notices: dict[str, list[str]] = {}
    try:
        workbook_parts = _relationships(archive, "", "officeDocument")
        if not workbook_parts:
            return notices
        workbook_part = next(iter(workbook_parts.values()))
        workbook = ET.fromstring(archive.read_bytes(workbook_part))
        sheet_parts = _relationships(archive, workbook_part, "worksheet")
    except (KeyError, ParseError):
        return notices
    for sheet in workbook.findall("s:sheets/s:sheet", _NS):
        sheet_part = sheet_parts.get(sheet.get(_REL_ID, ""))
        sheet_name = sheet.get("name")
        if not sheet_part or not sheet_name:
            continue
        try:
            pivots = _relationships(archive, sheet_part, "pivotTable")
            if not pivots:
                continue
            cells = _saved_cells(ET.fromstring(archive.read_bytes(sheet_part)))
        except (KeyError, ParseError):
            continue
        if cells is None:
            continue
        for pivot_part in pivots.values():
            try:
                pivot = ET.fromstring(archive.read_bytes(pivot_part))
            except (KeyError, ParseError):
                continue
            location = pivot.find("s:location", _NS)
            name = pivot.get("name")
            ref = location.get("ref") if location is not None else None
            if not name or not ref:
                continue
            try:
                min_col, min_row, max_col, max_row = range_boundaries(ref)
            except ValueError:
                continue
            if (
                None in (min_col, min_row, max_col, max_row)
                or min_col > max_col
                or min_row > max_row
            ):
                continue
            if any(
                min_col <= col <= max_col and min_row <= row <= max_row
                for col, row in cells
            ):
                continue
            source = None
            try:
                cache_parts = _relationships(
                    archive, pivot_part, "pivotCacheDefinition"
                )
                if cache_parts:
                    cache = ET.fromstring(
                        archive.read_bytes(next(iter(cache_parts.values())))
                    )
                    source_node = cache.find("s:cacheSource/s:worksheetSource", _NS)
                    if source_node is not None:
                        source = source_node.get("sheet")
            except (KeyError, ParseError):
                pass
            message = (
                f"Pivot table {_code(name)} has no saved cell values in {_code(ref)}"
            )
            if source:
                message += f" (source: {_code(source)})"
            notices.setdefault(sheet_name, []).append(message + ".")
    return notices
