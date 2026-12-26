import io
import re
import sys
import zipfile
from contextlib import contextmanager
from html import escape as html_escape
from typing import BinaryIO, Any, Iterator, Optional
from ._html_converter import HtmlConverter
from .._base_converter import DocumentConverter, DocumentConverterResult
from .._exceptions import MissingDependencyException, MISSING_DEPENDENCY_MESSAGE
from .._stream_info import StreamInfo
from .._archive import ArchiveLimits, archive_context, open_archive

# Try loading optional (but in this case, required) dependencies
# Save reporting of any exceptions for later
_xlsx_dependency_exc_info = None
try:
    import pandas as pd
    import openpyxl  # noqa: F401
except ImportError:
    _xlsx_dependency_exc_info = sys.exc_info()

_xls_dependency_exc_info = None
try:
    import pandas as pd  # noqa: F811
    import xlrd  # noqa: F401
except ImportError:
    _xls_dependency_exc_info = sys.exc_info()

ACCEPTED_XLSX_MIME_TYPE_PREFIXES = [
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
]
ACCEPTED_XLSX_FILE_EXTENSIONS = [".xlsx"]

ACCEPTED_XLS_MIME_TYPE_PREFIXES = [
    "application/vnd.ms-excel",
    "application/excel",
]
ACCEPTED_XLS_FILE_EXTENSIONS = [".xls"]


# Some producers write the legacy attribute "showZeroes" on <sheetView>, where the
# schema calls it "showZeros". openpyxl rejects the unknown attribute outright, so the
# workbook is repaired by renaming it. The rename is confined to <sheetView> start tags.
_SHEET_VIEW_START_TAG = re.compile(rb"<sheetView(?=[\s/>])[^>]*>")
_SHOW_ZEROES_ATTRIBUTE = re.compile(rb"(?<=[\s])showZeroes(\s*=)")


@contextmanager
def _read_xlsx_sheets(
    file_stream: BinaryIO,
    *,
    archive_limits: Optional[ArchiveLimits] = None,
) -> Iterator[tuple[dict[str, Any], BinaryIO]]:
    with archive_context(archive_limits):
        start_pos = file_stream.tell()
        repaired_stream = None
        try:
            try:
                sheets = pd.read_excel(file_stream, sheet_name=None, engine="openpyxl")
            except TypeError as exc:
                if "showZeroes" not in str(exc):
                    raise
                repaired_stream = _repair_sheetview_show_zeroes(file_stream, start_pos)
                sheets = pd.read_excel(
                    repaired_stream, sheet_name=None, engine="openpyxl"
                )
            yield sheets, (
                repaired_stream if repaired_stream is not None else file_stream
            )
        finally:
            if repaired_stream is not None:
                repaired_stream.close()


def _rename_show_zeroes_attribute(data: bytes) -> bytes:
    return _SHEET_VIEW_START_TAG.sub(
        lambda match: _SHOW_ZEROES_ATTRIBUTE.sub(rb"showZeros\1", match.group(0)),
        data,
    )


def _repair_sheetview_show_zeroes(
    file_stream: BinaryIO, start_pos: int = 0
) -> io.BytesIO:
    file_stream.seek(start_pos)
    repaired_stream = io.BytesIO()

    with open_archive(file_stream) as source:
        with zipfile.ZipFile(repaired_stream, "w", zipfile.ZIP_DEFLATED) as target:
            for item in source.infolist():
                data = source.read_bytes(item)
                if (
                    item.filename.startswith("xl/worksheets/")
                    and item.filename.endswith(".xml")
                    and b"showZeroes" in data
                ):
                    data = _rename_show_zeroes_attribute(data)
                target.writestr(item, data)

    repaired_stream.seek(0)
    return repaired_stream


def _worksheet_hyperlinks(
    workbook_stream: BinaryIO,
) -> dict[str, dict[tuple[int, int], tuple[str, Any]]]:
    """Map each sheet's cell hyperlink targets to DataFrame positions.

    pandas keeps only cell values, so a link's destination (workbook metadata, not
    text) is lost before the table reaches Markdown. This reads the workbook again
    with openpyxl and returns targets and original values keyed by sheet and
    DataFrame position; row -1 is the first Excel row, used for column labels.

    Extraction is best-effort; if the workbook cannot be inspected the conversion
    falls back to the plain table it produced before.
    """
    links: dict[str, dict[tuple[int, int], tuple[str, Any]]] = {}
    workbook_stream.seek(0)
    try:
        # read_only mode does not expose cell hyperlinks, so the workbook is loaded
        # fully; the sheet values themselves still come from the pandas read above.
        workbook = openpyxl.load_workbook(workbook_stream, data_only=True)
        try:
            for worksheet in workbook.worksheets:
                sheet_links: dict[tuple[int, int], tuple[str, Any]] = {}
                # openpyxl has no public sparse-cell iterator. Iterating rows
                # materializes the bounding rectangle, so inspect loaded cells.
                for cell in worksheet._cells.values():
                    link = getattr(cell, "hyperlink", None)
                    if link is None:
                        continue
                    target = link.target or ""
                    if link.location:
                        target += f"#{link.location}"
                    if target:
                        # pandas uses Excel row 1 as headers, even when blank.
                        sheet_links[(cell.row - 2, cell.column - 1)] = (
                            str(target),
                            cell.value,
                        )
                links[worksheet.title] = sheet_links
        finally:
            workbook.close()
    except Exception:
        return {}
    finally:
        workbook_stream.seek(0)
    return links


