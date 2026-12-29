# SPDX-FileCopyrightText: 2024-present Adam Fourney <adamfo@microsoft.com>
#
# SPDX-License-Identifier: MIT
import argparse
import os
import sys
import codecs
import io
from typing import Any, BinaryIO, Dict
from textwrap import dedent
from importlib.metadata import entry_points
from .__about__ import __version__
from ._archive import ArchiveLimits
from ._markitdown import MarkItDown, StreamInfo, DocumentConverterResult
from ._pdf_limits import PdfLimits


class _StdinReader(io.RawIOBase):
    """Borrow stdin while forcing the converter to buffer it in bounded chunks."""

    def __init__(self, stream: BinaryIO) -> None:
        super().__init__()
        self.stream = stream

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        return self.stream.read(size)


def main():
    parser = argparse.ArgumentParser(
        description="Convert various file formats to markdown.",
        prog="markitdown",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        usage=dedent("""
            SYNTAX:

                markitdown <OPTIONAL: FILENAME>
                If FILENAME is empty, markitdown reads from stdin.

            EXAMPLE:

                markitdown example.pdf

                OR

                cat example.pdf | markitdown

                OR

                markitdown < example.pdf

                OR to save to a file use

                markitdown example.pdf -o example.md

                OR

                markitdown example.pdf > example.md
            """).strip(),
    )

    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="show the version number and exit",
    )

    parser.add_argument(
        "-o",
        "--output",
        help="Output file name. If not provided, output is written to stdout.",
    )

    parser.add_argument(
        "-x",
        "--extension",
        help="Provide a hint about the file extension (e.g., when reading from stdin).",
    )

    parser.add_argument(
        "-m",
        "--mime-type",
        help="Provide a hint about the file's MIME type.",
    )

    parser.add_argument(
        "-c",
        "--charset",
        help="Provide a hint about the file's charset (e.g., UTF-8).",
    )

    cloud_group = parser.add_mutually_exclusive_group()
    cloud_group.add_argument(
        "-d",
        "--use-docintel",
        action="store_true",
        help="Use Document Intelligence to extract text instead of offline conversion. Requires a valid Document Intelligence Endpoint.",
    )

    cloud_group.add_argument(
        "--use-cu",
        "--use-content-understanding",
        action="store_true",
        dest="use_cu",
        help="Use Azure Content Understanding to extract text. Requires --cu-endpoint.",
    )

    parser.add_argument(
        "-e",
        "--endpoint",
        type=str,
        default=os.environ.get("MARKITDOWN_DOCINTEL_ENDPOINT") or None,
        help="Document Intelligence Endpoint. Required if using Document Intelligence. Defaults to the MARKITDOWN_DOCINTEL_ENDPOINT environment variable.",
    )

    parser.add_argument(
        "--cu-endpoint",
        type=str,
        default=os.environ.get("MARKITDOWN_CU_ENDPOINT") or None,
        help="Content Understanding Endpoint. Required if using --use-cu. Defaults to the MARKITDOWN_CU_ENDPOINT environment variable.",
    )

    parser.add_argument(
        "--cu-analyzer",
        type=str,
        help="Content Understanding analyzer ID. If not specified, auto-selects by file type.",
    )

    parser.add_argument(
        "--cu-file-types",
        type=str,
        help="Comma-separated list of file types to route to Content Understanding (e.g., pdf,jpeg,mp4). If omitted, all supported types are routed.",
    )

    parser.add_argument(
        "--docintel-model-id",
        type=str,
        default=None,
        help="Document Intelligence model ID (e.g., 'prebuilt-layout', 'prebuilt-invoice', or a custom model ID). Defaults to 'prebuilt-layout'.",
    )

    parser.add_argument(
        "--docintel-query-fields",
        type=str,
        default=None,
        help="Comma-separated list of field names to extract via the billable Document Intelligence queryFields add-on (OCR file types only).",
    )

    parser.add_argument(
        "--docintel-features",
        type=str,
        default=None,
        help=(
            "Comma-separated Document Intelligence analysis add-ons for OCR file types. "
            "Available values: barcodes, formulas, keyValuePairs, languages, "
            "ocrHighResolution, and styleFont. The formulas, ocrHighResolution, and "
            "styleFont incur additional charges. No add-ons are enabled by default; "
            "use 'none' to explicitly request none."
        ),
    )

    parser.add_argument(
        "-p",
        "--use-plugins",
        action="store_true",
        help="Use 3rd-party plugins to convert files. Use --list-plugins to see installed plugins.",
    )

    parser.add_argument(
        "--list-plugins",
        action="store_true",
        help="List installed 3rd-party plugins. Plugins are loaded when using the -p or --use-plugins option.",
    )

    parser.add_argument(
        "--keep-data-uris",
        action="store_true",
        help="Keep data URIs (like base64-encoded images) in the output. By default, data URIs are truncated.",
    )

    archive_defaults = ArchiveLimits()
    archive_group = parser.add_argument_group("archive limits")
    archive_group.add_argument(
        "--archive-max-member-bytes",
        type=int,
        default=None,
        help=f"Maximum uncompressed size in bytes for a single archive member (default: {archive_defaults.max_member_bytes}).",
    )
    archive_group.add_argument(
        "--archive-max-total-bytes",
        type=int,
        default=None,
        help=f"Maximum total uncompressed bytes read across an archive conversion (default: {archive_defaults.max_total_bytes}).",
    )
    archive_group.add_argument(
        "--archive-max-entries",
        type=int,
        default=None,
        help=f"Maximum number of archive entries processed in a conversion (default: {archive_defaults.max_entries}).",
    )
    archive_group.add_argument(
        "--archive-max-depth",
        type=int,
        default=None,
        help=f"Maximum nesting depth for archives within archives (default: {archive_defaults.max_depth}).",
    )
    archive_group.add_argument(
        "--archive-max-compression-ratio",
        type=float,
        default=None,
        help=f"Maximum allowed uncompressed-to-compressed ratio for archive members (default: {archive_defaults.max_compression_ratio}).",
    )
    archive_group.add_argument(
        "--archive-ratio-grace-bytes",
        type=int,
        default=None,
        help=f"Uncompressed byte size below which archive members are exempt from compression ratio checks (default: {archive_defaults.ratio_grace_bytes}).",
    )

    pdf_defaults = PdfLimits()
    pdf_group = parser.add_argument_group("PDF limits")
    pdf_group.add_argument(
        "--pdf-max-input-bytes",
        type=int,
        default=None,
        help=f"Maximum input size in bytes for native PDF conversion (default: {pdf_defaults.max_input_bytes}).",
    )
    pdf_group.add_argument(
        "--pdf-max-chars-per-page",
        type=int,
        default=None,
        help=f"Maximum characters extracted per PDF page (default: {pdf_defaults.max_chars_per_page}).",
    )
    pdf_group.add_argument(
        "--pdf-max-total-chars",
        type=int,
        default=None,
        help=f"Maximum total characters extracted across a PDF conversion (default: {pdf_defaults.max_total_chars}).",
    )
    pdf_group.add_argument(
        "--pdf-max-output-chars",
        type=int,
        default=None,
        help=f"Maximum output characters produced by a PDF conversion (default: {pdf_defaults.max_output_chars}).",
    )

    parser.add_argument("filename", nargs="?")
    args = parser.parse_args()

    # Parse the extension hint
    extension_hint = args.extension
    if extension_hint is not None:
        extension_hint = extension_hint.strip().lower()
        if len(extension_hint) > 0:
            if not extension_hint.startswith("."):
                extension_hint = "." + extension_hint
        else:
            extension_hint = None

    # Parse the mime type
    mime_type_hint = args.mime_type
    if mime_type_hint is not None:
        mime_type_hint = mime_type_hint.strip()
        if len(mime_type_hint) > 0:
            if mime_type_hint.count("/") != 1:
                _exit_with_error(f"Invalid MIME type: {mime_type_hint}")
        else:
            mime_type_hint = None

    # Parse the charset
    charset_hint = args.charset
    if charset_hint is not None:
        charset_hint = charset_hint.strip()
        if len(charset_hint) > 0:
            try:
                charset_hint = codecs.lookup(charset_hint).name
            except LookupError:
                _exit_with_error(f"Invalid charset: {charset_hint}")
        else:
            charset_hint = None

    stream_info = None
    if (
        extension_hint is not None
        or mime_type_hint is not None
        or charset_hint is not None
    ):
        stream_info = StreamInfo(
            extension=extension_hint, mimetype=mime_type_hint, charset=charset_hint
        )

    if args.list_plugins:
        # List installed plugins, then exit
        print("Installed MarkItDown 3rd-party Plugins:\n")
        plugin_entry_points = list(entry_points(group="markitdown.plugin"))
        if len(plugin_entry_points) == 0:
            print("  * No 3rd-party plugins installed.")
            print(
                "\nFind plugins by searching for the hashtag #markitdown-plugin on GitHub.\n"
            )
        else:
            for entry_point in plugin_entry_points:
                print(f"  * {entry_point.name:<16}\t(package: {entry_point.value})")
            print(
                "\nUse the -p (or --use-plugins) option to enable 3rd-party plugins.\n"
            )
        sys.exit(0)

    limit_kwargs = _build_limit_kwargs(args)

    if args.use_docintel:
        if args.endpoint is None:
            _exit_with_error(
                "Document Intelligence Endpoint is required when using Document Intelligence. "
                "Pass -e/--endpoint or set MARKITDOWN_DOCINTEL_ENDPOINT."
            )
        elif args.filename is None:
            _exit_with_error("Filename is required when using Document Intelligence.")

        docintel_kwargs: Dict[str, Any] = {
            "docintel_endpoint": args.endpoint,
        }
        if args.docintel_model_id:
            docintel_kwargs["docintel_model_id"] = args.docintel_model_id
        if args.docintel_features is not None:
            if args.docintel_features.strip().lower() == "none":
                docintel_kwargs["docintel_features"] = []
            else:
                docintel_kwargs["docintel_features"] = [
                    feature.strip()
                    for feature in args.docintel_features.split(",")
                    if feature.strip()
                ]
        if args.docintel_query_fields:
            fields = [
                f.strip() for f in args.docintel_query_fields.split(",") if f.strip()
            ]
            if fields:
                docintel_kwargs["docintel_query_fields"] = fields

        markitdown = MarkItDown(
            enable_plugins=args.use_plugins, **limit_kwargs, **docintel_kwargs
        )
    elif args.use_cu:
        if args.cu_endpoint is None:
            _exit_with_error(
                "Content Understanding Endpoint (--cu-endpoint) is required when using --use-cu. "
                "Pass --cu-endpoint or set MARKITDOWN_CU_ENDPOINT."
            )

        cu_kwargs: Dict[str, Any] = {
            "cu_endpoint": args.cu_endpoint,
        }
        if args.cu_analyzer is not None:
            cu_kwargs["cu_analyzer_id"] = args.cu_analyzer
        if args.cu_file_types is not None:
            # Parse comma-separated file types into ContentUnderstandingFileType list
            from .converters import ContentUnderstandingFileType

            type_names = [
                t.strip().lower() for t in args.cu_file_types.split(",") if t.strip()
            ]
            cu_types = []
            for name in type_names:
                # Try matching by value (e.g., "pdf", "jpeg", "mp4")
                try:
                    cu_types.append(ContentUnderstandingFileType(name))
                except ValueError:
                    _exit_with_error(f"Unknown file type: {name}")
            cu_kwargs["cu_file_types"] = cu_types

        markitdown = MarkItDown(
            enable_plugins=args.use_plugins, **limit_kwargs, **cu_kwargs
        )
    else:
        markitdown = MarkItDown(enable_plugins=args.use_plugins, **limit_kwargs)

    if args.filename is None:
        # Windows pipe-backed stdin can report seekable() even though it cannot rewind.
        result = markitdown.convert_stream(
            _StdinReader(sys.stdin.buffer),
            stream_info=stream_info,
            keep_data_uris=args.keep_data_uris,
        )
    else:
        result = markitdown.convert(
            args.filename, stream_info=stream_info, keep_data_uris=args.keep_data_uris
        )

    _handle_output(args, result)


