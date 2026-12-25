"""Restore cell hyperlink metadata to pandas-rendered spreadsheet tables."""

import posixpath
from typing import BinaryIO

from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET
from openpyxl.utils.cell import range_boundaries

from .._archive import open_archive
from ._xlsx_images import _NS, _REL_ID, _relationships


def read_cell_hyperlinks(
    file_stream: BinaryIO,
) -> dict[str, dict[tuple[int, int], str]]:
    """Read hyperlink relationships without loading or following their targets."""
    links: dict[str, dict[tuple[int, int], str]] = {}
    with open_archive(file_stream) as archive:
        workbook = _relationships(archive, "", "officeDocument")
        workbook_part = next(iter(workbook.values()), None)
        if workbook_part is None:
            return links
        sheets = ET.fromstring(archive.read_bytes(workbook_part))
        sheet_parts = _relationships(archive, workbook_part, "worksheet")
        names = set(archive.namelist())
        for sheet in sheets.findall("s:sheets/s:sheet", _NS):
            sheet_part = sheet_parts.get(sheet.get(_REL_ID, ""))
            if sheet_part is None:
                continue
            directory, filename = posixpath.split(sheet_part)
            rels_part = posixpath.join(directory, "_rels", filename + ".rels")
            if rels_part not in names:
                continue
            relationships = ET.fromstring(archive.read_bytes(rels_part))
            targets = {
                rel.attrib["Id"]: rel.attrib["Target"]
                for rel in relationships
                if rel.get("TargetMode") == "External"
                and rel.attrib["Type"].endswith("/hyperlink")
                and rel.get("Target")
            }
            if not targets:
                continue
            worksheet = ET.fromstring(archive.read_bytes(sheet_part))
            cell_links: dict[tuple[int, int], str] = {}
            for link in worksheet.findall("s:hyperlinks/s:hyperlink", _NS):
                target = targets.get(link.get(_REL_ID, ""))
                if not target:
                    continue
                try:
                    col, row, end_col, end_row = range_boundaries(link.get("ref", ""))
                except ValueError:
                    continue
                # A single cell is mapped to its original table coordinate.
                # Range-level hyperlinks would need separate range semantics.
                if col and row and col == end_col and row == end_row:
                    cell_links[row, col] = target
            if cell_links:
                links[sheet.attrib["name"]] = cell_links
    return links


def add_cell_hyperlinks(html: str, links: dict[tuple[int, int], str]) -> str:
    if not links:
        return html
    soup = BeautifulSoup(html, "html.parser")
    # With read_excel's default header=0, the first Excel row is the HTML
    # header. Every following row and column is positional, including blanks.
    rows = [
        soup.select("table > thead > tr > th"),
        *[
            row.find_all("td", recursive=False)
            for row in soup.select("table > tbody > tr")
        ],
    ]
    for (row, col), target in links.items():
        if row > len(rows) or col > len(rows[row - 1]):
            continue
        cell = rows[row - 1][col - 1]
        anchor = soup.new_tag("a", href=target)
        for child in list(cell.contents):
            anchor.append(child.extract())
        cell.append(anchor)
    # HtmlConverter handles URI filtering and Markdown escaping as for HTML.
    return str(soup)
