import os
import shutil
import subprocess
import tempfile
import sys
from typing import BinaryIO, Any, Optional

from ._docx_converter import DocxConverter
from .._base_converter import DocumentConverterResult
from .._stream_info import StreamInfo
from .._exceptions import MissingDependencyException, MISSING_DEPENDENCY_MESSAGE

# Try loading optional dependencies
_dependency_exc_info = None
try:
    import mammoth  # noqa: F401
except ImportError:
    _dependency_exc_info = sys.exc_info()

ACCEPTED_MIME_TYPE_PREFIXES = [
    "application/msword",
]
ACCEPTED_FILE_EXTENSIONS = [".doc"]


class DocConverter(DocxConverter):
    """
    Converts legacy Microsoft Word DOC files to Markdown.
    Uses LibreOffice to convert .doc to .docx first, then uses the DocxConverter.
    """

    def __init__(self):
        super().__init__()
        self._libreoffice_path = self._find_libreoffice()

    def _find_libreoffice(self) -> Optional[str]:
        """Find LibreOffice executable (soffice) in common locations."""
        # Check common locations
        candidates = [
            shutil.which("soffice"),
            shutil.which("libreoffice"),
            "/opt/homebrew/bin/soffice",
            "/usr/bin/soffice",
            "/usr/bin/libreoffice",
            "/Applications/LibreOffice.app/Contents/MacOS/soffice",
            "C:\\Program Files\\LibreOffice\\program\\soffice.exe",
            "C:\\Program Files (x86)\\LibreOffice\\program\\soffice.exe",
        ]
        for candidate in candidates:
            if candidate and os.path.exists(candidate):
                return candidate
        return None

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        if extension in ACCEPTED_FILE_EXTENSIONS:
            return True

        for prefix in ACCEPTED_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return True

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        # Check dependencies
        if _dependency_exc_info is not None:
            exc_type, exc_value, exc_tb = _dependency_exc_info
            if exc_value is not None:
                raise MissingDependencyException(
                    MISSING_DEPENDENCY_MESSAGE.format(
                        converter=type(self).__name__,
                        extension=".doc",
                        feature="doc",
                    )
                ) from exc_value.with_traceback(exc_tb)
            else:
                raise MissingDependencyException(
                    MISSING_DEPENDENCY_MESSAGE.format(
                        converter=type(self).__name__,
                        extension=".doc",
                        feature="doc",
                    )
                )

        if not self._libreoffice_path:
            raise MissingDependencyException(
                f"{type(self).__name__} requires LibreOffice (soffice) to be installed. "
                "Please install LibreOffice to convert .doc files."
            )

        # Save the .doc file to a temporary file
        cur_pos = file_stream.tell()
        file_stream.seek(0)
        doc_content = file_stream.read()
        file_stream.seek(cur_pos)

        with tempfile.TemporaryDirectory() as tmpdir:
            doc_path = os.path.join(tmpdir, "input.doc")
            docx_path = os.path.join(tmpdir, "input.docx")

            # Write the .doc file
            with open(doc_path, "wb") as f:
                f.write(doc_content)

            # Convert .doc to .docx using LibreOffice
            try:
                result = subprocess.run(
                    [
                        self._libreoffice_path,
                        "--headless",
                        "--convert-to",
                        "docx",
                        doc_path,
                        "--outdir",
                        tmpdir,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if result.returncode != 0:
                    raise FileConversionException(
                        f"LibreOffice conversion failed: {result.stderr}"
                    )
            except subprocess.TimeoutExpired:
                raise FileConversionException("LibreOffice conversion timed out")
            except Exception as e:
                raise FileConversionException(f"LibreOffice conversion error: {e}")

            # Check if the .docx file was created
            if not os.path.exists(docx_path):
                raise FileConversionException("LibreOffice did not produce .docx output")

            # Convert the .docx to markdown using the parent DocxConverter
            with open(docx_path, "rb") as docx_file:
                return super().convert(docx_file, stream_info, **kwargs)


# Import here to avoid circular import
from .._exceptions import FileConversionException