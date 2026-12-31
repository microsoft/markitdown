"""Image conversion, captions, and media metadata."""

import base64
import io
import os
import re
import shutil
import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, Optional
from unittest.mock import MagicMock

import pytest

import markitdown.converters._image_converter as image_module
from markitdown import (
    DocumentConverterResult,
    FileConversionException,
    MarkItDown,
    ResourceLimitExceeded,
    StreamInfo,
)
from markitdown.converters import ImageConverter

# Image captions

IMAGE_FILE = Path(__file__).parent / "test_files" / "test.jpg"


@pytest.mark.parametrize("metadata", [{}, {"Title": "Image title"}])
@pytest.mark.parametrize("use_dispatcher", [False, True])
def test_image_caption_errors_propagate(
    metadata: dict[str, str],
    use_dispatcher: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        image_module, "exiftool_metadata", MagicMock(return_value=metadata)
    )
    error = RuntimeError("Caption request failed after client retries")
    client = MagicMock()
    client.chat.completions.create.side_effect = error

    if use_dispatcher:
        md = MarkItDown(llm_client=client, llm_model="test-model")
        with pytest.raises(FileConversionException, match=str(error)) as conversion_exc:
            md.convert(IMAGE_FILE)

        attempts = conversion_exc.value.attempts
        assert attempts is not None
        assert any(
            isinstance(attempt.converter, ImageConverter)
            and attempt.exc_info is not None
            and attempt.exc_info[1] is error
            for attempt in attempts
        )
    else:
        prefix = b"ignored prefix"
        stream = io.BytesIO(prefix + IMAGE_FILE.read_bytes())
        stream.seek(len(prefix))
        with pytest.raises(RuntimeError) as caption_exc:
            ImageConverter().convert(
                stream,
                StreamInfo(extension=".jpg", mimetype="image/jpeg"),
                llm_client=client,
                llm_model="test-model",
            )

        assert caption_exc.value is error
        assert stream.tell() == len(prefix)
        client.chat.completions.create.assert_called_once()


def test_image_caption_error_allows_fallback() -> None:
    client = MagicMock()
    client.chat.completions.create.side_effect = RuntimeError("Caption request failed")
    image = IMAGE_FILE.read_bytes()

    class FallbackImageConverter(ImageConverter):
        def convert(
            self,
            file_stream: BinaryIO,
            stream_info: StreamInfo,
            **kwargs: Any,
        ) -> DocumentConverterResult:
            assert client.chat.completions.create.called
            assert file_stream.read() == image
            return DocumentConverterResult(markdown="Fallback image description")

    md = MarkItDown(llm_client=client, llm_model="test-model", exiftool_path="")
    md.register_converter(FallbackImageConverter(), priority=10)
    prefix = b"ignored prefix"
    stream = io.BytesIO(prefix + image)
    stream.seek(len(prefix))

    result = md.convert_stream(
        stream, stream_info=StreamInfo(extension=".jpg", mimetype="image/jpeg")
    )

    assert result.markdown == "Fallback image description"
    assert stream.tell() == len(prefix)


