"""ZIP conversion and forwarding options to nested converters."""

import io
import os
import struct
import zipfile
from typing import Any, BinaryIO, Optional
from unittest.mock import Mock

import pytest

from markitdown import (
    ArchiveLimitExceeded,
    ArchiveLimits,
    DocumentConverter,
    DocumentConverterResult,
    MarkItDown,
    StreamInfo,
)
from markitdown._archive import archive_context, open_archive
from markitdown.converters._zip_converter import ZipConverter

if __name__ == "__main__":
    from _archive_helpers import (
        _UNSUPPORTED_METHODS,
        _limits,
        _understated_member_archive,
        _zip,
        _zip_with_bad_crc,
    )
else:
    from ._archive_helpers import (
        _UNSUPPORTED_METHODS,
        _limits,
        _understated_member_archive,
        _zip,
        _zip_with_bad_crc,
    )

# Nested conversion

TEST_FILES_DIR = os.path.join(os.path.dirname(__file__), "test_files")


class _RecordingConverter(DocumentConverter):
    def __init__(self):
        super().__init__()
        self.seen_kwargs = []

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> bool:
        return (stream_info.extension or "").lower() == ".txt"

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        self.seen_kwargs.append(dict(kwargs))
        return DocumentConverterResult(markdown=file_stream.read().decode("utf-8"))


def test_zip_forwards_kwargs_to_nested_converters() -> None:
    markitdown = MarkItDown(enable_builtins=False)
    recorder = _RecordingConverter()
    markitdown.register_converter(recorder)
    markitdown.register_converter(ZipConverter(markitdown=markitdown))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "Hello world")
    buf.seek(0)

    result = markitdown.convert_stream(
        buf,
        stream_info=StreamInfo(mimetype="application/zip", extension=".zip"),
        keep_data_uris=True,
    )

    assert "Hello world" in result.markdown
    assert len(recorder.seen_kwargs) == 1
    assert recorder.seen_kwargs[0].get("keep_data_uris") is True


def test_zip_does_not_forward_outer_file_metadata() -> None:
    """The archive's own extension/url must not override a member's."""
    markitdown = MarkItDown(enable_builtins=False)
    recorder = _RecordingConverter()
    markitdown.register_converter(recorder)
    markitdown.register_converter(ZipConverter(markitdown=markitdown))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "Hello world")
    buf.seek(0)

    result = markitdown.convert_stream(
        buf,
        stream_info=StreamInfo(
            mimetype="application/zip",
            extension=".zip",
            url="https://example.com/archive.zip",
        ),
    )

    assert "Hello world" in result.markdown
    assert len(recorder.seen_kwargs) == 1
    # The member sees its own extension, not the archive's
    assert recorder.seen_kwargs[0].get("file_extension") == ".txt"
    assert "url" not in recorder.seen_kwargs[0]


def test_zip_member_reaches_its_own_converter() -> None:
    """A ZIP-based member (docx) must not be unpacked as a nested archive."""
    markitdown = MarkItDown()
    result = markitdown.convert(
        os.path.join(TEST_FILES_DIR, "test_files.zip"),
    )

    assert "## File: test.docx" in result.markdown
    # Raw OOXML parts would appear if the docx were treated as a plain zip
    assert "[Content_Types].xml" not in result.markdown


@pytest.mark.parametrize(
    "archive_url",
    [None, "https://example.test/archive.zip"],
    ids=["no_archive_url", "with_archive_url"],
)
def test_zip_member_docx_converts_as_docx(archive_url: Optional[str]) -> None:
    """A DOCX member converts via the DOCX converter, archive URL or not.

    Regression: the archive's own file_extension/url used to be forwarded into
    the nested convert_stream call, where they take precedence over the
    member's StreamInfo -- so the DOCX was re-selected as a ZIP and unpacked
    into its raw OOXML parts instead of being converted.
    """
    markitdown = MarkItDown()
    docx_path = os.path.join(TEST_FILES_DIR, "test.docx")
    standalone = markitdown.convert(docx_path).markdown

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.write(docx_path, "test.docx")
    buf.seek(0)

    result = markitdown.convert_stream(
        buf,
        stream_info=StreamInfo(extension=".zip", url=archive_url),
    ).markdown

    assert "## File: test.docx" in result
    # The member's real conversion output is present ...
    assert standalone.strip() in result
    # ... and it was not unpacked as a nested archive
    assert "word/document.xml" not in result
    assert "[Content_Types].xml" not in result


