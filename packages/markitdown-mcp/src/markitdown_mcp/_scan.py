"""Optional ClamAV malware scanning for markitdown-mcp.

Scanning is opt-in and disabled unless ``MARKITDOWN_CLAMAV_SOCKET`` or
``MARKITDOWN_CLAMAV_HOST`` is set. Uses only the Python standard library to
speak ClamAV's ``zINSTREAM`` protocol over a UNIX domain socket or TCP.

All failures fail closed: if scanning is enabled and the daemon cannot be
reached, times out, returns an error, or reports a match, the input is
rejected before conversion.
"""

from dataclasses import dataclass
import io
import logging
import mimetypes
import os
import socket
import struct
from typing import Optional
from urllib.parse import urlparse

import requests
from markitdown import StreamInfo
from markitdown._uri_utils import file_uri_to_path, iter_data_uri

logger = logging.getLogger(__name__)

DEFAULT_CLAMAV_PORT = 3310
DEFAULT_SCAN_TIMEOUT = 30.0
DEFAULT_SCAN_MAX_BYTES = 50 * 1024 * 1024  # 50 MiB
_CHUNK_SIZE = 65536
_MAX_RESPONSE_BYTES = 4096


class ScanError(Exception):
    """Raised when scanning is enabled and an input cannot be verified clean."""

    def __init__(self, message: str = "Malware scan failed; input rejected.") -> None:
        super().__init__(message)


class MalwareDetectedError(ScanError):
    """Raised when ClamAV reports a malware signature match."""

    def __init__(self, signature: str = "") -> None:
        self.signature = signature
        super().__init__("Input rejected: malware detected.")


