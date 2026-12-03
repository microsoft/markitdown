# SPDX-FileCopyrightText: 2024-present Adam Fourney <adamfo@microsoft.com>
#
# SPDX-License-Identifier: MIT
import argparse
import os
import sys
import codecs
import io
import json
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from textwrap import dedent
from importlib.metadata import entry_points
from .__about__ import __version__
from ._markitdown import MarkItDown, StreamInfo, DocumentConverterResult
from ._token_estimator import estimate_token_count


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

                markitdown --input-dir INPUT_DIR --output-dir OUTPUT_DIR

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
    parser.add_argument(
        "--estimate-tokens",
        action="store_true",
        help=(
            "Estimate Markdown tokens with tiktoken (install "
            "markitdown[tokens]); report the estimate to stderr."
        ),
    )

    parser.add_argument(
        "--input-dir",
        help="Recursively convert every regular file in this directory.",
    )
    parser.add_argument(
        "--output-dir",
        help="Destination directory for directory batch conversions.",
    )
    parser.add_argument(
        "--workers",
        type=_positive_int,
        default=4,
        help="Maximum concurrent batch conversions (default: 4).",
    )
    parser.add_argument(
        "--manifest",
        help="JSON manifest path (directory mode defaults to OUTPUT_DIR/manifest.json).",
    )

    parser.add_argument("filename", nargs="?")
    args = parser.parse_args()

    if args.input_dir is not None:
        if args.output_dir is None:
            parser.error("--output-dir is required with --input-dir")
        if args.filename is not None:
            parser.error("Positional filename cannot be used with --input-dir")
        if args.output is not None:
            parser.error("-o/--output cannot be used with --input-dir")
        if (
            args.extension is not None
            or args.mime_type is not None
            or args.charset is not None
        ):
            parser.error(
                "Stdin-only options -x, -m, and -c cannot be used with --input-dir"
            )
    elif args.output_dir is not None:
        parser.error("--output-dir requires --input-dir")
    elif args.manifest is not None:
        parser.error("--manifest requires --input-dir")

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

    if args.input_dir is not None:
        if args.output_dir is None:
            parser.error("--output-dir is required with --input-dir")
        if args.filename is not None:
            parser.error("Positional filename cannot be used with --input-dir")
        if args.output is not None:
            parser.error("-o/--output cannot be used with --input-dir")
        if (
            args.extension is not None
            or args.mime_type is not None
            or args.charset is not None
        ):
            parser.error(
                "Stdin-only options -x, -m, and -c cannot be used with --input-dir"
            )

        try:
            batch_kwargs = _batch_markitdown_kwargs(args)
        except ValueError as exc:
            parser.error(str(exc))

        exit_code = _run_batch(args, batch_kwargs)
        sys.exit(exit_code)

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

        markitdown = MarkItDown(enable_plugins=args.use_plugins, **docintel_kwargs)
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

        markitdown = MarkItDown(enable_plugins=args.use_plugins, **cu_kwargs)
    else:
        markitdown = MarkItDown(enable_plugins=args.use_plugins)

    if args.filename is None:
        # Windows pipe-backed stdin can report seekable() even though it cannot rewind.
        result = markitdown.convert_stream(
            io.BytesIO(sys.stdin.buffer.read()),
            stream_info=stream_info,
            keep_data_uris=args.keep_data_uris,
        )
    else:
        result = markitdown.convert(
            args.filename, stream_info=stream_info, keep_data_uris=args.keep_data_uris
        )

    if args.estimate_tokens:
        try:
            result.estimated_token_count = estimate_token_count(result.markdown)
        except Exception as exc:
            parser.error(f"Token estimation failed: {exc}")
        print(
            f"Estimated tokens (cl100k_base): {result.estimated_token_count}",
            file=sys.stderr,
        )

    _handle_output(args, result)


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


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("workers must be a positive integer")
    if parsed <= 0:
        raise argparse.ArgumentTypeError("workers must be a positive integer")
    return parsed


