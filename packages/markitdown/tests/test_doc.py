"""Legacy Word (.doc) conversion."""

import io
from pathlib import Path

import pytest

from markitdown import MarkItDown, StreamInfo
from markitdown.converters import DocConverter
from markitdown.converters._doc_converter import _extract_doc_text

TEST_FILE = Path(__file__).parent / "test_files" / "test.doc"


def test_doc_conversion():
    result = MarkItDown().convert(str(TEST_FILE))
    assert "Hello legacy Word." in result.markdown
    assert "Second paragraph with café." in result.markdown


def test_doc_accepts_extension_and_mimetype():
    converter = DocConverter()
    assert converter.accepts(io.BytesIO(), StreamInfo(extension=".doc"))
    assert converter.accepts(
        io.BytesIO(), StreamInfo(mimetype="application/msword")
    )
    assert not converter.accepts(io.BytesIO(), StreamInfo(extension=".docx"))


def test_doc_invalid_stream():
    with pytest.raises(ValueError):
        _extract_doc_text(b"\x00" * 500, b"")
