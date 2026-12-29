import asyncio
import sys
import zipfile
from unittest.mock import Mock

import pytest
from markitdown import ArchiveLimits, PdfLimits
from mcp.server.mcpserver.exceptions import ToolError

from markitdown_mcp import __main__ as server


def test_limits_default_to_none_when_unset_or_empty(monkeypatch):
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_MEMBER_BYTES", "   ")
    monkeypatch.setenv("MARKITDOWN_PDF_MAX_TOTAL_CHARS", "")

    assert server.get_archive_limits() is None
    assert server.get_pdf_limits() is None


def test_archive_limits_parsed_from_env(monkeypatch):
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_MEMBER_BYTES", "67108864")
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_TOTAL_BYTES", "268435456")
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_ENTRIES", "500")
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_DEPTH", "4")
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_COMPRESSION_RATIO", "250.5")
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_RATIO_GRACE_BYTES", "0")

    assert server.get_archive_limits() == ArchiveLimits(
        max_member_bytes=67108864,
        max_total_bytes=268435456,
        max_entries=500,
        max_depth=4,
        max_compression_ratio=250.5,
        ratio_grace_bytes=0,
    )


def test_pdf_limits_parsed_from_env(monkeypatch):
    monkeypatch.setenv("MARKITDOWN_PDF_MAX_INPUT_BYTES", "209715200")
    monkeypatch.setenv("MARKITDOWN_PDF_MAX_CHARS_PER_PAGE", "200000")
    monkeypatch.setenv("MARKITDOWN_PDF_MAX_TOTAL_CHARS", "4000000")
    monkeypatch.setenv("MARKITDOWN_PDF_MAX_OUTPUT_CHARS", "20000000")

    assert server.get_pdf_limits() == PdfLimits(
        max_input_bytes=209715200,
        max_chars_per_page=200000,
        max_total_chars=4000000,
        max_output_chars=20000000,
    )


@pytest.mark.parametrize(
    "env_var, value",
    [
        ("MARKITDOWN_ARCHIVE_MAX_MEMBER_BYTES", "not-an-int"),
        ("MARKITDOWN_ARCHIVE_MAX_MEMBER_BYTES", "0"),
        ("MARKITDOWN_ARCHIVE_MAX_COMPRESSION_RATIO", "not-a-float"),
        ("MARKITDOWN_ARCHIVE_MAX_COMPRESSION_RATIO", "0.5"),
        ("MARKITDOWN_PDF_MAX_TOTAL_CHARS", "-10"),
    ],
)
def test_invalid_env_limit_fails_startup(monkeypatch, env_var, value):
    monkeypatch.setenv(env_var, value)
    monkeypatch.setattr(sys, "argv", ["markitdown-mcp"])

    with pytest.raises(SystemExit) as exc_info:
        server.main()

    assert exc_info.value.code == 2


def test_convert_to_markdown_passes_env_limits(monkeypatch):
    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_MEMBER_BYTES", "67108864")
    monkeypatch.setenv("MARKITDOWN_PDF_MAX_TOTAL_CHARS", "4000000")

    converter = Mock()
    converter.convert_uri.return_value = Mock(markdown="ok")
    mock_cls = Mock(return_value=converter)
    monkeypatch.setattr(server, "MarkItDown", mock_cls)

    result = asyncio.run(
        server.mcp.call_tool("convert_to_markdown", {"uri": "data:text/plain,hello"})
    )
    assert result

    kwargs = mock_cls.call_args.kwargs
    assert kwargs["archive_limits"] == ArchiveLimits(max_member_bytes=67108864)
    assert kwargs["pdf_limits"] == PdfLimits(max_total_chars=4000000)


def test_convert_to_markdown_enforces_archive_limit_from_env(tmp_path, monkeypatch):
    zip_path = tmp_path / "sample.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("note.txt", "x" * 200)

    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_MEMBER_BYTES", "50")
    with pytest.raises(ToolError):
        asyncio.run(
            server.mcp.call_tool("convert_to_markdown", {"uri": zip_path.as_uri()})
        )

    monkeypatch.setenv("MARKITDOWN_ARCHIVE_MAX_MEMBER_BYTES", "1000")
    result = asyncio.run(
        server.mcp.call_tool("convert_to_markdown", {"uri": zip_path.as_uri()})
    )
    assert "x" * 200 in str(result)