# Conversion regressions


def test_zip_duplicate_filenames_preserve_each_entry() -> None:
    """Same-named ZIP entries must retain their own content and archive order."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("notes.txt", "First archived entry.")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("notes.txt", "Second archived entry.")
    buf.seek(0)

    result = MarkItDown().convert_stream(
        buf, stream_info=StreamInfo(extension=".zip", filename="duplicate.zip")
    )

    assert result.markdown == (
        "Content from the zip file `duplicate.zip`:\n\n"
        "## File: notes.txt\n\nFirst archived entry.\n\n"
        "## File: notes.txt\n\nSecond archived entry."
    )


def test_zip_stream_no_filename_header() -> None:
    """Regression test: ZipConverter must not render the literal string 'None'
    in the output header when the stream has no associated URL, local path, or
    filename (e.g. when called via convert_stream() without stream_info)."""
    markitdown = MarkItDown()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "Hello world")
    buf.seek(0)

    result = markitdown.convert_stream(
        buf, stream_info=StreamInfo(mimetype="application/zip")
    )
    assert result.markdown.startswith("Content from the zip file `(unknown)`:\n\n")
    assert "Hello world" in result.markdown


def _create_zip_with_raw_filename(raw_bytes: bytes, content: str) -> io.BytesIO:
    """Create an in-memory ZIP archive whose entry filename has bit 11 unset."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zinfo = zipfile.ZipInfo()
        # Use an ASCII placeholder so Python's zipfile does not set UTF-8 bit 11
        zinfo.filename = "A" * len(raw_bytes)
        zinfo.flag_bits = 0
        zf.writestr(zinfo, content)

    data = bytearray(buf.getvalue())
    placeholder = b"A" * len(raw_bytes)
    idx = 0
    while True:
        pos = data.find(placeholder, idx)
        if pos == -1:
            break
        data[pos : pos + len(raw_bytes)] = raw_bytes
        idx = pos + len(raw_bytes)

    return io.BytesIO(bytes(data))


@pytest.mark.parametrize(
    "filename, encoding, content",
    [
        ("刘雄军电动2017秋期中.txt", "gbk", "Chinese text in zip"),
        ("日本語ドキュメント.txt", "cp932", "Japanese text in zip"),
        ("café_déjà_vu.txt", "utf-8", "Accented text in zip"),
    ],
    ids=["chinese_gbk", "japanese_cp932", "utf8_no_bit11"],
)
def test_zip_filename_decoding_without_bit_11(
    filename: str, encoding: str, content: str
) -> None:
    """Non-ASCII ZIP member filenames without bit 11 set must decode correctly."""
    raw_bytes = filename.encode(encoding)
    buf = _create_zip_with_raw_filename(raw_bytes, content)

    result = MarkItDown().convert_stream(
        buf,
        stream_info=StreamInfo(extension=".zip", filename="test_enc.zip"),
    )

    assert f"## File: {filename}" in result.markdown
    assert content in result.markdown


def test_zip_metadata_encoding_override() -> None:
    """Explicit metadata_encoding parameter overrides automatic detection."""
    filename = "许甫荣理力2016秋期末.txt"
    raw_bytes = filename.encode("gbk")
    buf = _create_zip_with_raw_filename(raw_bytes, "Physics notes")

    result = MarkItDown().convert_stream(
        buf,
        stream_info=StreamInfo(extension=".zip", filename="override.zip"),
        metadata_encoding="gbk",
    )

    assert f"## File: {filename}" in result.markdown
    assert f"## File: {filename}" in result.markdown
    assert "Physics notes" in result.markdown


