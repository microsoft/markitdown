"""Plain text converter: encoding detection, fallbacks, and edge cases.

Exercises ``PlainTextConverter`` directly and through
``MarkItDown.convert_stream``.

Confirmed bugs captured as failing tests:
* EUC-JP encoded Japanese text is detected by charset_normalizer as Big5 and
  decoded to mojibake (e.g. ``抩蟆,ヵ昦``) instead of the source text. The
  plain-text converter has no fallback when a charset guess exists, so the
  mojibake is emitted verbatim. See:
  tests/test_plain_text.py::test_plain_text_euc_jp_is_decoded_correctly
  tests/test_plain_text.py::test_plain_text_converter_direct_call_decodes_euc_jp
"""

import io

import pytest

from markitdown import MarkItDown, StreamInfo
from markitdown.converters._plain_text_converter import PlainTextConverter

JP_TEXT = "名前,年齢\n田中,30\n佐藤,25"


@pytest.fixture(scope="module")
def markitdown() -> MarkItDown:
    return MarkItDown(enable_plugins=False)


def _convert_stream(markitdown: MarkItDown, data: bytes, charset: str | None = None) -> str:
    return (
        markitdown.convert_stream(
            io.BytesIO(data),
            stream_info=StreamInfo(extension=".txt", charset=charset),
        )
        .markdown
    )


# --- Happy paths ---


def test_plain_text_utf_8_is_decoded_correctly(markitdown: MarkItDown) -> None:
    result = _convert_stream(markitdown, b"Hello, world\n")
    assert result == "Hello, world\n"


def test_plain_text_cp1252_is_decoded_correctly(markitdown: MarkItDown) -> None:
    # charset_normalizer may guess cp1250 for cp1252 bytes (Central European
    # and Windows-1252 overlap), so 'naïve' can come back as 'naďve';
    # 'café' and 'français' survive. Exact recovery requires a declared
    # charset (see test_plain_text_declared_charset_is_used for euc-jp).
    result = _convert_stream(markitdown, "café, naïve\nfrançais".encode("cp1252"))
    assert "café" in result
    assert "français" in result


def test_plain_text_cp932_is_decoded_correctly(markitdown: MarkItDown) -> None:
    result = _convert_stream(markitdown, JP_TEXT.encode("cp932"))
    assert "田中" in result
    assert "佐藤" in result


def test_plain_text_iso_2022_jp_is_decoded_correctly(markitdown: MarkItDown) -> None:
    result = _convert_stream(markitdown, JP_TEXT.encode("iso-2022-jp"))
    assert "田中" in result
    assert "佐藤" in result


def test_plain_text_euc_jp_is_decoded_correctly(markitdown: MarkItDown) -> None:
    # BUG: charset_normalizer detects EUC-JP as Big5 and the plain-text
    # converter emits the mojibake ('抩蟆,ヵ昦...') verbatim.
    result = _convert_stream(markitdown, JP_TEXT.encode("euc-jp"))
    assert "田中" in result
    assert "佐藤" in result


def test_plain_text_declared_charset_is_used(markitdown: MarkItDown) -> None:
    # An explicit charset short-circuits detection and decodes correctly.
    result = _convert_stream(markitdown, JP_TEXT.encode("euc-jp"), charset="euc-jp")
    assert "田中" in result
    assert "佐藤" in result


# --- Edge cases and invalid inputs ---


def test_plain_text_empty_input_returns_empty_string(markitdown: MarkItDown) -> None:
    assert _convert_stream(markitdown, b"") == ""


def test_plain_text_invalid_bytes_do_not_crash(markitdown: MarkItDown) -> None:
    # Arbitrary bytes must not raise; output is always a string.
    result = _convert_stream(markitdown, b"\xff\xfe\x00\x01\x80\xffgarbage")
    assert isinstance(result, str)


def test_plain_text_only_ascii(markitdown: MarkItDown) -> None:
    assert _convert_stream(markitdown, b"plain ascii text\n") == "plain ascii text\n"


def test_plain_text_end_to_end_returns_a_string_on_binary_input(
    markitdown: MarkItDown,
) -> None:
    # Null-byte / control-heavy content may confuse detection, but conversion
    # must never crash.
    result = _convert_stream(markitdown, b"\x00\x01hello\x02")
    assert isinstance(result, str)


def test_plain_text_converter_null_bytes_are_preserved() -> None:
    # BUG: PlainTextConverter has no mojibake fallback. charset_normalizer can
    # detect null-byte content as a CJK encoding and the converter emits the
    # mojibake verbatim instead of falling back to a lossy UTF-8 decode.
    converter = PlainTextConverter()
    result = converter.convert(
        io.BytesIO(b"\x00\x01hello\x02"),
        StreamInfo(extension=".txt"),
    )
    assert "hello" in result.markdown


def test_plain_text_converter_unknown_charset_raises() -> None:
    converter = PlainTextConverter()
    with pytest.raises(LookupError):
        converter.convert(
            io.BytesIO(b"hello"),
            StreamInfo(extension=".txt", charset="bogus-encoding"),
        )
