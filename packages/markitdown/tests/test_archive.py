"""Archive expansion limits, shared accounting, and terminal failures."""

import io
import struct
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest.mock import Mock

import pytest

from markitdown import (
    ArchiveLimitExceeded,
    ArchiveLimits,
    DocumentConverter,
    MarkItDown,
    StreamInfo,
)
from markitdown._archive import archive_context, open_archive
from markitdown.converter_utils.docx.pre_process import pre_process_docx
from markitdown.converter_utils._xlsx_images import _XlsxImages
from markitdown.converters import EpubConverter, ZipConverter
from markitdown.converters._xlsx_converter import _repair_sheetview_show_zeroes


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


@pytest.fixture(scope="module")
def converter():
    return MarkItDown()


@pytest.mark.parametrize(
    "options",
    [
        {"max_member_bytes": 0},
        {"max_total_bytes": -1},
        {"max_entries": True},
        {"max_depth": 0},
        {"ratio_grace_bytes": -1},
        {"ratio_grace_bytes": 1.5},
        {"max_compression_ratio": float("inf")},
        {"max_compression_ratio": float("nan")},
        {"max_compression_ratio": 0.5},
        {"max_compression_ratio": "100"},
    ],
)
def test_invalid_limits(options):
    with pytest.raises(ValueError):
        ArchiveLimits(**options)


def test_exact_byte_limits_and_empty_members():
    stream = _zip([("a", b"1234"), ("b", b"5678"), ("empty", b"")])
    with open_archive(
        stream, limits=_limits(max_member_bytes=4, max_total_bytes=8)
    ) as archive:
        assert archive.read_bytes("a") == b"1234"
        output = io.BytesIO()
        archive.copy_to("b", output)
        assert output.getvalue() == b"5678"
        assert archive.read_bytes("empty") == b""
    assert not stream.closed


def test_member_rejected_before_decompression(monkeypatch):
    stream = _zip([("large", b"12345")])
    open_member = Mock(side_effect=AssertionError("must not decompress"))
    monkeypatch.setattr(zipfile.ZipFile, "open", open_member)
    with pytest.raises(ArchiveLimitExceeded, match="member size"):
        with open_archive(stream, limits=_limits(max_member_bytes=4)) as archive:
            archive.read_bytes("large")
    open_member.assert_not_called()


@pytest.mark.parametrize("repeat", [False, True])
def test_total_budget_counts_distinct_and_repeated_reads(repeat):
    stream = _zip([("a", b"123"), ("b", b"456")])
    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
        with open_archive(stream, limits=_limits(max_total_bytes=5)) as archive:
            assert archive.read_bytes("a") == b"123"
            archive.read_bytes("a" if repeat else "b")


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_failed_crc_reads_exhaust_the_shared_budget(compression):
    size = 32 * 1024
    stream = _zip_with_bad_crc(size, compression)
    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
        with archive_context(_limits(max_total_bytes=size)) as budget:
            with open_archive(stream) as archive:
                with pytest.raises(
                    ArchiveLimitExceeded, match="total expansion"
                ) as exc:
                    archive.read_bytes("bad")
                assert isinstance(exc.value.__context__, zipfile.BadZipFile)
                charged = budget.bytes_read
                assert charged >= size
                for name in ("bad", "good"):
                    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
                        archive.read_bytes(name)
                assert budget.bytes_read == charged


def test_failed_crc_after_successful_chunks_retains_its_reservation():
    size = 96 * 1024
    limits = _limits(max_total_bytes=4 * size)
    with archive_context(limits) as budget:
        with open_archive(_zip_with_bad_crc(size)) as archive:
            # The first 64 KiB chunk succeeds; CRC validation fails later.
            with pytest.raises(zipfile.BadZipFile, match="CRC"):
                archive.read_bytes("bad")
            charged = budget.bytes_read
            assert charged >= size
            assert archive.read_bytes("good") == b"a" * size
            # Successful short reads and EOF refund unused reservation.
            assert budget.bytes_read == charged + size


def test_failed_tiny_reads_account_for_decompressor_read_ahead():
    limits = _limits(max_member_bytes=1, max_total_bytes=64 * 1024)
    with archive_context(limits) as budget:
        # The two-byte read can expand a 4 KiB internal block before the CRC
        # failure, despite the member advertising only one uncompressed byte.
        with open_archive(_zip_with_bad_crc(32 * 1024, declared_size=1)) as archive:
            for _ in range(2):
                before = budget.bytes_read
                with pytest.raises(zipfile.BadZipFile, match="CRC"):
                    archive.read_bytes("bad")
                assert budget.bytes_read - before >= zipfile.ZipExtFile.MIN_READ_SIZE


