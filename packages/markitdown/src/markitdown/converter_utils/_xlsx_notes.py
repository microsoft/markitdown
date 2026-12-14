"""Read legacy XLSX cell notes through package relationships."""

from html import escape
from typing import BinaryIO

from defusedxml import ElementTree as ET

from .._archive import open_archive
from ._xlsx_images import _NS, _REL_ID, _relationships


class _XlsxNotes:
    def __init__(self, file_stream: BinaryIO):
        self._sheets: dict[str, list[tuple[str, str]]] = {}
        with open_archive(file_stream) as archive:
            workbook = _relationships(archive, "", "officeDocument")
            workbook_part = next(iter(workbook.values()))
            sheets = ET.fromstring(archive.read_bytes(workbook_part))
            sheet_parts = _relationships(archive, workbook_part, "worksheet")
            for sheet in sheets.findall("s:sheets/s:sheet", _NS):
                sheet_part = sheet_parts.get(sheet.attrib[_REL_ID])
                if sheet_part is None:
                    continue
                name = sheet.attrib["name"]
                for part in _relationships(archive, sheet_part, "comments").values():
                    notes = ET.fromstring(archive.read_bytes(part))
                    for note in notes.findall("s:commentList/s:comment", _NS):
                        # Join direct text and rich-text runs in document order.
                        # Phonetic annotations are not part of the note text.
                        text = note.find("s:text", _NS)
                        if text is None:
                            continue
                        value = "".join(
                            item.text or ""
                            for child in text
                            for item in (
                                [child]
                                if child.tag == "{" + _NS["s"] + "}t"
                                else (
                                    child.findall("s:t", _NS)
                                    if child.tag == "{" + _NS["s"] + "}r"
                                    else []
                                )
                            )
                        )
                        self._sheets.setdefault(name, []).append(
                            (note.attrib["ref"], value)
                        )

    def to_html(self, sheet_name: str) -> str:
        items = []
        for address, value in self._sheets.get(sheet_name, []):
            location = escape(f"{sheet_name}!{address}")
            text = escape(value).replace("\n", "<br>")
            items.append(f"<li><code>{location}</code> — {text}</li>")
        if not items:
            return ""
        return "<h3>Notes in this sheet:</h3><ul>" + "".join(items) + "</ul>"