def _dataframe_to_html(
    frame: Any, links: dict[tuple[int, int], tuple[str, Any]]
) -> str:
    """Render a sheet to HTML, turning hyperlinked cells into anchors."""
    if not links:
        return frame.to_html(index=False)

    # Modify only linked HTML cells after pandas has formatted the whole frame.
    # Casting columns to object before rendering changes unrelated float formatting.
    html_content = frame.to_html(index=False)
    row_index = -1

    def render_row(row_match: Any) -> str:
        nonlocal row_index
        column_index = 0

        def render_cell(cell_match: Any) -> str:
            nonlocal column_index
            position = (row_index, column_index)
            column_index += 1
            if position not in links:
                return cell_match.group()
            target, value = links[position]
            label = "" if value is None or pd.isna(value) else str(value)
            anchor = '<a href="{}">{}</a>'.format(
                html_escape(target, quote=True), html_escape(label or target)
            )
            return cell_match.group(1) + anchor + cell_match.group(2)

        row_html = re.sub(
            r"(<t[dh](?:\s[^>]*)?>).*?(</t[dh]>)",
            render_cell,
            row_match.group(),
            flags=re.DOTALL,
        )
        row_index += 1
        return row_html

    return re.sub(
        r"<tr(?:\s[^>]*)?>.*?</tr>", render_row, html_content, flags=re.DOTALL
    )


class XlsxConverter(DocumentConverter):
    """
    Converts XLSX files to Markdown, with each sheet presented as a separate Markdown table.
    """

    def __init__(self):
        super().__init__()
        self._html_converter = HtmlConverter()

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        if extension in ACCEPTED_XLSX_FILE_EXTENSIONS:
            return True

        for prefix in ACCEPTED_XLSX_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return True

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> DocumentConverterResult:
        # Check the dependencies
        if _xlsx_dependency_exc_info is not None:
            raise MissingDependencyException(
                MISSING_DEPENDENCY_MESSAGE.format(
                    converter=type(self).__name__,
                    extension=".xlsx",
                    feature="xlsx",
                )
            ) from _xlsx_dependency_exc_info[
                1
            ].with_traceback(  # type: ignore[union-attr]
                _xlsx_dependency_exc_info[2]
            )

        md_content = ""
        with _read_xlsx_sheets(
            file_stream, archive_limits=kwargs.pop("archive_limits", None)
        ) as (sheets, workbook_stream):
            hyperlinks = _worksheet_hyperlinks(workbook_stream)
            images = None
            if type(self)._image_to_html is not XlsxConverter._image_to_html:
                from ..converter_utils._xlsx_images import _XlsxImages

                images = _XlsxImages(workbook_stream)

            for s in sheets:
                md_content += f"## {s}\n"
                html_content = _dataframe_to_html(sheets[s], hyperlinks.get(s, {}))
                md_content += (
                    self._html_converter.convert_string(
                        html_content, **kwargs
                    ).markdown.strip()
                    + "\n\n"
                )
                if images is not None:
                    image_content = images.to_html(s, self._image_to_html, kwargs)
                    if image_content:
                        md_content += (
                            self._html_converter.convert_string(
                                image_content, **kwargs
                            ).markdown.strip()
                            + "\n\n"
                        )

        return DocumentConverterResult(markdown=md_content.strip())

    def _image_to_html(
        self,
        image_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> Optional[str]:
        """Override to render an embedded image as an HTML fragment.

        The stream is borrowed, seekable, and positioned at zero; do not close
        or retain it. StreamInfo describes the image, not the workbook. Existing
        conversion options are forwarded through kwargs.

        Return None or blank text to retain the native representation (no image
        output). Otherwise return HTML, escaping any literal text. Images appear
        after their sheet's table, in the existing worksheet image order. Linked
        images are not fetched. Hook failures propagate through the normal
        conversion failure path.
        """
        return None


class XlsConverter(DocumentConverter):
    """
    Converts XLS files to Markdown, with each sheet presented as a separate Markdown table.
    """

    def __init__(self):
        super().__init__()
        self._html_converter = HtmlConverter()

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        if extension in ACCEPTED_XLS_FILE_EXTENSIONS:
            return True

        for prefix in ACCEPTED_XLS_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return True

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> DocumentConverterResult:
        # Load the dependencies
        if _xls_dependency_exc_info is not None:
            raise MissingDependencyException(
                MISSING_DEPENDENCY_MESSAGE.format(
                    converter=type(self).__name__,
                    extension=".xls",
                    feature="xls",
                )
            ) from _xls_dependency_exc_info[
                1
            ].with_traceback(  # type: ignore[union-attr]
                _xls_dependency_exc_info[2]
            )

        sheets = pd.read_excel(file_stream, sheet_name=None, engine="xlrd")
        md_content = ""
        for s in sheets:
            md_content += f"## {s}\n"
            html_content = sheets[s].to_html(index=False)
            md_content += (
                self._html_converter.convert_string(
                    html_content, **kwargs
                ).markdown.strip()
                + "\n\n"
            )

        return DocumentConverterResult(markdown=md_content.strip())
