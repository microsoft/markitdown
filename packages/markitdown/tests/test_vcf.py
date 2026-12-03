import io

import pytest

from markitdown import MarkItDown, StreamInfo
from markitdown.converters import VcfConverter
from markitdown.converters._vcf_converter import _escape_table_cell


HEADER = "\t".join(
    ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"]
)


def convert_vcf(data: bytes, *, charset: str | None = "utf-8") -> str:
    result = MarkItDown(enable_plugins=False).convert_stream(
        io.BytesIO(data),
        stream_info=StreamInfo(extension=".vcf", charset=charset),
    )
    return result.markdown


@pytest.mark.parametrize(
    "stream_info",
    [
        StreamInfo(extension=".VCF"),
        StreamInfo(mimetype="text/vcf"),
        StreamInfo(mimetype="application/vcf"),
        StreamInfo(mimetype="text/x-vcf; charset=utf-8"),
    ],
)
def test_accepts_vcf_extension_and_mime(stream_info: StreamInfo) -> None:
    assert VcfConverter().accepts(io.BytesIO(b""), stream_info)


def test_metadata_header_and_variant_without_samples() -> None:
    content = (
        "##fileformat=VCFv4.2\n"
        '##INFO=<ID=DP,Number=1,Type=Integer,Description="Read depth">\n'
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t123\t.\tA\tC,G\t99\tPASS\tDP=20;FLAG\n"
    )

    result = convert_vcf(content.encode())

    assert "## Metadata" in result
    assert "##fileformat=VCFv4.2" in result
    assert '##INFO=<ID=DP,Number=1,Type=Integer,Description="Read depth">' in result
    assert "| CHROM | POS | ID | REF | ALT | QUAL | FILTER | INFO |" in result
    assert "| 1 | 123 | . | A | C,G | 99 | PASS | DP=20;FLAG |" in result


def test_variant_with_format_and_samples_preserves_values() -> None:
    content = (
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2\n"
        "chr1\t42\trs1\tA\tT\t.\tPASS\tAF=0.5\tGT:DP\t0/1:3\t1/1:4\n"
    )

    result = convert_vcf(content.encode())

    assert "| chr1 | 42 | rs1 | A | T | . | PASS | AF=0.5 | GT:DP | 0/1:3 | 1/1:4 |" in result


def test_empty_fields_are_preserved_as_empty_table_cells() -> None:
    content = (
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t\t.\t\tC\t\t.\t\n"
    )

    result = convert_vcf(content.encode())

    assert "| 1 |  | . |  | C |  | . |  |" in result


def test_pipe_and_line_breaks_are_escaped_in_table_cells() -> None:
    content = (
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t1\tid|2\tA\tC\t.\tPASS\tNote=line1|x\n"
    )

    result = convert_vcf(content.encode())

    assert "| 1 | 1 | id\\|2 | A | C | . | PASS | Note=line1\\|x |" in result
    assert len(result.splitlines()) >= 3
    assert _escape_table_cell("line1\nline2\r\nline3\rlast") == (
        "line1 line2 line3 last"
    )


def test_empty_file_returns_empty_markdown() -> None:
    assert convert_vcf(b"") == ""


def test_metadata_only_file_has_clear_failure() -> None:
    with pytest.raises(ValueError, match="missing a #CHROM header"):
        VcfConverter().convert(
            io.BytesIO(b"##fileformat=VCFv4.2\n"),
            StreamInfo(extension=".vcf", charset="utf-8"),
        )


def test_header_only_file_returns_table() -> None:
    result = convert_vcf(
        (f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n").encode()
    )

    assert result.startswith("| CHROM | POS | ID | REF | ALT | QUAL | FILTER | INFO |")
    assert "| --- |" in result


@pytest.mark.parametrize(
    "content,error",
    [
        ("#CHROM\tPOS\n", "fewer than 8 fixed columns"),
        ("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tWRONG\n", "fixed #CHROM columns"),
        (
            f"{HEADER}\n"
            "1\t1\t.\tA\tC\t99\tPASS\n",
            "Line 2: expected 8 tab-separated fields, found 7",
        ),
        (
            f"{HEADER}\n"
            "1\t1\t.\tA\tC\t99\tPASS\tDP=1\textra\n",
            "Line 2: expected 8 tab-separated fields, found 9",
        ),
    ],
)
def test_malformed_vcf_reports_line_and_structure(content: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        VcfConverter().convert(
            io.BytesIO(content.encode()),
            StreamInfo(extension=".vcf", charset="utf-8"),
        )


def test_markitdown_convert_stream_uses_registered_vcf_converter() -> None:
    content = (
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr2\t20\trsid\tG\tA\t50\tPASS\tDP=10\n"
    )

    result = MarkItDown(enable_plugins=False).convert_stream(
        io.BytesIO(content.encode()),
        stream_info=StreamInfo(extension=".vcf", charset="utf-8"),
    )

    assert "| chr2 | 20 | rsid | G | A | 50 | PASS | DP=10 |" in result.markdown