def test_corrupt_member_retries_across_fallbacks_share_budget():
    attempted = []

    class Reader(DocumentConverter):
        def __init__(self, name):
            self.name = name

        def accepts(self, *args, **kwargs):
            return True

        def convert(self, file_stream, *args, **kwargs):
            attempted.append(self.name)
            with open_archive(file_stream) as archive:
                archive.read_bytes(self.name)
            pytest.fail("valid fallback must not read past the exhausted budget")

    converter = MarkItDown(enable_builtins=False)
    converter.register_converter(Reader("bad"), priority=0)
    converter.register_converter(Reader("bad"), priority=1)
    converter.register_converter(Reader("good"), priority=2)
    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
        converter.convert_stream(
            _zip_with_bad_crc(32 * 1024),
            stream_info=StreamInfo(extension=".zip"),
            archive_limits=_limits(max_total_bytes=128 * 1024),
        )
    assert attempted == ["bad", "bad"]


@pytest.mark.parametrize("size, accepted", [(128, True), (129, False)])
def test_ratio_grace_boundary(size, accepted):
    stream = _zip([("repetitive", b"a" * size)])
    limits = _limits(max_compression_ratio=2, ratio_grace_bytes=128)
    if accepted:
        with open_archive(stream, limits=limits) as archive:
            assert archive.read_bytes("repetitive") == b"a" * size
    else:
        with pytest.raises(ArchiveLimitExceeded, match="compression ratio"):
            with open_archive(stream, limits=limits) as archive:
                archive.read_bytes("repetitive")


def test_exact_ratio_and_empty_stored_member():
    stream = _zip([("a", b"1234"), ("empty", b"")], zipfile.ZIP_STORED)
    with open_archive(
        stream, limits=_limits(max_compression_ratio=1, ratio_grace_bytes=0)
    ) as archive:
        assert archive.read_bytes("a") == b"1234"
        assert archive.read_bytes("empty") == b""


def test_default_ratio_rejects_highly_compressed_member():
    stream = _zip([("unused.bin", b"a" * (1024 * 1024 + 1))])
    with pytest.raises(ArchiveLimitExceeded, match="compression ratio"):
        pre_process_docx(stream)


def test_nonempty_member_with_zero_compressed_size():
    stream = _zip([("a", b"a")])
    with pytest.raises(ArchiveLimitExceeded, match="zero compressed size"):
        with open_archive(stream) as archive:
            info = archive.infolist()[0]
            info.compress_size = 0
            archive.read_bytes(info)


@pytest.mark.parametrize(
    "options, message, read_size",
    [
        ({"max_member_bytes": 8}, "member size", 9),
        ({"max_total_bytes": 8}, "total expansion", 9),
        (
            {"max_compression_ratio": 2, "ratio_grace_bytes": 0},
            "compression ratio",
            3,
        ),
    ],
)
def test_actual_reads_enforce_limits_even_when_metadata_understates_output(
    monkeypatch, options, message, read_size
):
    stream = _zip([("a", b"x")], zipfile.ZIP_STORED)
    source = io.BytesIO(b"a" * 100)
    read = Mock(wraps=source.read1)
    source.read1 = read
    destination = io.BytesIO()
    # Model a decompressor returning more output than the directory advertises.
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda *args, **kwargs: source)
    with pytest.raises(ArchiveLimitExceeded, match=message):
        with open_archive(stream, limits=_limits(**options)) as archive:
            archive.copy_to("a", destination)
    read.assert_called_once_with(read_size)
    assert destination.getvalue() == b""
    assert source.closed


def test_copy_handles_partial_writes():
    class PartialWriter(io.BytesIO):
        def write(self, data):
            return super().write(data[:2])

    output = PartialWriter()
    with open_archive(_zip([("a", b"1234567")])) as archive:
        archive.copy_to("a", output)
    assert output.getvalue() == b"1234567"


def test_entry_count_limit():
    with pytest.raises(ArchiveLimitExceeded, match="entry count"):
        with open_archive(
            _zip([("a", b""), ("b", b"")]), limits=_limits(max_entries=1)
        ):
            pytest.fail("archive should be rejected before processing entries")


def test_limit_failure_remains_terminal_if_caught():
    with pytest.raises(ArchiveLimitExceeded, match="member size"):
        with open_archive(
            _zip([("a", b"12")]), limits=_limits(max_member_bytes=1)
        ) as archive:
            with pytest.raises(ArchiveLimitExceeded):
                archive.read_bytes("a")
            # Exiting normally must not hide the failure.


def test_independent_threads_have_separate_budgets():
    barrier = Barrier(2)

    def convert_one(_):
        with open_archive(
            _zip([("a", b"12")]), limits=_limits(max_total_bytes=2)
        ) as archive:
            barrier.wait(timeout=5)
            return archive.read_bytes("a")

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(convert_one, range(2))) == [b"12", b"12"]


@pytest.mark.parametrize(
    "options, message",
    [({"max_depth": 1}, "nesting depth"), ({"max_entries": 1}, "entry count")],
)
def test_nested_zip_limits_are_terminal(converter, options, message):
    inner = _zip([("message.txt", b"hello")]).getvalue()
    outer = _zip([("inner.zip", inner)])
    with pytest.raises(ArchiveLimitExceeded, match=message):
        converter.convert_stream(
            outer,
            stream_info=StreamInfo(extension=".zip"),
            archive_limits=_limits(**options),
        )


