"""Tests for the optional ClamAV integration."""

from __future__ import annotations

import socket
import struct
import threading
from pathlib import Path

import pytest
from markitdown_mcp._clamav import (
    ClamAVError,
    get_clamav_address,
    read_uri_bytes,
    scan_bytes,
)


def _recv_exact(conn: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise ConnectionError("connection closed")
        data += chunk
    return data


class _ClamdServer:
    def __init__(self, response: bytes) -> None:
        self._response = response
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self._sock.settimeout(10)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        conn, _ = self._sock.accept()
        with conn:
            conn.settimeout(10)
            _recv_exact(conn, len(b"zINSTREAM\0"))
            while True:
                size = struct.unpack("!I", _recv_exact(conn, 4))[0]
                if size == 0:
                    break
                _recv_exact(conn, size)
            conn.sendall(self._response)

    def close(self) -> None:
        self._sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_scan_bytes_accepts_clean_input() -> None:
    with _ClamdServer(b"stream: OK\0") as server:
        scan_bytes(b"clean", ("tcp", ("127.0.0.1", server.port)))


def test_scan_bytes_rejects_infected_input() -> None:
    with (
        _ClamdServer(b"stream: Eicar-Test-Signature FOUND\0") as server,
        pytest.raises(ClamAVError, match="rejected"),
    ):
        scan_bytes(b"infected", ("tcp", ("127.0.0.1", server.port)))


def test_scan_bytes_rejects_unreachable_daemon() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(ClamAVError, match="connect"):
        scan_bytes(b"data", ("tcp", ("127.0.0.1", port)))


def test_get_clamav_address_is_disabled_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MARKITDOWN_MCP_CLAMAV_SOCKET", raising=False)
    monkeypatch.delenv("MARKITDOWN_MCP_CLAMAV_HOST", raising=False)
    assert get_clamav_address() is None


def test_get_clamav_address_reads_unix_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKITDOWN_MCP_CLAMAV_SOCKET", "/run/clamav/clamd.ctl")
    assert get_clamav_address() == ("unix", "/run/clamav/clamd.ctl")


def test_get_clamav_address_reads_tcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MARKITDOWN_MCP_CLAMAV_SOCKET", "")
    monkeypatch.setenv("MARKITDOWN_MCP_CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setenv("MARKITDOWN_MCP_CLAMAV_PORT", "3310")
    assert get_clamav_address() == ("tcp", ("127.0.0.1", 3310))


def test_read_uri_bytes_from_data_uri() -> None:
    data, stream_info = read_uri_bytes("data:text/plain;base64,SGVsbG8=")
    assert data == b"Hello"
    assert stream_info.mimetype == "text/plain"


def test_read_uri_bytes_from_file_uri(tmp_path: Path) -> None:
    path = tmp_path / "input.txt"
    path.write_text("hello", encoding="utf-8")
    data, stream_info = read_uri_bytes(path.as_uri())
    assert data == b"hello"
    assert stream_info.local_path == str(path)