def _batch_markitdown_kwargs(args) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {"enable_plugins": args.use_plugins}
    if args.keep_data_uris:
        kwargs["keep_data_uris"] = True

    if args.use_docintel:
        if args.endpoint is None:
            raise ValueError(
                "Document Intelligence Endpoint is required when using Document Intelligence. "
                "Pass -e/--endpoint or set MARKITDOWN_DOCINTEL_ENDPOINT."
            )
        kwargs.update({"enable_plugins": args.use_plugins, "docintel_endpoint": args.endpoint})
        if args.docintel_model_id:
            kwargs["docintel_model_id"] = args.docintel_model_id
        if args.docintel_features is not None:
            if args.docintel_features.strip().lower() == "none":
                kwargs["docintel_features"] = []
            else:
                kwargs["docintel_features"] = [
                    feature.strip()
                    for feature in args.docintel_features.split(",")
                    if feature.strip()
                ]
        if args.docintel_query_fields:
            fields = [f.strip() for f in args.docintel_query_fields.split(",") if f.strip()]
            if fields:
                kwargs["docintel_query_fields"] = fields
    elif args.use_cu:
        if args.cu_endpoint is None:
            raise ValueError(
                "Content Understanding (--cu-endpoint) is required when using --use-cu."
            )
        kwargs.update(
            {"enable_plugins": args.use_plugins, "cu_endpoint": args.cu_endpoint}
        )
        if args.cu_analyzer is not None:
            kwargs["cu_analyzer_id"] = args.cu_analyzer
        if args.cu_file_types is not None:
            from .converters import ContentUnderstandingFileType

            cu_types = []
            for name in args.cu_file_types.split(","):
                name = name.strip().lower()
                if not name:
                    continue
                try:
                    cu_types.append(ContentUnderstandingFileType(name))
                except ValueError:
                    raise ValueError(f"Unknown file type: {name}")
            kwargs["cu_file_types"] = cu_types
    return kwargs


def _paths_overlap(first: Path, second: Path) -> bool:
    try:
        return os.path.commonpath([str(first), str(second)]) == str(first) or os.path.commonpath(
            [str(first), str(second)]
        ) == str(second)
    except ValueError:
        return False


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except (ValueError, OSError):
        return False


def _discover_batch(
    input_dir: str, output_dir: str, manifest: Optional[str]
) -> Tuple[Path, Path, Path, List[Tuple[Path, str, Path, str]]]:
    input_root = Path(input_dir).expanduser().resolve()
    output_root = Path(output_dir).expanduser().resolve()
    if not input_root.exists():
        raise ValueError(f"Input directory does not exist: {input_dir}")
    if not input_root.is_dir():
        raise ValueError(f"Input path is not a directory: {input_dir}")

    manifest_path = (
        Path(manifest).expanduser().resolve()
        if manifest
        else (output_root / "manifest.json").resolve()
    )

    if _is_within(input_root, output_root):
        raise ValueError(
            "Unsafe overlapping paths: output directory cannot contain the input directory"
        )

    output_root.mkdir(parents=True, exist_ok=True)

    files: List[Tuple[Path, str, Path, str]] = []
    for directory, dirnames, filenames in os.walk(input_root, followlinks=False):
        directory_path = Path(directory)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not (directory_path / name).is_symlink()
            and not _is_within(directory_path / name, output_root)
        )
        for filename in sorted(filenames):
            source = directory_path / filename
            if source.is_symlink() or not source.is_file():
                continue
            if _is_within(source, output_root):
                continue
            if source.resolve() == manifest_path:
                continue

            relative = source.relative_to(input_root)
            output_relative = relative.with_suffix(".md")
            destination = (output_root / output_relative).resolve()
            if destination == source.resolve():
                raise ValueError(
                    f"Unsafe output mapping: {relative.as_posix()} would overwrite an input"
                )
            if destination == manifest_path:
                raise ValueError(
                    f"Unsafe output mapping: {relative.as_posix()} would overwrite the manifest"
                )
            files.append((source, relative.as_posix(), destination, output_relative.as_posix()))

    collisions: Dict[Path, List[str]] = {}
    for source, relative, destination, _ in files:
        collisions.setdefault(destination, []).append(relative)
    collisions = {path: names for path, names in collisions.items() if len(names) > 1}
    if collisions:
        details = "; ".join(
            f"{path}: {', '.join(sorted(names))}" for path, names in sorted(
                collisions.items(), key=lambda item: str(item[0])
            )
        )
        raise ValueError(f"Output path collisions detected: {details}")

    files.sort(key=lambda item: item[1])
    return input_root, output_root, manifest_path, files


