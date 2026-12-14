import io
import re
import sys
import zipfile
from contextlib import contextmanager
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


def _read_excel_sheets(stream: BinaryIO, engine: str) -> dict[str, Any]:
    """Read every sheet, keeping text cells as text.

    By default pandas parses a text cell that looks numeric into a number, so a
    ZIP code "02134" becomes 2134 and "+15551234" becomes 15551234. Reading as
    object keeps the value each cell holds; infer_objects() then restores the
    usual column dtypes for genuinely numeric, boolean and date columns.

    pandas' missing-value markers are unchanged: text such as "NA", "N/A",
    "NULL" or "nan" in a data cell is still read as missing, as before.
    """
    start_pos = stream.tell()
    sheets = pd.read_excel(stream, sheet_name=None, engine=engine, dtype=object)
    for name, sheet in sheets.items():
        if _may_have_renamed_duplicates(sheet.columns):
            stream.seek(start_pos)
            sheet.columns = _restore_header(
                sheet.columns, _read_header_row(stream, engine, name)
            )
    return {name: sheet.infer_objects() for name, sheet in sheets.items()}


# pandas renames a repeated header ("Total", "Total") to "Total", "Total.1", and
# pandas 2 removed the option to turn that off.
_RENAMED_DUPLICATE = re.compile(r"^(.*)\.\d+$", re.DOTALL)


def _may_have_renamed_duplicates(columns: Any) -> bool:
    names = {str(column) for column in columns}
    for column in columns:
        match = _RENAMED_DUPLICATE.match(str(column))
        if match and match.group(1) in names:
            return True
    return False


def _read_header_row(stream: BinaryIO, engine: str, sheet_name: str) -> list[Any]:
    """Read only the sheet's first row, as the cells hold it.

    NA parsing is off so header text such as "NA", "N/A" or "NULL" stays text;
    blank cells come back as "".
    """
    raw = pd.read_excel(
        stream,
        sheet_name=sheet_name,
        engine=engine,
        dtype=object,
        header=None,
        nrows=1,
        na_filter=False,
    )
    return list(raw.iloc[0]) if len(raw) else []


def _restore_header(columns: Any, first_row: list[Any]) -> list[Any]:
    """Take the header text from the sheet's first row.

    A blank header cell keeps the name pandas gave it ("Unnamed: 3"), so only the
    renamed duplicates change. The first row can be narrower than the sheet when
    its trailing cells are empty.
    """
    restored = []
    for index, column in enumerate(columns):
        value = first_row[index] if index < len(first_row) else ""
        restored.append(column if _is_blank(value) else value)
    return restored


def _is_blank(value: Any) -> bool:
    return (
        value is None
        or (isinstance(value, str) and value == "")
        or (isinstance(value, float) and value != value)
    )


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
                sheets = _read_excel_sheets(file_stream, "openpyxl")
            except TypeError as exc:
                if "showZeroes" not in str(exc):
                    raise
                repaired_stream = _repair_sheetview_show_zeroes(file_stream, start_pos)
                sheets = _read_excel_sheets(repaired_stream, "openpyxl")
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
            images = None
            if type(self)._image_to_html is not XlsxConverter._image_to_html:
                from ..converter_utils._xlsx_images import _XlsxImages

                images = _XlsxImages(workbook_stream)

            for s in sheets:
                md_content += f"## {s}\n"
                html_content = sheets[s].to_html(index=False)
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

        sheets = _read_excel_sheets(file_stream, "xlrd")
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
