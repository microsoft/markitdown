"""Optional ClamAV scanning for markitdown-mcp inputs."""

from __future__ import annotations

import os
import socket
import struct
from typing import cast
from urllib.parse import urlparse

import requests
from markitdown import StreamInfo
from markitdown._uri_utils import file_uri_to_path, parse_data_uri

_CLAMAV_CHUNK_SIZE = 65536
_CLAMAV_TIMEOUT_SECONDS = 10

ClamAVAddress = tuple[str, str] | tuple[str, tuple[str, int]]


class ClamAVError(RuntimeError):
    """Raised when ClamAV cannot scan the input or rejects it."""


def get_clamav_address() -> ClamAVAddress | None:
    """Return the configured ClamAV endpoint, or None when scanning is disabled."""
    socket_path = os.getenv("MARKITDOWN_MCP_CLAMAV_SOCKET")
    if socket_path:
        return ("unix", socket_path)

    host = os.getenv("MARKITDOWN_MCP_CLAMAV_HOST")
    if host:
        port = int(os.getenv("MARKITDOWN_MCP_CLAMAV_PORT", "3310"))
        return ("tcp", (host, port))

    return None


def scan_bytes(data: bytes, address: ClamAVAddress) -> None:
    """Scan bytes with ClamAV's INSTREAM protocol."""
    kind, target = address
    try:
        if kind == "unix":
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(_CLAMAV_TIMEOUT_SECONDS)
            sock.connect(cast(str, target))
        else:
            sock = socket.create_connection(
                cast(tuple[str, int], target), timeout=_CLAMAV_TIMEOUT_SECONDS
            )
    except OSError as exc:
        raise ClamAVError("could not connect to the ClamAV daemon") from exc

    try:
        with sock:
            sock.sendall(b"zINSTREAM\0")
            for offset in range(0, len(data), _CLAMAV_CHUNK_SIZE):
                chunk = data[offset : offset + _CLAMAV_CHUNK_SIZE]
                sock.sendall(struct.pack("!I", len(chunk)) + chunk)
            sock.sendall(struct.pack("!I", 0))
            response = sock.recv(4096)
    except OSError as exc:
        raise ClamAVError("the ClamAV scan failed") from exc

    text = response.decode("utf-8", "replace").strip("\0\r\n ")
    if text.endswith("OK"):
        return
    if "FOUND" in text:
        raise ClamAVError(f"ClamAV rejected the input: {text}")
    raise ClamAVError("the ClamAV daemon returned an unexpected response")


def read_uri_bytes(uri: str) -> tuple[bytes, StreamInfo]:
    """Read the bytes behind a supported URI before conversion."""
    uri = uri.strip()
    parsed = urlparse(uri)
    scheme = parsed.scheme.lower()

    if scheme == "file":
        netloc, path = file_uri_to_path(uri)
        if netloc and netloc != "localhost":
            raise ValueError(
                f"Unsupported file URI: {uri}. Netloc must be empty or localhost."
            )
        with open(path, "rb") as file:
            data = file.read()
        return data, StreamInfo(
            local_path=path,
            extension=os.path.splitext(path)[1],
            filename=os.path.basename(path),
        )

    if scheme == "data":
        mimetype, attributes, data = parse_data_uri(uri)
        return data, StreamInfo(mimetype=mimetype, charset=attributes.get("charset"))

    if scheme in ("http", "https"):
        response = requests.get(uri, timeout=30)
        try:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            parts = content_type.split(";")
            mimetype = parts[0].strip() or None
            charset = None
            for part in parts[1:]:
                if part.strip().lower().startswith("charset="):
                    charset = part.split("=", 1)[1].strip() or None
            filename = os.path.basename(parsed.path) or None
            extension = os.path.splitext(parsed.path)[1] or None
            return response.content, StreamInfo(
                mimetype=mimetype,
                charset=charset,
                filename=filename,
                extension=extension,
                url=response.url,
            )
        finally:
            response.close()

    raise ValueError(
        f"Unsupported URI scheme: {scheme}. "
        "Supported schemes are: file:, data:, http:, https:"
    )