def test_nested_zip_shares_byte_budget(converter):
    inner = _zip([("message.txt", b"hello")]).getvalue()
    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
        converter.convert_stream(
            _zip([("inner.zip", inner)]),
            stream_info=StreamInfo(extension=".zip"),
            archive_limits=_limits(max_total_bytes=len(inner) + 4),
        )


def test_direct_zip_converter_preserves_budget_in_nested_markitdown(converter):
    inner = _zip([("message.txt", b"hello")]).getvalue()
    with pytest.raises(ArchiveLimitExceeded, match="nesting depth"):
        ZipConverter(markitdown=converter).convert(
            _zip([("inner.zip", inner)]),
            StreamInfo(extension=".zip"),
            archive_limits=_limits(max_depth=1),
        )


def test_instance_defaults_per_call_override_and_fresh_budget():
    converter = MarkItDown(
        archive_limits=_limits(max_member_bytes=3, max_total_bytes=3)
    )
    for _ in range(2):
        result = converter.convert_stream(
            _zip([("a.txt", b"abc")]), stream_info=StreamInfo(extension=".zip")
        )
        assert "abc" in result.markdown
    with pytest.raises(ArchiveLimitExceeded, match="member size"):
        converter.convert_stream(
            _zip([("a.txt", b"abcd")]),
            stream_info=StreamInfo(extension=".zip"),
            archive_limits=None,
        )
    result = converter.convert_stream(
        _zip([("a.txt", b"abcd")]),
        stream_info=StreamInfo(extension=".zip"),
        archive_limits=_limits(max_member_bytes=4, max_total_bytes=4),
    )
    assert "abcd" in result.markdown


def test_dispatcher_does_not_fall_back_after_limit():
    class Fallback(DocumentConverter):
        def accepts(self, *args, **kwargs):
            return True

        def convert(self, *args, **kwargs):
            pytest.fail("resource failure must not reach a fallback converter")

    converter = MarkItDown(enable_builtins=False)
    converter.register_converter(Fallback(), priority=100)
    converter.register_converter(ZipConverter(markitdown=converter))
    with pytest.raises(ArchiveLimitExceeded):
        converter.convert_stream(
            _zip([("a", b"ab")]),
            stream_info=StreamInfo(extension=".zip"),
            archive_limits=_limits(max_member_bytes=1),
        )


def test_ordinary_fallback_attempts_share_budget():
    class Reader(DocumentConverter):
        def accepts(self, *args, **kwargs):
            return True

        def convert(self, file_stream, *args, **kwargs):
            with open_archive(file_stream) as archive:
                archive.read_bytes("a")
            raise ValueError("ordinary conversion failure")

    converter = MarkItDown(enable_builtins=False)
    converter.register_converter(Reader())
    converter.register_converter(Reader())
    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
        converter.convert_stream(
            _zip([("a", b"12")]),
            stream_info=StreamInfo(extension=".zip"),
            archive_limits=_limits(max_total_bytes=3),
        )


def _epub(large_part):
    parts = {
        "META-INF/container.xml": b'<container><rootfile full-path="book.opf"/></container>',
        "book.opf": b'<package><manifest><item id="c" href="chapter.xhtml"/></manifest><spine><itemref idref="c"/></spine></package>',
        "chapter.xhtml": b"<html><body>chapter</body></html>",
    }
    parts[large_part] += b" " * 512
    return _zip(parts.items())


@pytest.mark.parametrize(
    "part", ["META-INF/container.xml", "book.opf", "chapter.xhtml"]
)
@pytest.mark.parametrize("nested", [False, True])
def test_all_epub_reads_are_bounded(converter, part, nested):
    epub = _epub(part)
    limits = _limits(max_compression_ratio=2, ratio_grace_bytes=256)
    with pytest.raises(ArchiveLimitExceeded, match="compression ratio"):
        if nested:
            converter.convert_stream(
                _zip([("book.epub", epub.getvalue())], zipfile.ZIP_STORED),
                stream_info=StreamInfo(extension=".zip"),
                archive_limits=limits,
            )
        else:
            EpubConverter().convert(
                epub, StreamInfo(extension=".epub"), archive_limits=limits
            )


@pytest.mark.parametrize("part", ["word/document.xml", "unused.bin"])
def test_docx_preprocessing_bounds_transformed_and_unused_members(part):
    with pytest.raises(ArchiveLimitExceeded, match="member size"):
        pre_process_docx(
            _zip([(part, b"a" * 129)]), archive_limits=_limits(max_member_bytes=128)
        )


def test_xlsx_repair_bounds_all_members():
    with pytest.raises(ArchiveLimitExceeded, match="member size"):
        with archive_context(_limits(max_member_bytes=128)):
            _repair_sheetview_show_zeroes(_zip([("unused.bin", b"a" * 129)]))


def test_xlsx_image_relationship_reads_are_bounded():
    with pytest.raises(ArchiveLimitExceeded, match="member size"):
        with archive_context(_limits(max_member_bytes=128)):
            _XlsxImages(_zip([("_rels/.rels", b"a" * 129)]))