def _build_limit_kwargs(args: argparse.Namespace) -> Dict[str, Any]:
    """Build archive_limits and pdf_limits kwargs from parsed CLI arguments."""
    limit_kwargs: Dict[str, Any] = {}

    archive_fields = {
        "max_member_bytes": args.archive_max_member_bytes,
        "max_total_bytes": args.archive_max_total_bytes,
        "max_entries": args.archive_max_entries,
        "max_depth": args.archive_max_depth,
        "max_compression_ratio": args.archive_max_compression_ratio,
        "ratio_grace_bytes": args.archive_ratio_grace_bytes,
    }
    archive_kwargs = {k: v for k, v in archive_fields.items() if v is not None}
    if archive_kwargs:
        try:
            limit_kwargs["archive_limits"] = ArchiveLimits(**archive_kwargs)
        except ValueError as exc:
            _exit_with_error(f"Invalid archive limit: {exc}")

    pdf_fields = {
        "max_input_bytes": args.pdf_max_input_bytes,
        "max_chars_per_page": args.pdf_max_chars_per_page,
        "max_total_chars": args.pdf_max_total_chars,
        "max_output_chars": args.pdf_max_output_chars,
    }
    pdf_kwargs = {k: v for k, v in pdf_fields.items() if v is not None}
    if pdf_kwargs:
        try:
            limit_kwargs["pdf_limits"] = PdfLimits(**pdf_kwargs)
        except ValueError as exc:
            _exit_with_error(f"Invalid PDF limit: {exc}")

    return limit_kwargs


def _handle_output(args, result: DocumentConverterResult):
    """Handle output to stdout or file"""
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(result.markdown)
    else:
        # Handle stdout encoding errors more gracefully, with fallback for
        # cases where sys.stdout.encoding is None (e.g. redirected streams).
        encoding = sys.stdout.encoding or "utf-8"
        print(result.markdown.encode(encoding, errors="replace").decode(encoding))


def _exit_with_error(message: str):
    print(message)
    sys.exit(1)


if __name__ == "__main__":
    main()
