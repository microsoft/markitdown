"""CSV converter: encoding detection and edge cases.

Tests run against the committed baseline. charset_normalizer is known to
misdetect EUC-JP encoded Japanese text as Big5 (Chinese), so the euc-jp
tests below fail on the baseline and document the bug:

    tests/test_csv_encoding.py::test_csv_euc_jp_end_to_end
    tests/test_csv_encoding.py::test_csv_euc_jp_produces_a_table_not_mojibake

Reproduction (PowerShell, from packages/markitdown):
    python -c "
    import io, sys
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')
    from markitdown import MarkItDown, StreamInfo
    md = MarkItDown(enable_plugins=False)
    jp = '名前,年齢\n田中,30\n佐藤,25'.encode('euc-jp')
    print(repr(md.convert_stream(io.BytesIO(jp), stream_info=StreamInfo(extension='.csv')).markdown))
    "
"""

import io

import pytest

from markitdown import MarkItDown, StreamInfo
from markitdown.converters._csv_converter import CsvConverter

JP_TEXT = "名前,年齢\n田中,30\n佐藤,25"
JP_TABLE = "| 名前 | 年齢 |\n| --- | --- |\n| 田中 | 30 |\n| 佐藤 | 25 |"


@pytest.fixture(scope="module")
def markitdown() -> MarkItDown:
    return MarkItDown(enable_plugins=False)


def _convert_csv_stream(
    markitdown: MarkItDown, data: bytes, charset: str | None = None
) -> str:
    return (
        markitdown.convert_stream(
            io.BytesIO(data),
            stream_info=StreamInfo(extension=".csv", charset=charset),
        )
        .markdown
    )


# --- Happy paths ---


def test_csv_utf_8_end_to_end(markitdown: MarkItDown) -> None:
    output = _convert_csv_stream(markitdown, b"name,age\nAlice,30\n")
    assert "Alice" in output
    assert "30" in output


def test_csv_cp1252_end_to_end(markitdown: MarkItDown) -> None:
    # charset_normalizer may guess cp1250 for cp1252 bytes ('naïve' can come
    # back as 'naďve'); 'café' and 'français' survive.
    output = _convert_csv_stream(
        markitdown, "café, naïve\nfrançais,español".encode("cp1252")
    )
    assert "café" in output
    assert "français" in output


def test_csv_cp932_end_to_end(markitdown: MarkItDown) -> None:
    output = _convert_csv_stream(markitdown, JP_TEXT.encode("cp932"))
    assert "田中" in output
    assert "佐藤" in output


def test_csv_iso_2022_jp_end_to_end(markitdown: MarkItDown) -> None:
    output = _convert_csv_stream(markitdown, JP_TEXT.encode("iso-2022-jp"))
    assert "田中" in output
    assert "佐藤" in output


def test_csv_euc_jp_end_to_end(markitdown: MarkItDown) -> None:
    # BUG: charset_normalizer detects EUC-JP as Big5 and the converter emits
    # mojibake ('| 抩蟆 | ヵ昦 |') instead of the Japanese source.
    output = _convert_csv_stream(markitdown, JP_TEXT.encode("euc-jp"))
    assert "田中" in output
    assert "佐藤" in output


def test_csv_euc_jp_produces_a_table_not_mojibake(markitdown: MarkItDown) -> None:
    output = _convert_csv_stream(markitdown, JP_TEXT.encode("euc-jp"))
    # Guard: the detected-as-Big5 decode emits CJK mojibake such as '抩蟆'.
    assert "抩蟆" not in output
    assert output.startswith("| 名前 | 年齢 |")


def test_csv_declared_euc_jp_charset_end_to_end(markitdown: MarkItDown) -> None:
    # An explicit charset is respected and decodes correctly.
    output = _convert_csv_stream(markitdown, JP_TEXT.encode("euc-jp"), charset="euc-jp")
    assert output == JP_TABLE


# --- Edge cases and invalid inputs ---


def test_csv_converter_unknown_charset_raises() -> None:
    converter = CsvConverter()
    with pytest.raises(LookupError):
        converter.convert(
            io.BytesIO(b"name,age\n"),
            StreamInfo(extension=".csv", charset="bogus-encoding"),
        )


def test_csv_invalid_bytes_do_not_crash(markitdown: MarkItDown) -> None:
    # Arbitrary bytes must not raise; output is always a string.
    result = _convert_csv_stream(markitdown, b"\xff\xfe\x00\x01\x80\xffgarbage")
    assert isinstance(result, str)


def test_csv_empty_input_returns_empty_markdown(markitdown: MarkItDown) -> None:
    assert _convert_csv_stream(markitdown, b"\n\n\n") == ""