@pytest.mark.parametrize("metadata", [{}, {"Title": "Image title"}])
@pytest.mark.parametrize("caption", [None, "  Image caption.  "])
def test_image_successful_caption_response_is_unchanged(
    metadata: dict[str, str],
    caption: Optional[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        image_module, "exiftool_metadata", MagicMock(return_value=metadata)
    )
    client = MagicMock()
    client.chat.completions.create.return_value.choices[0].message.content = caption

    result = ImageConverter().convert(
        io.BytesIO(IMAGE_FILE.read_bytes()),
        StreamInfo(extension=".jpg", mimetype="image/jpeg"),
        llm_client=client,
        llm_model="test-model",
    )

    expected = "Title: Image title\n" if metadata else ""
    if caption is not None:
        expected += "\n# Description:\nImage caption.\n"
    assert result.markdown == expected
    client.chat.completions.create.assert_called_once()


@pytest.mark.parametrize("metadata", [{}, {"Title": "Image title"}])
def test_image_without_llm_is_unchanged(
    metadata: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        image_module, "exiftool_metadata", MagicMock(return_value=metadata)
    )
    description = MagicMock()
    monkeypatch.setattr(ImageConverter, "_get_llm_description", description)

    result = ImageConverter().convert(
        io.BytesIO(IMAGE_FILE.read_bytes()),
        StreamInfo(extension=".jpg", mimetype="image/jpeg"),
    )

    assert result.markdown == ("Title: Image title\n" if metadata else "")
    description.assert_not_called()


# Conversion regressions

# Skip exiftool tests if not installed
skip_exiftool = shutil.which("exiftool") is None

TEST_FILES_DIR = os.path.join(os.path.dirname(__file__), "test_files")

JPG_TEST_EXIFTOOL = {
    "Author": "AutoGen Authors",
    "Title": "AutoGen: Enabling Next-Gen LLM Applications via Multi-Agent Conversation",
    "Description": "AutoGen enables diverse LLM-based applications",
    "ImageSize": "1615x1967",
    "DateTimeOriginal": "2024:03:14 22:10:00",
}

MP3_TEST_EXIFTOOL = {
    "Title": "f67a499e-a7d0-4ca3-a49b-358bd934ae3e",
    "Artist": "Artist Name Test String",
    "Album": "Album Name Test String",
    "SampleRate": "48000",
}


@pytest.mark.skipif(
    skip_exiftool,
    reason="do not run if exiftool is not installed",
)
def test_markitdown_exiftool(monkeypatch: pytest.MonkeyPatch) -> None:
    import speech_recognition as sr

    # Decode audio locally, but avoid the remote speech service in metadata tests.
    monkeypatch.setattr(sr.Recognizer, "recognize_google", lambda *args, **kwargs: "")
    which_exiftool = shutil.which("exiftool")
    assert which_exiftool is not None

    # Test explicitly setting the location of exiftool
    markitdown = MarkItDown(exiftool_path=which_exiftool)
    result = markitdown.convert(os.path.join(TEST_FILES_DIR, "test.jpg"))
    for key in JPG_TEST_EXIFTOOL:
        target = f"{key}: {JPG_TEST_EXIFTOOL[key]}"
        assert target in result.text_content

    # Test setting the exiftool path through an environment variable
    monkeypatch.setenv("EXIFTOOL_PATH", which_exiftool)
    markitdown = MarkItDown()
    result = markitdown.convert(os.path.join(TEST_FILES_DIR, "test.jpg"))
    for key in JPG_TEST_EXIFTOOL:
        target = f"{key}: {JPG_TEST_EXIFTOOL[key]}"
        assert target in result.text_content

    # Test some other media types
    result = markitdown.convert(os.path.join(TEST_FILES_DIR, "test.mp3"))
    for key in MP3_TEST_EXIFTOOL:
        target = f"{key}: {MP3_TEST_EXIFTOOL[key]}"
        assert target in result.text_content


# ---------------------------------------------------------------------------
# Regression test for issue #1960:
# exiftool_path pointing to a nonexistent binary used to leak a raw
# FileNotFoundError. It should now be wrapped in RuntimeError with a
# message that includes the path.
# ---------------------------------------------------------------------------


def test_exiftool_metadata_with_nonexistent_binary():
    """#1960: nonexistent exiftool_path raises RuntimeError, not FileNotFoundError."""
    from markitdown.converters._exiftool import exiftool_metadata

    exiftool_path = "/this/does/not/exist/exiftool"
    with pytest.raises(
        RuntimeError,
        match=re.escape(f"Failed to invoke exiftool at {exiftool_path}"),
    ):
        exiftool_metadata(io.BytesIO(b""), exiftool_path=exiftool_path)


def test_exiftool_metadata_with_no_path():
    """Sanity check: exiftool_path=None still returns {} (early return)."""
    from markitdown.converters._exiftool import exiftool_metadata

    assert exiftool_metadata(io.BytesIO(b""), exiftool_path=None) == {}


def test_exiftool_metadata_invocation_oserror():
    """#1960: an OSError while running exiftool is wrapped, and the stream is restored."""
    from unittest.mock import patch

    from markitdown.converters._exiftool import exiftool_metadata

    def fake_run(args, **kwargs):
        # The version check succeeds ...
        if "-ver" in args:
            return SimpleNamespace(stdout="12.24\n")
        # ... but the actual metadata invocation fails.
        raise OSError("exiftool vanished")

    exiftool_path = "/usr/bin/exiftool"
    file_stream = io.BytesIO(b"0123456789")
    file_stream.seek(4)

    with patch("markitdown.converters._exiftool.subprocess.run", side_effect=fake_run):
        with pytest.raises(
            RuntimeError,
            match=re.escape(f"Failed to invoke exiftool at {exiftool_path}"),
        ):
            exiftool_metadata(file_stream, exiftool_path=exiftool_path)

    assert file_stream.tell() == 4


# ---------------------------------------------------------------------------
# TIFF (.tif / .tiff) single-page and multi-page support
# ---------------------------------------------------------------------------


def _make_minimal_tiff_bytes(width: int = 2, height: int = 2) -> bytes:
    """Build a minimal valid baseline uncompressed grayscale TIFF in pure Python."""
    pixel_data = bytes([128] * (width * height))
    ifd_offset = 8
    entries = [
        (256, 4, 1, width),  # ImageWidth
        (257, 4, 1, height),  # ImageLength
        (258, 3, 1, 8),  # BitsPerSample
        (259, 3, 1, 1),  # Compression (None)
        (262, 3, 1, 1),  # PhotometricInterpretation (BlackIsZero)
        (273, 4, 1, 0),  # StripOffsets (patched below)
        (278, 4, 1, height),  # RowsPerStrip
        (279, 4, 1, len(pixel_data)),  # StripByteCounts
    ]
    data_offset = ifd_offset + 2 + len(entries) * 12 + 4
    entries[5] = (273, 4, 1, data_offset)

    header = b"II" + struct.pack("<HI", 42, ifd_offset)
    ifd = struct.pack("<H", len(entries))
    for tag, field_type, count, value in entries:
        if field_type == 3:  # SHORT fits in first 2 bytes of 4-byte value field
            ifd += struct.pack("<HHIHH", tag, field_type, count, value, 0)
        else:
            ifd += struct.pack("<HHII", tag, field_type, count, value)
    next_ifd = struct.pack("<I", 0)
    return header + ifd + next_ifd + pixel_data


def _make_pillow_tiff_bytes(pages: list[tuple[tuple[int, int], str]]) -> bytes:
    """Synthesize a single-page or multi-page TIFF in memory using Pillow."""
    pil_image = pytest.importorskip("PIL.Image")
    frames = [pil_image.new(mode, size) for size, mode in pages]
    buffer = io.BytesIO()
    try:
        if len(frames) == 1:
            frames[0].save(buffer, format="TIFF")
        else:
            frames[0].save(
                buffer,
                format="TIFF",
                save_all=True,
                append_images=frames[1:],
            )
        return buffer.getvalue()
    finally:
        for frame in frames:
            frame.close()


@pytest.mark.parametrize(
    "stream_info, expected",
    [
        (StreamInfo(extension=".tif"), True),
        (StreamInfo(extension=".tiff"), True),
        (StreamInfo(extension=".TIF"), True),
        (StreamInfo(extension=".TIFF"), True),
        (StreamInfo(mimetype="image/tiff"), True),
        (StreamInfo(mimetype="IMAGE/TIFF"), True),
        (StreamInfo(mimetype="image/tiff-fx"), True),
        (StreamInfo(extension=".bmp", mimetype="image/bmp"), False),
        (StreamInfo(extension=".bin", mimetype="application/octet-stream"), False),
    ],
)
def test_image_converter_accepts_tiff(stream_info: StreamInfo, expected: bool) -> None:
    stream = io.BytesIO(_make_minimal_tiff_bytes())
    assert ImageConverter().accepts(stream, stream_info) is expected
    assert stream.tell() == 0


@pytest.mark.parametrize(
    "stream_info",
    [
        StreamInfo(extension=".tif"),
        StreamInfo(extension=".tiff"),
        StreamInfo(mimetype="image/tiff"),
        StreamInfo(extension=".tiff", mimetype="image/tiff"),
    ],
)
def test_tiff_single_page_without_llm(
    stream_info: StreamInfo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))
    tiff_bytes = _make_minimal_tiff_bytes(width=12, height=8)
    stream = io.BytesIO(tiff_bytes)

    result = ImageConverter().convert(stream, stream_info)

    assert stream.tell() == 0
    if image_module._PIL_IMAGE is not None:
        assert result.markdown == "ImageSize: 12x8\n"
    else:
        assert result.markdown == ""


