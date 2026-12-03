import re
from typing import Any, BinaryIO

from charset_normalizer import from_bytes

from .._base_converter import DocumentConverter, DocumentConverterResult
from .._stream_info import StreamInfo


FIXED_COLUMNS = ["CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"]
ACCEPTED_MIME_TYPES = [
    "text/vcf",
    "text/vcard",
    "text/x-vcard",
    "text/x-vcf",
    "application/vcard",
    "application/x-vcard",
    "application/vcf",
]
ACCEPTED_FILE_EXTENSIONS = [".vcf"]

_PIPE_ESCAPE_RE = re.compile(r"(?<!\\)(\\*)\|")


def _escape_table_cell(value: str) -> str:
    value = _PIPE_ESCAPE_RE.sub(lambda match: match.group(1) * 2 + r"\|", value)
    return value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


class VcfConverter(DocumentConverter):
    """Converts plain-text VCF files to Markdown."""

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
        return any(mimetype == accepted or mimetype.startswith(accepted + ";") for accepted in ACCEPTED_MIME_TYPES)

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        data = file_stream.read()
        if stream_info.charset:
            content = data.decode(stream_info.charset)
        else:
            detected = from_bytes(data).best()
            content = (
                str(detected)
                if detected is not None
                else data.decode("utf-8", errors="ignore")
            )

        content = content.lstrip("\ufeff")
        if not content or content.strip() == "":
            return DocumentConverterResult(markdown="")

        lines = content.splitlines()
        metadata: list[str] = []
        header: list[str] | None = None
        header_line_number = 0

        for line_number, line in enumerate(lines, start=1):
            if line.startswith("##"):
                metadata.append(line)
                continue
            if line.startswith("#CHROM"):
                if header is not None:
                    raise ValueError(
                        f"Line {line_number}: duplicate #CHROM header"
                    )
                header = line[1:].split("\t")
                header_line_number = line_number
                continue
            if line == "" or line.strip() == "":
                continue
            if header is None:
                raise ValueError(
                    f"Line {line_number}: variant record found before #CHROM header"
                )

        if header is None:
            raise ValueError("VCF input is missing a #CHROM header")

        if len(header) < len(FIXED_COLUMNS):
            raise ValueError(
                f"Line {header_line_number}: #CHROM header has fewer than "
                f"{len(FIXED_COLUMNS)} fixed columns"
            )
        if header[: len(FIXED_COLUMNS)] != FIXED_COLUMNS:
            raise ValueError(
                f"Line {header_line_number}: fixed #CHROM columns must be "
                + ", ".join(FIXED_COLUMNS)
            )
        if len(header) > len(FIXED_COLUMNS) and header[len(FIXED_COLUMNS)] != "FORMAT":
            raise ValueError(
                f"Line {header_line_number}: column 9 must be FORMAT when sample "
                "columns are present"
            )
        if len(header) == len(FIXED_COLUMNS) + 1 and header[-1] == "FORMAT":
            raise ValueError(
                f"Line {header_line_number}: FORMAT column is present without sample columns"
            )

        sections: list[str] = []
        if metadata:
            sections.append("## Metadata")
            sections.append("")
            sections.append("```text")
            sections.extend(metadata)
            sections.append("```")

        markdown_table = [
            "| " + " | ".join(_escape_table_cell(column) for column in header) + " |",
            "| " + " | ".join(["---"] * len(header)) + " |",
        ]

        for line_number, line in enumerate(lines, start=1):
            if line_number <= header_line_number:
                continue
            if line.startswith("##") or line.startswith("#"):
                continue
            if line == "" or line.strip() == "":
                continue

            fields = line.split("\t")
            if len(fields) != len(header):
                raise ValueError(
                    f"Line {line_number}: expected {len(header)} tab-separated "
                    f"fields, found {len(fields)}"
                )

            markdown_table.append(
                "| " + " | ".join(_escape_table_cell(field) for field in fields) + " |"
            )

        if sections:
            sections.append("")
        sections.extend(markdown_table)
        return DocumentConverterResult(markdown="\n".join(sections))
