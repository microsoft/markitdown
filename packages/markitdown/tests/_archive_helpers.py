"""Shared ZIP fixtures for archive limits and format-specific regressions."""

import io
import struct
import zipfile
from binascii import crc32
from dataclasses import replace

import pytest

from markitdown import ArchiveLimits


_UNSUPPORTED_METHODS = [
    pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
    pytest.param(zipfile.ZIP_LZMA, id="lzma"),
]


def _zip(members, compression=zipfile.ZIP_DEFLATED):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as archive:
        for name, data in members:
            archive.writestr(name, data)
    stream.seek(0)
    return stream


def _limits(**kwargs):
    return replace(ArchiveLimits(), **kwargs)


def _zip_with_bad_crc(
    payload_size, compression=zipfile.ZIP_DEFLATED, *, declared_size=None
):
    """Corrupt a member's CRC, optionally understating its size, using a real codec."""
    payload = b"a" * payload_size
    data = bytearray(
        _zip([("bad", payload), ("good", payload)], compression).getvalue()
    )
    # These small, seekable archives have no ZIP64 records or comments.
    eocd = len(data) - 22
    assert data[eocd : eocd + 4] == b"PK\x05\x06"
    directory_offset = struct.unpack_from("<I", data, eocd + 16)[0]
    assert data[directory_offset : directory_offset + 4] == b"PK\x01\x02"
    checksum = struct.unpack_from("<I", data, directory_offset + 16)[0]
    struct.pack_into("<I", data, 14, checksum ^ 1)
    struct.pack_into("<I", data, directory_offset + 16, checksum ^ 1)
    if declared_size is not None:
        struct.pack_into("<I", data, 22, declared_size)
        struct.pack_into("<I", data, directory_offset + 24, declared_size)
    return io.BytesIO(data)


def _understated_member_archive(
    compression, name="bad.txt", extra_members=(), *, declared_size=10, crc_size=None
):
    """Compress 64 KiB but patch the expanded size in both ZIP headers.

    By default, the size and CRC describe a ten-byte prefix. ZipExtFile can return the
    prefix successfully after internally decompressing much more than declared.
    The real payload stays small enough to safely exercise the unfixed behavior.
    """
    if compression in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
        pytest.importorskip("bz2" if compression == zipfile.ZIP_BZIP2 else "lzma")
    payload = b"A" * (64 * 1024)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(name, payload, compress_type=compression)
        for extra_name, data in extra_members:
            archive.writestr(extra_name, data, compress_type=zipfile.ZIP_STORED)

    data = bytearray(stream.getvalue())
    # No ZIP64 records or comments in these small, seekable fixtures.
    eocd = len(data) - 22
    assert data[eocd : eocd + 4] == b"PK\x05\x06"
    directory_offset = struct.unpack_from("<I", data, eocd + 16)[0]
    assert data[:4] == b"PK\x03\x04"
    assert data[directory_offset : directory_offset + 4] == b"PK\x01\x02"
    checksum = crc32(payload[: declared_size if crc_size is None else crc_size])
    struct.pack_into("<I", data, 14, checksum)  # Local header CRC.
    struct.pack_into("<I", data, 22, declared_size)
    struct.pack_into("<I", data, directory_offset + 16, checksum)
    struct.pack_into("<I", data, directory_offset + 24, declared_size)
    return io.BytesIO(data)