def test_tiff_single_page_merges_exiftool_metadata_without_duplicating_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PIL.Image")
    tiff_bytes = _make_pillow_tiff_bytes([((16, 10), "RGB")])

    # When exiftool lacks ImageSize, Pillow fills it in at the canonical position.
    monkeypatch.setattr(
        image_module,
        "exiftool_metadata",
        MagicMock(return_value={"Title": "Scan 1", "Author": "Alice"}),
    )
    result = ImageConverter().convert(
        io.BytesIO(tiff_bytes),
        StreamInfo(extension=".tiff", mimetype="image/tiff"),
    )
    assert result.markdown == "ImageSize: 16x10\nTitle: Scan 1\nAuthor: Alice\n"

    # When exiftool already provides ImageSize, it is preserved without duplication.
    monkeypatch.setattr(
        image_module,
        "exiftool_metadata",
        MagicMock(return_value={"ImageSize": "16x10", "Title": "Scan 1"}),
    )
    result = ImageConverter().convert(
        io.BytesIO(tiff_bytes),
        StreamInfo(extension=".tiff", mimetype="image/tiff"),
    )
    assert result.markdown == "ImageSize: 16x10\nTitle: Scan 1\n"


@pytest.mark.parametrize("mode", ["1", "L", "LA", "P", "RGB", "RGBA", "CMYK", "I;16"])
def test_tiff_single_page_with_llm_converts_frame_to_png(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))

    tiff_bytes = _make_pillow_tiff_bytes([((10, 6), mode)])
    client = MagicMock()
    client.chat.completions.create.return_value.choices[0].message.content = (
        "  Single page caption.  "
    )

    prefix = b"ignored prefix"
    stream = io.BytesIO(prefix + tiff_bytes)
    stream.seek(len(prefix))

    result = ImageConverter().convert(
        stream,
        StreamInfo(extension=".tif", mimetype="image/tiff"),
        llm_client=client,
        llm_model="test-model",
        llm_prompt="Describe page.",
    )

    assert stream.tell() == len(prefix)
    assert (
        result.markdown == "ImageSize: 10x6\n\n# Description:\nSingle page caption.\n"
    )
    client.chat.completions.create.assert_called_once()

    call_kwargs = client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "test-model"
    content = call_kwargs["messages"][0]["content"]
    assert content[0]["text"] == "Describe page."
    data_uri = content[1]["image_url"]["url"]
    assert data_uri.startswith("data:image/png;base64,")
    png_bytes = base64.b64decode(data_uri.split(",", 1)[1])
    with pil_image.open(io.BytesIO(png_bytes)) as decoded:
        assert decoded.format == "PNG"
        assert decoded.size == (10, 6)


