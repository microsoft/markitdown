"""Real ZIP codecs must not allocate outside the shared reader's limits."""

import io
import struct
import zipfile
from binascii import crc32

import pytest

from markitdown import ArchiveLimitExceeded, ArchiveLimits, MarkItDown, StreamInfo
from markitdown._archive import archive_context, open_archive
from markitdown.converter_utils._xlsx_images import _XlsxImages
from markitdown.converter_utils.docx.pre_process import pre_process_docx
from markitdown.converters import EpubConverter
from markitdown.converters._xlsx_converter import _repair_sheetview_show_zeroes

_UNSUPPORTED_METHODS = [
    pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
    pytest.param(zipfile.ZIP_LZMA, id="lzma"),
]


def _understated_member_archive(compression, name="bad.txt", extra_members=()):
    """Compress 64 KiB but advertise ten bytes in both ZIP headers.

    The CRC also describes the ten-byte prefix. Thus ZipExtFile can return the
    prefix successfully after internally decompressing much more than declared.
    The real payload stays small enough to safely exercise the unfixed behavior.
    """
    pytest.importorskip("bz2" if compression == zipfile.ZIP_BZIP2 else "lzma")
    payload = b"A" * (64 * 1024)
    declared_size = 10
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
    checksum = crc32(payload[:declared_size])
    struct.pack_into("<I", data, 14, checksum)  # Local header CRC.
    struct.pack_into("<I", data, 22, declared_size)
    struct.pack_into("<I", data, directory_offset + 16, checksum)
    struct.pack_into("<I", data, directory_offset + 24, declared_size)
    return io.BytesIO(data)


@pytest.fixture(scope="module")
def converter():
    return MarkItDown()


@pytest.mark.parametrize("compression", _UNSUPPORTED_METHODS)
def test_real_understated_member_is_rejected_before_open(monkeypatch, compression):
    stream = _understated_member_archive(compression)
    # Exercise the real codec to verify that a CRC error does not mask the
    # understated-size bypass. Neither ZipFile.open nor the codec is mocked.
    with zipfile.ZipFile(stream) as archive:
        info = archive.getinfo("bad.txt")
        assert info.file_size == 10
        assert info.compress_type == compression
        with archive.open(info) as member:
            assert member.read(11) == b"A" * 10

    opened = []
    original_open = zipfile.ZipFile.open

    def record_open(self, *args, **kwargs):
        opened.append(args[0])
        return original_open(self, *args, **kwargs)

    # This observer delegates to the real implementation if a member is opened.
    monkeypatch.setattr(zipfile.ZipFile, "open", record_open)
    stream.seek(0)
    limits = ArchiveLimits(max_member_bytes=16, max_total_bytes=16)
    with pytest.raises(ArchiveLimitExceeded, match="Unsupported ZIP compression"):
        with open_archive(stream, limits=limits) as archive:
            archive.read_bytes("bad.txt")
    assert opened == []


@pytest.mark.parametrize("compression", _UNSUPPORTED_METHODS)
def test_plain_zip_skips_only_the_unsupported_member(converter, compression):
    stream = _understated_member_archive(
        compression, extra_members=[("kept.txt", b"kept")]
    )
    result = converter.convert_stream(
        stream,
        stream_info=StreamInfo(extension=".zip"),
        archive_limits=ArchiveLimits(max_member_bytes=16, max_total_bytes=16),
    )
    assert "## File: kept.txt\n\nkept" in result.markdown
    assert "bad.txt" not in result.markdown
    assert "A" * 10 not in result.markdown


@pytest.mark.parametrize("compression", _UNSUPPORTED_METHODS)
@pytest.mark.parametrize(
    "path, member",
    [
        ("epub", "META-INF/container.xml"),
        ("docx_xml", "word/document.xml"),
        ("docx_copy", "unused.bin"),
        ("xlsx_repair", "unused.bin"),
        ("xlsx_images", "_rels/.rels"),
    ],
)
def test_structured_document_paths_reject_unsupported_members(
    compression, path, member
):
    stream = _understated_member_archive(compression, name=member)
    limits = ArchiveLimits(max_member_bytes=16, max_total_bytes=16)
    with pytest.raises(ArchiveLimitExceeded, match="Unsupported ZIP compression"):
        with archive_context(limits):
            if path == "epub":
                EpubConverter().convert(stream, StreamInfo(extension=".epub"))
            elif path.startswith("docx"):
                pre_process_docx(stream)
            elif path == "xlsx_repair":
                _repair_sheetview_show_zeroes(stream)
            else:
                _XlsxImages(stream)


@pytest.mark.parametrize("compression", _UNSUPPORTED_METHODS)
@pytest.mark.parametrize(
    "extension, member",
    [(".epub", "META-INF/container.xml"), (".docx", "word/document.xml")],
)
def test_document_rejection_stays_terminal_inside_plain_zip(
    converter, compression, extension, member
):
    document = _understated_member_archive(compression, name=member)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("document" + extension, document.getvalue())
        archive.writestr("kept.txt", b"must not return partial results")
    stream.seek(0)
    with pytest.raises(ArchiveLimitExceeded, match="Unsupported ZIP compression"):
        converter.convert_stream(stream, stream_info=StreamInfo(extension=".zip"))


def test_unknown_compression_method_is_also_rejected():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("empty", b"")
    data = bytearray(stream.getvalue())
    directory_offset = struct.unpack_from("<I", data, len(data) - 22 + 16)[0]
    struct.pack_into("<H", data, 8, 99)
    struct.pack_into("<H", data, directory_offset + 10, 99)
    with pytest.raises(ArchiveLimitExceeded, match="compression method 99"):
        with open_archive(io.BytesIO(data)) as archive:
            archive.read_bytes("empty")