class ScanSizeLimitError(ScanError):
    """Raised when an input exceeds the maximum size allowed for scanning."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        super().__init__(
            f"Input rejected: resource exceeds the maximum scannable size ({max_bytes} bytes)."
        )


@dataclass(frozen=True)
class ClamAVConfig:
    """Configuration for connecting to an external ClamAV daemon (clamd)."""

    host: Optional[str] = None
    port: int = DEFAULT_CLAMAV_PORT
    socket_path: Optional[str] = None
    timeout: float = DEFAULT_SCAN_TIMEOUT
    max_bytes: int = DEFAULT_SCAN_MAX_BYTES

    def __post_init__(self) -> None:
        if not self.socket_path and not self.host:
            raise ScanError("Invalid ClamAV configuration.")
        if self.port < 1 or self.port > 65535:
            raise ScanError("Invalid ClamAV configuration.")
        if self.timeout <= 0:
            raise ScanError("Invalid ClamAV configuration.")
        if self.max_bytes <= 0:
            raise ScanError("Invalid ClamAV configuration.")


def _parse_positive_int(raw: str, env_name: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ScanError("Invalid ClamAV configuration.") from exc
    if value <= 0:
        raise ScanError("Invalid ClamAV configuration.")
    return value


def _parse_positive_float(raw: str, env_name: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise ScanError("Invalid ClamAV configuration.") from exc
    if value <= 0:
        raise ScanError("Invalid ClamAV configuration.")
    return value


def load_scan_config() -> Optional[ClamAVConfig]:
    """Read optional ClamAV settings from environment variables.

    Returns ``None`` when neither ``MARKITDOWN_CLAMAV_SOCKET`` nor
    ``MARKITDOWN_CLAMAV_HOST`` is configured (scanning disabled).
    """
    socket_path = os.getenv("MARKITDOWN_CLAMAV_SOCKET", "").strip() or None
    host = os.getenv("MARKITDOWN_CLAMAV_HOST", "").strip() or None
    if not socket_path and not host:
        return None

    port_raw = os.getenv("MARKITDOWN_CLAMAV_PORT", "").strip()
    port = (
        _parse_positive_int(port_raw, "MARKITDOWN_CLAMAV_PORT")
        if port_raw
        else DEFAULT_CLAMAV_PORT
    )

    timeout_raw = os.getenv("MARKITDOWN_CLAMAV_TIMEOUT", "").strip()
    timeout = (
        _parse_positive_float(timeout_raw, "MARKITDOWN_CLAMAV_TIMEOUT")
        if timeout_raw
        else DEFAULT_SCAN_TIMEOUT
    )

    max_bytes_raw = os.getenv("MARKITDOWN_SCAN_MAX_BYTES", "").strip()
    max_bytes = (
        _parse_positive_int(max_bytes_raw, "MARKITDOWN_SCAN_MAX_BYTES")
        if max_bytes_raw
        else DEFAULT_SCAN_MAX_BYTES
    )

    return ClamAVConfig(
        host=host,
        port=port,
        socket_path=socket_path,
        timeout=timeout,
        max_bytes=max_bytes,
    )


def _connect_clamd(config: ClamAVConfig) -> socket.socket:
    if config.socket_path:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise ScanError("UNIX domain sockets are not supported on this platform.")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(config.timeout)
        try:
            sock.connect(config.socket_path)
        except BaseException:
            sock.close()
            raise
        return sock

    assert config.host is not None
    return socket.create_connection((config.host, config.port), timeout=config.timeout)


def _read_response(sock: socket.socket) -> str:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = sock.recv(_MAX_RESPONSE_BYTES - total)
        if not chunk:
            break
        nul = chunk.find(b"\x00")
        if nul >= 0:
            chunks.append(chunk[:nul])
            break
        chunks.append(chunk)
        total += len(chunk)
        if total >= _MAX_RESPONSE_BYTES:
            raise ScanError("Malware scan failed; input rejected.")
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def scan_bytes(data: bytes, config: ClamAVConfig) -> None:
    """Scan ``data`` with ClamAV's ``zINSTREAM`` protocol.

    Returns normally only if ClamAV responds ``stream: OK``.
    Raises :class:`MalwareDetectedError` on a signature match and
    :class:`ScanError` on any daemon/protocol/size failure.
    """
    if len(data) > config.max_bytes:
        raise ScanSizeLimitError(config.max_bytes)

    try:
        with _connect_clamd(config) as sock:
            sock.sendall(b"zINSTREAM\x00")
            view = memoryview(data)
            for offset in range(0, len(view), _CHUNK_SIZE):
                chunk = view[offset : offset + _CHUNK_SIZE]
                sock.sendall(struct.pack("!I", len(chunk)))
                sock.sendall(chunk)
            sock.sendall(b"\x00\x00\x00\x00")
            response = _read_response(sock)
    except ScanError:
        raise
    except OSError as exc:
        logger.warning("ClamAV scan failed: %s", exc)
        raise ScanError() from exc

    if response == "stream: OK":
        return

    if response.startswith("stream: ") and response.endswith(" FOUND"):
        signature = response[len("stream: ") : -len(" FOUND")].strip()
        logger.warning("ClamAV rejected input: signature=%s", signature)
        raise MalwareDetectedError(signature=signature)

    logger.warning("Unexpected ClamAV response: %r", response)
    raise ScanError()


def _parse_content_type(header: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    if not header:
        return None, None
    parts = [part.strip() for part in header.split(";")]
    mimetype = parts[0].lower() or None
    charset = None
    for part in parts[1:]:
        if part.lower().startswith("charset="):
            charset = part.split("=", 1)[1].strip().strip('"') or None
            break
    return mimetype, charset


def _read_bounded_chunks(chunks, max_bytes: int) -> bytes:
    buffer = io.BytesIO()
    total = 0
    for chunk in chunks:
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ScanSizeLimitError(max_bytes)
        buffer.write(chunk)
    return buffer.getvalue()


def read_uri_for_scan(uri: str, config: ClamAVConfig) -> tuple[bytes, StreamInfo]:
    """Fetch or read ``uri`` once into memory so scanning and conversion share exact bytes."""
    uri = uri.strip()
    scheme = urlparse(uri).scheme.lower()

    if scheme == "file":
        netloc, path = file_uri_to_path(uri)
        if netloc and netloc != "localhost":
            raise ValueError(
                f"Unsupported file URI: {uri}. Netloc must be empty or localhost."
            )
        filename = os.path.basename(path)
        extension = os.path.splitext(path)[1] or None
        guessed_type, _ = mimetypes.guess_type(path)
        with open(path, "rb") as fh:
            data = _read_bounded_chunks(
                iter(lambda: fh.read(_CHUNK_SIZE), b""), config.max_bytes
            )
        return data, StreamInfo(
            local_path=path,
            filename=filename,
            extension=extension,
            mimetype=guessed_type,
        )

    if scheme == "data":
        mimetype, attributes, chunks = iter_data_uri(uri)
        data = _read_bounded_chunks(chunks, config.max_bytes)
        return data, StreamInfo(
            mimetype=mimetype,
            charset=attributes.get("charset"),
        )

    if scheme in ("http", "https"):
        response = requests.get(uri, stream=True, timeout=config.timeout)
        try:
            response.raise_for_status()
            mimetype, charset = _parse_content_type(
                response.headers.get("Content-Type")
            )
            data = _read_bounded_chunks(
                response.iter_content(chunk_size=_CHUNK_SIZE), config.max_bytes
            )
            return data, StreamInfo(
                mimetype=mimetype,
                charset=charset,
                url=response.url,
            )
        finally:
            response.close()

    raise ValueError(
        f"Unsupported URI scheme: {scheme}. Supported schemes are: file:, data:, http:, https:"
    )