def test_tiff_multipage_without_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PIL.Image")
    monkeypatch.setattr(
        image_module,
        "exiftool_metadata",
        MagicMock(return_value={"Title": "Multi-page Fax"}),
    )

    tiff_bytes = _make_pillow_tiff_bytes(
        [((16, 24), "RGB"), ((32, 48), "L"), ((64, 32), "RGBA")]
    )
    stream = io.BytesIO(tiff_bytes)

    result = ImageConverter().convert(
        stream,
        StreamInfo(extension=".tiff", mimetype="image/tiff"),
    )

    assert stream.tell() == 0
    assert result.markdown == (
        "Title: Multi-page Fax\n\n"
        "## Page 1\n\n"
        "ImageSize: 16x24\n\n"
        "## Page 2\n\n"
        "ImageSize: 32x48\n\n"
        "## Page 3\n\n"
        "ImageSize: 64x32\n"
    )


def test_tiff_multipage_with_llm_captions_each_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))

    pages = [((12, 18), "RGB"), ((24, 14), "L"), ((20, 20), "CMYK")]
    tiff_bytes = _make_pillow_tiff_bytes(pages)

    responses = [
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=f"Page {i} text"))]
        )
        for i in range(1, 4)
    ]
    client = MagicMock()
    client.chat.completions.create.side_effect = responses

    result = ImageConverter().convert(
        io.BytesIO(tiff_bytes),
        StreamInfo(extension=".tif", mimetype="image/tiff"),
        llm_client=client,
        llm_model="test-model",
    )

    assert result.markdown == (
        "## Page 1\n\n"
        "ImageSize: 12x18\n\n"
        "### Description:\nPage 1 text\n\n"
        "## Page 2\n\n"
        "ImageSize: 24x14\n\n"
        "### Description:\nPage 2 text\n\n"
        "## Page 3\n\n"
        "ImageSize: 20x20\n\n"
        "### Description:\nPage 3 text\n"
    )
    assert client.chat.completions.create.call_count == 3

    for call, (expected_size, _) in zip(
        client.chat.completions.create.call_args_list, pages
    ):
        data_uri = call.kwargs["messages"][0]["content"][1]["image_url"]["url"]
        assert data_uri.startswith("data:image/png;base64,")
        png_bytes = base64.b64decode(data_uri.split(",", 1)[1])
        with pil_image.open(io.BytesIO(png_bytes)) as decoded:
            assert decoded.format == "PNG"
            assert decoded.size == expected_size