@pytest.mark.parametrize(
    "raw_bytes, expected_heading",
    [
        ("表.txt".encode("cp932"), "## File: 表.txt"),
        ("subdir\\表.txt".encode("cp932"), "## File: subdir/表.txt" if os.sep == "\\" else "## File: subdir\\表.txt"),
    ],
    ids=["cp932_trail_5c", "cp932_trail_5c_with_dir_sep"],
)
def test_zip_metadata_encoding_cp932_trail_byte_5c(
    raw_bytes: bytes, expected_heading: str
) -> None:
    """Trail byte 0x5C in CP932 must not be corrupted by Windows separator normalization."""
    buf = _create_zip_with_raw_filename(raw_bytes, "CP932 trail 0x5C content")

    result = MarkItDown().convert_stream(
        buf,
        stream_info=StreamInfo(extension=".zip", filename="cp932_5c.zip"),
        metadata_encoding="cp932",
    )

    assert expected_heading in result.markdown
    assert "CP932 trail 0x5C content" in result.markdown


# Archive limits


@pytest.fixture(scope="module")
def converter():
    return MarkItDown()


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


@pytest.mark.parametrize("declared_size", [0, 10])
def test_deflate_prefix_crc_cannot_hide_expansion(declared_size):
    stream = _understated_member_archive(
        zipfile.ZIP_DEFLATED, declared_size=declared_size
    )
    # The standard reader successfully returns just the advertised prefix.
    with zipfile.ZipFile(stream) as archive:
        assert archive.read("bad.txt") == b"A" * declared_size

    stream.seek(0)
    output = io.BytesIO()
    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
        with archive_context(
            ArchiveLimits(max_member_bytes=16, max_total_bytes=16)
        ) as budget:
            with open_archive(stream) as archive:
                archive.copy_to("bad.txt", output)
    assert budget.bytes_read >= zipfile.ZipExtFile.MIN_READ_SIZE
    assert output.getvalue() == b""


def test_deflate_prefix_crc_retries_charge_hidden_output():
    stream = _understated_member_archive(zipfile.ZIP_DEFLATED)
    limits = ArchiveLimits(max_member_bytes=16, max_total_bytes=8 * 1024)
    with pytest.raises(ArchiveLimitExceeded, match="total expansion"):
        with archive_context(limits) as budget:
            with open_archive(stream) as archive:
                with pytest.raises(zipfile.BadZipFile, match="CRC"):
                    archive.read_bytes("bad.txt")
                assert budget.bytes_read >= zipfile.ZipExtFile.MIN_READ_SIZE
                archive.read_bytes("bad.txt")


def test_deflate_crc_matching_extra_byte_still_rejects_size_mismatch():
    # Even a CRC chosen to match the extra byte must not permit a refund of
    # expanded output that ZipExtFile discarded after that byte.
    stream = _understated_member_archive(zipfile.ZIP_DEFLATED, crc_size=11)
    with pytest.raises(ArchiveLimitExceeded, match="expanded size"):
        with archive_context(ArchiveLimits(max_member_bytes=16)) as budget:
            with open_archive(stream) as archive:
                archive.read_bytes("bad.txt")
    assert budget.bytes_read >= zipfile.ZipExtFile.MIN_READ_SIZE


def test_deflate_size_mismatch_after_a_full_chunk_is_rejected():
    declared_size = 65535
    stream = _understated_member_archive(
        zipfile.ZIP_DEFLATED, declared_size=declared_size, crc_size=65536
    )
    with pytest.raises(ArchiveLimitExceeded, match="expanded size"):
        with archive_context() as budget:
            with open_archive(stream) as archive:
                archive.read_bytes("bad.txt")
    assert budget.bytes_read >= 65536


def test_deflate_output_shorter_than_declared_is_rejected():
    stream = _understated_member_archive(zipfile.ZIP_DEFLATED, declared_size=65537)
    with pytest.raises(ArchiveLimitExceeded, match="expanded size"):
        with open_archive(stream) as archive:
            archive.read_bytes("bad.txt")


@pytest.mark.parametrize("size", [65535, 65536, 65537])
def test_valid_deflate_members_at_chunk_boundaries(size):
    stream = io.BytesIO()
    payload = b"A" * size
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("valid", payload)
        archive.writestr("empty", b"")
    stream.seek(0)
    with archive_context(
        ArchiveLimits(max_member_bytes=size, max_total_bytes=size)
    ) as budget:
        with open_archive(stream) as archive:
            assert archive.read_bytes("valid") == payload
            assert archive.read_bytes("empty") == b""
        assert budget.bytes_read == size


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


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