def _run_batch(args, markitdown_kwargs: Dict[str, Any]) -> int:
    try:
        input_root, output_root, manifest_path, files = _discover_batch(
            args.input_dir, args.output_dir, args.manifest
        )
    except (OSError, ValueError) as exc:
        print(f"Batch input error: {exc}", file=sys.stderr)
        return 1

    keep_data_uris = markitdown_kwargs.pop("keep_data_uris", False)
    local = threading.local()

    def get_converter() -> MarkItDown:
        if not hasattr(local, "converter"):
            local.converter = MarkItDown(**markitdown_kwargs)
        return local.converter

    def convert_one(item: Tuple[Path, str, Path, str]) -> Dict[str, Any]:
        source, relative, destination, output_relative = item
        try:
            result = get_converter().convert(
                source, stream_info=None, keep_data_uris=keep_data_uris
            )
            estimated_token_count = None
            if args.estimate_tokens:
                estimated_token_count = estimate_token_count(result.markdown)
                result.estimated_token_count = estimated_token_count
            destination.parent.mkdir(parents=True, exist_ok=True)
            with open(destination, "w", encoding="utf-8", newline="") as output:
                output.write(result.markdown)
                output.flush()
                os.fsync(output.fileno())
            record = {
                "source": relative,
                "status": "success",
                "output": output_relative,
                "error": None,
            }
            if args.estimate_tokens:
                record["estimated_token_count"] = estimated_token_count
            return record
        except Exception as exc:
            record = {
                "source": relative,
                "status": "failed",
                "output": None,
                "error": {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
            }
            if args.estimate_tokens:
                record["estimated_token_count"] = None
            return record

    records: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = [executor.submit(convert_one, item) for item in files]
        for future in as_completed(futures):
            records.append(future.result())
    records.sort(key=lambda record: record["source"])

    success_count = sum(record["status"] == "success" for record in records)
    failed_count = len(records) - success_count
    estimated_token_total = None
    if args.estimate_tokens:
        estimated_token_total = sum(
            record["estimated_token_count"] or 0
            for record in records
            if record["status"] == "success"
        )
    manifest = {
        "schema": "markitdown-batch",
        "version": 1,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "input_root": str(input_root),
        "output_root": str(output_root),
        "totals": {
            "total": len(records),
            "success": success_count,
            "failed": failed_count,
        },
        "files": records,
    }
    if args.estimate_tokens:
        manifest["totals"]["estimated_token_count"] = estimated_token_total

    temporary_path: Optional[Path] = None
    try:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=manifest_path.parent,
            prefix=f".{manifest_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(manifest, temporary, ensure_ascii=False, indent=2)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, manifest_path)
    except (OSError, TypeError) as exc:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        print(f"Manifest write error: {exc}", file=sys.stderr)
        return 1

    token_summary = (
        f"; estimated tokens: {estimated_token_total}" if args.estimate_tokens else ""
    )
    print(
        f"Batch complete: {success_count} succeeded, {failed_count} failed "
        f"(total {len(records)}){token_summary}; manifest: {manifest_path}",
        file=sys.stderr,
    )
    return 0 if failed_count == 0 else 1


def _exit_with_error(message: str):
    print(message)
    sys.exit(1)


if __name__ == "__main__":
    main()