def test_tiff_end_to_end_via_markitdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))
    md = MarkItDown(exiftool_path="")

    # Local .tif (single page)
    single_file = tmp_path / "single.tif"
    single_bytes = _make_pillow_tiff_bytes([((14, 10), "RGB")])
    single_file.write_bytes(single_bytes)
    single_res = md.convert(single_file)
    assert "ImageSize: 14x10" in single_res.markdown

    # Local .tiff (multi-page)
    multi_file = tmp_path / "multi.tiff"
    multi_bytes = _make_pillow_tiff_bytes([((10, 20), "RGB"), ((30, 40), "L")])
    multi_file.write_bytes(multi_bytes)
    multi_res = md.convert(multi_file)
    assert "## Page 1" in multi_res.markdown
    assert "ImageSize: 10x20" in multi_res.markdown
    assert "## Page 2" in multi_res.markdown
    assert "ImageSize: 30x40" in multi_res.markdown

    # Raw stream auto-detected by Magika with no extension or mimetype hint
    stream_res = md.convert_stream(io.BytesIO(multi_bytes))
    assert "## Page 1" in stream_res.markdown
    assert "## Page 2" in stream_res.markdown


def test_tiff_fallback_when_pillow_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(image_module, "_PIL_IMAGE", None)
    monkeypatch.setattr(
        image_module,
        "exiftool_metadata",
        MagicMock(return_value={"Title": "Fallback TIFF"}),
    )

    client = MagicMock()
    client.chat.completions.create.return_value.choices[0].message.content = (
        "Fallback caption"
    )

    tiff_bytes = _make_minimal_tiff_bytes(width=4, height=4)
    prefix = b"offset"
    stream = io.BytesIO(prefix + tiff_bytes)
    stream.seek(len(prefix))

    result = ImageConverter().convert(
        stream,
        StreamInfo(extension=".tiff", mimetype="image/tiff"),
        llm_client=client,
        llm_model="test-model",
    )

    assert stream.tell() == len(prefix)
    assert (
        result.markdown == "Title: Fallback TIFF\n\n# Description:\nFallback caption\n"
    )
    data_uri = client.chat.completions.create.call_args.kwargs["messages"][0][
        "content"
    ][1]["image_url"]["url"]
    assert data_uri.startswith("data:image/tiff;base64,")


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"not a valid tiff image at all",
        b"II*\x00\x08\x00",  # truncated TIFF header
        b"II*\x00\x08\x00\x00\x00" + b"\xff\xfe\xfd\xfc" * 16,  # corrupted binary TIFF
        b"",
    ],
    ids=["plain_text", "truncated_header", "corrupted_binary", "empty"],
)
def test_tiff_corrupted_bytes_raise_file_conversion_exception(
    bad_bytes: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))

    prefix = b"hdr"
    stream = io.BytesIO(prefix + bad_bytes)
    stream.seek(len(prefix))

    with pytest.raises(FileConversionException, match="Failed to read TIFF image"):
        ImageConverter().convert(
            stream,
            StreamInfo(extension=".tiff", mimetype="image/tiff"),
        )
    assert stream.tell() == len(prefix)


