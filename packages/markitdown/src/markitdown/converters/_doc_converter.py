from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO

from .._base_converter import DocumentConverter, DocumentConverterResult
from .._exceptions import MISSING_DEPENDENCY_MESSAGE, MissingDependencyException
from .._stream_info import StreamInfo
from ._docx_converter import DocxConverter


class DocConverter(DocumentConverter):
    """Convert binary Word 97–2003 documents through the DOCX renderer."""

    def accepts(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> bool:
        mimetype = (stream_info.mimetype or "").partition(";")[0].strip().lower()
        extension = (stream_info.extension or "").lower()
        return extension == ".doc" or mimetype == "application/msword"

    def convert(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> DocumentConverterResult:
        try:
            import doc2docx
        except ImportError as exc:
            raise MissingDependencyException(
                MISSING_DEPENDENCY_MESSAGE.format(
                    converter=type(self).__name__, extension=".doc", feature="doc"
                )
            ) from exc

        # msdoc2docx requires paths. Keep both files private to this conversion,
        # even when the input is a local file with an adjacent .docx.
        with TemporaryDirectory() as directory:
            source = Path(directory) / "input.doc"
            target = source.with_suffix(".docx")
            with source.open("wb") as output:
                copyfileobj(file_stream, output)
            doc2docx.convert(source, target)
            with target.open("rb") as docx:
                return DocxConverter().convert(
                    docx, StreamInfo(extension=".docx"), **kwargs
                )
