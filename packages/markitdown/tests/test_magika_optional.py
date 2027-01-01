import io
from unittest.mock import MagicMock

import markitdown._markitdown as md_mod
from markitdown import MarkItDown, StreamInfo


def test_markitdown_works_without_magika(monkeypatch):
    monkeypatch.setattr(md_mod, "magika", None)
    md = MarkItDown()
    assert md._magika is None

    stream = io.BytesIO(b"<h1>Hello</h1><p>No magika needed.</p>")
    result = md.convert_stream(stream, stream_info=StreamInfo(extension=".html"))
    assert "Hello" in result.text_content
    assert "No magika needed." in result.text_content


def test_markitdown_handles_magika_init_failure(monkeypatch):
    broken_magika = MagicMock()
    broken_magika.Magika.side_effect = OSError("onnxruntime unavailable")
    monkeypatch.setattr(md_mod, "magika", broken_magika)

    md = MarkItDown()
    assert md._magika is None

    stream = io.BytesIO(b"col1,col2\n1,2\n")
    result = md.convert_stream(stream, stream_info=StreamInfo(extension=".csv"))
    assert "col1" in result.text_content


def test_markitdown_falls_back_when_identify_stream_fails():
    md = MarkItDown()
    failing_magika = MagicMock()
    failing_magika.identify_stream.side_effect = RuntimeError("magika failure")
    md._magika = failing_magika

    stream = io.BytesIO(b"Plain text fallback content.")
    guesses = md._get_stream_info_guesses(
        stream, StreamInfo(mimetype="text/plain", extension=".txt")
    )
    assert len(guesses) == 1
    assert guesses[0].extension == ".txt"
    assert guesses[0].mimetype == "text/plain"
    assert stream.tell() == 0