def test_tiff_corrupted_binary_via_markitdown_surfaces_file_conversion_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))

    corrupted_binary = b"II*\x00\x08\x00\x00\x00" + b"\xff\xfe\xfd\xfc" * 16
    md = MarkItDown(exiftool_path="")

    with pytest.raises(
        FileConversionException, match="Failed to read TIFF image"
    ) as exc_info:
        md.convert_stream(
            io.BytesIO(corrupted_binary),
            stream_info=StreamInfo(extension=".tif", mimetype="image/tiff"),
        )

    assert exc_info.value.attempts is not None
    assert any(
        isinstance(attempt.converter, ImageConverter)
        for attempt in exc_info.value.attempts
    )


def test_tiff_multipage_handles_unreadable_frame_and_eof_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))

    class _PartiallyCorruptedTiff:
        n_frames = 3
        size = (20, 30)
        mode = "RGB"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def seek(self, idx: int) -> None:
            if idx == 0:
                self.size = (20, 30)
            elif idx == 1:
                raise OSError("Unsupported TIFF compression")
            elif idx == 2:
                raise EOFError("Truncated IFD chain")

    fake_pil = SimpleNamespace(
        open=MagicMock(return_value=_PartiallyCorruptedTiff()),
        DecompressionBombError=image_module._PIL_IMAGE.DecompressionBombError,
        DecompressionBombWarning=image_module._PIL_IMAGE.DecompressionBombWarning,
    )
    monkeypatch.setattr(image_module, "_PIL_IMAGE", fake_pil)

    result = ImageConverter().convert(
        io.BytesIO(_make_minimal_tiff_bytes()),
        StreamInfo(extension=".tiff", mimetype="image/tiff"),
    )

    assert result.markdown == (
        "## Page 1\n\n"
        "ImageSize: 20x30\n\n"
        "## Page 2\n\n"
        "[Unreadable or unsupported TIFF frame]\n"
    )


def test_tiff_llm_errors_propagate(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))

    error = RuntimeError("LLM API failure")
    client = MagicMock()
    client.chat.completions.create.side_effect = error

    tiff_bytes = _make_pillow_tiff_bytes([((10, 10), "RGB"), ((20, 20), "RGB")])
    stream = io.BytesIO(tiff_bytes)

    with pytest.raises(RuntimeError) as exc_info:
        ImageConverter().convert(
            stream,
            StreamInfo(extension=".tiff", mimetype="image/tiff"),
            llm_client=client,
            llm_model="test-model",
        )

    assert exc_info.value is error
    assert stream.tell() == 0


def test_tiff_decompression_bomb_raises_resource_limit_exceeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    monkeypatch.setattr(image_module, "exiftool_metadata", MagicMock(return_value={}))
    monkeypatch.setattr(pil_image, "MAX_IMAGE_PIXELS", 10)

    tiff_bytes = _make_pillow_tiff_bytes([((20, 20), "RGB")])
    md = MarkItDown(exiftool_path="")

    with pytest.raises(ResourceLimitExceeded, match="decompression limit"):
        md.convert_stream(
            io.BytesIO(tiff_bytes),
            stream_info=StreamInfo(extension=".tiff", mimetype="image/tiff"),
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
