"""Corrupted binary files must not succeed via PlainTextConverter fallback (#3044)."""

from io import BytesIO

import pytest

from markitdown import FileConversionException, MarkItDown, StreamInfo


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("notapdf.pdf", b"%PDF-1.4 this is not really a pdf"),
        ("fake.xlsx", b"not a zip file at all"),
        ("fake.docx", b"not a zip file at all"),
    ],
)
def test_corrupted_binary_does_not_fallback_to_plaintext(filename: str, payload: bytes) -> None:
    md = MarkItDown()
    with pytest.raises(FileConversionException) as exc_info:
        md.convert_stream(
            BytesIO(payload),
            stream_info=StreamInfo(extension="." + filename.rsplit(".", 1)[-1], filename=filename),
        )
    assert exc_info.value.attempts
    assert any(
        type(attempt.converter).__name__ in {"PdfConverter", "XlsxConverter", "DocxConverter"}
        for attempt in exc_info.value.attempts
    )


def test_real_plaintext_still_converts() -> None:
    md = MarkItDown()
    result = md.convert_stream(
        BytesIO(b"hello markitdown\n"),
        stream_info=StreamInfo(extension=".txt", filename="notes.txt", mimetype="text/plain"),
    )
    assert "hello markitdown" in result.text_content
