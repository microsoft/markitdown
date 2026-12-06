import base64
import ntpath
import os
import re
from typing import Tuple, Dict, Iterator
from urllib.request import url2pathname
from urllib.parse import urlparse, unquote_to_bytes


def _is_unc_or_device_path(path: str) -> bool:
    """Recognize Windows UNC and device namespace prefixes on any platform."""
    drive, _ = ntpath.splitdrive(path)
    return drive.replace("\\", "/").startswith("//")


def file_uri_to_path(file_uri: str) -> Tuple[str | None, str]:
    """Convert a file URI to a path, rejecting UNC and Windows device paths."""
    parsed = urlparse(file_uri)
    if parsed.scheme != "file":
        raise ValueError(f"Not a file URL: {file_uri}")

    decoded_path = unquote_to_bytes(parsed.path).replace(b"\\", b"/")
    if decoded_path.startswith(b"//"):
        raise ValueError(
            f"Unsupported file URI: {file_uri}. "
            "UNC and Windows device paths are not supported."
        )

    netloc = parsed.netloc if parsed.netloc else None
    path = url2pathname(parsed.path)
    if os.name == "nt" and path[:1] in "/\\" and path[2:3] == ":":
        path = path[1:]
    path = os.path.abspath(path)

    if _is_unc_or_device_path(path):
        raise ValueError(
            f"Unsupported file URI: {file_uri}. "
            "UNC and Windows device paths are not supported."
        )
    return netloc, path


def iter_data_uri(uri: str) -> Tuple[str | None, Dict[str, str], Iterator[bytes]]:
    if uri[:5].lower() != "data:":
        raise ValueError("Not a data URI")

    # An unescaped '#' starts the fragment, which is not part of the payload.
    # Track where the payload ends instead of slicing, so large URIs are not copied.
    limit = uri.find("#")
    if limit < 0:
        limit = len(uri)

    separator = uri.find(",", 0, limit)
    if separator < 0:
        raise ValueError("Malformed data URI, missing ',' separator")
    meta = uri[5:separator]
    parts = meta.split(";")

    is_base64 = False
    # Ends with base64?
    if parts[-1].lower() == "base64":
        parts.pop()
        is_base64 = True

    mime_type = None  # Normally this would default to text/plain but we won't assume
    if len(parts) and len(parts[0]) > 0:
        # First part is the mime type
        mime_type = parts.pop(0)

    attributes: Dict[str, str] = {}
    for part in parts:
        # Handle key=value pairs in the middle
        if "=" in part:
            key, value = part.split("=", 1)
            attributes[key.lower()] = value
        elif len(part) > 0:
            attributes[part.lower()] = ""

    def chunks() -> Iterator[bytes]:
        position = separator + 1
        pending = b""
        while position < limit:
            end = min(position + 65536, limit)
            if is_base64:
                # Preserve b64decode's handling of whitespace/non-alphabet bytes,
                # and carry partial quanta across bounded input chunks.
                pending += re.sub(
                    rb"[^A-Za-z0-9+/=]", b"", uri[position:end].encode("ascii")
                )
                complete = len(pending) // 4 * 4
                if complete:
                    block, pending = pending[:complete], pending[complete:]
                    yield base64.b64decode(block)
                    if b"=" in block:
                        return
            else:
                # Keep a percent escape together across chunk boundaries.
                if end < limit:
                    tail = uri.rfind("%", max(position, end - 2), end)
                    if tail >= 0:
                        end = tail
                yield unquote_to_bytes(uri[position:end])
            position = end
        if pending:
            yield base64.b64decode(pending)

    return mime_type, attributes, chunks()


def parse_data_uri(uri: str) -> Tuple[str | None, Dict[str, str], bytes]:
    mime_type, attributes, chunks = iter_data_uri(uri)
    return mime_type, attributes, b"".join(chunks)
