"""Uninspectable rasters must not bypass OCR image limits or caption checks."""

import base64
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image, UnidentifiedImageError
import pytest

from markitdown import MarkItDown, ResourceLimitExceeded, StreamInfo
from markitdown.converters import PptxConverter
from markitdown_ocr import (
    DocxConverterWithOCR,
    LLMVisionOCRService,
    OCRLimits,
    PptxConverterWithOCR,
    XlsxConverterWithOCR,
)


def _png():
    output = io.BytesIO()
    with Image.new("RGB", (10, 10), "red") as image:
        image.save(output, format="PNG")
    return output.getvalue()


def _client():
    client = Mock()
    client.chat.completions.create.return_value.choices = [
        SimpleNamespace(message=SimpleNamespace(content="recognized"))
    ]
    return client


@pytest.fixture
def unsupported_raster(monkeypatch):
    payload = _png()
    Image.init()
    # A real raster with no available decoder, like an unsupported HEIF image.
    # Exercise Pillow's actual identification failure without mocking Image.open.
    monkeypatch.setattr(Image, "ID", [name for name in Image.ID if name != "PNG"])
    with pytest.raises(UnidentifiedImageError):
        Image.open(io.BytesIO(payload))
    return payload


@pytest.mark.parametrize("mime", [None, "image/png", "image/svg+xml"])
def test_unidentified_raster_is_rejected_before_encoding(
    monkeypatch, unsupported_raster, mime
):
    encode = Mock(side_effect=AssertionError("must not encode"))
    monkeypatch.setattr(base64, "b64encode", encode)
    client = _client()
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_pixels=99)
    )
    stream = io.BytesIO(unsupported_raster)
    with pytest.raises(ResourceLimitExceeded, match="cannot be verified"):
        service.extract_text(stream, stream_info=StreamInfo(mimetype=mime))
    assert stream.tell() == 0
    encode.assert_not_called()
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize(
    "converter", [DocxConverterWithOCR, PptxConverterWithOCR, XlsxConverterWithOCR]
)
@pytest.mark.parametrize("custom_service", [False, True])
def test_office_rejects_unidentified_rasters_before_service(
    monkeypatch, unsupported_raster, converter, custom_service
):
    service = (
        Mock()
        if custom_service
        else LLMVisionOCRService(
            _client(), "vision", ocr_limits=OCRLimits(max_image_pixels=99)
        )
    )
    recognize = Mock(side_effect=AssertionError("must not forward"))
    monkeypatch.setattr(service, "extract_text", recognize)
    stream = io.BytesIO(unsupported_raster)
    with pytest.raises(ResourceLimitExceeded, match="cannot be verified"):
        converter(service)._image_to_html(stream, StreamInfo(mimetype="image/svg+xml"))
    assert stream.tell() == 0
    recognize.assert_not_called()


def test_unidentified_pptx_image_is_rejected_before_native_caption(
    monkeypatch, unsupported_raster
):
    caption = Mock(return_value="caption")
    monkeypatch.setattr(PptxConverter, "_convert_picture_to_markdown", caption)
    service = Mock()
    shape = SimpleNamespace(image=SimpleNamespace(blob=unsupported_raster))
    with pytest.raises(ResourceLimitExceeded, match="cannot be verified"):
        PptxConverterWithOCR(service)._convert_picture_to_markdown(shape)
    caption.assert_not_called()
    service.extract_text.assert_not_called()


def test_unidentified_docx_image_cannot_trigger_converter_fallback(unsupported_raster):
    client = _client()
    service = LLMVisionOCRService(client, "vision")
    converter = MarkItDown(enable_builtins=False)
    converter.register_converter(DocxConverterWithOCR(service), priority=0)
    fallback = Mock()
    fallback.accepts.return_value = True
    converter.register_converter(fallback, priority=1)
    path = Path(__file__).parent / "ocr_test_data" / "docx_image_start.docx"
    with pytest.raises(ResourceLimitExceeded, match="cannot be verified"):
        converter.convert_stream(
            io.BytesIO(path.read_bytes()), stream_info=StreamInfo(extension=".docx")
        )
    client.chat.completions.create.assert_not_called()
    fallback.convert.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        b"not an image",
        b'<html><svg xmlns="http://www.w3.org/2000/svg"/></html>',
        b'<svg xmlns="http://example.test/not-svg"/>',
        b'<svg xmlns="http://www.w3.org/2000/svg">',
        b'<svg xmlns="http://www.w3.org/2000/svg"/>trailing data',
        b'<!DOCTYPE svg [<!ENTITY x "expanded">]>'
        b'<svg xmlns="http://www.w3.org/2000/svg">&x;</svg>',
        b'<!DOCTYPE svg SYSTEM "https://example.test/svg.dtd">'
        b'<svg xmlns="http://www.w3.org/2000/svg"/>',
    ],
    ids=[
        "unknown",
        "nested-svg",
        "wrong-namespace",
        "unclosed",
        "trailing",
        "entity",
        "dtd",
    ],
)
def test_svg_mime_does_not_allow_invalid_or_unsafe_xml(monkeypatch, payload):
    encode = Mock(side_effect=AssertionError("must not encode"))
    monkeypatch.setattr(base64, "b64encode", encode)
    client = _client()
    with pytest.raises(ResourceLimitExceeded, match="cannot be verified"):
        LLMVisionOCRService(client, "vision").extract_text(
            io.BytesIO(payload), stream_info=StreamInfo(mimetype="image/svg+xml")
        )
    encode.assert_not_called()
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg"><text>hello</text></svg>',
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!-- drawing --><s:svg xmlns:s="http://www.w3.org/2000/svg">'
        "<s:text>hello</s:text></s:svg>",
    ],
    ids=["default-namespace", "prefixed-utf16"],
)
@pytest.mark.parametrize("mime", [None, "image/svg+xml"])
def test_verified_svg_remains_supported_with_or_without_metadata(payload, mime):
    if isinstance(payload, str):
        payload = payload.encode("utf-16")
    client = _client()
    service = LLMVisionOCRService(client, "vision")
    result = service.extract_text(
        io.BytesIO(payload), stream_info=StreamInfo(mimetype=mime)
    )
    assert result.text == "recognized"
    request = client.chat.completions.create.call_args.kwargs
    assert request["messages"][0]["content"][1]["image_url"]["url"] == (
        "data:image/svg+xml;base64," + base64.b64encode(payload).decode("ascii")
    )


def test_verified_svg_still_obeys_byte_limit():
    payload = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    client = _client()
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_bytes=len(payload) - 1)
    )
    with pytest.raises(ResourceLimitExceeded, match="byte limit"):
        service.extract_text(io.BytesIO(payload))
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize(
    "converter", [DocxConverterWithOCR, PptxConverterWithOCR, XlsxConverterWithOCR]
)
def test_office_rejects_unreadable_raster_headers_before_service(converter):
    payload = _png()[:32]
    with pytest.raises(OSError):
        Image.open(io.BytesIO(payload))
    service = Mock()
    with pytest.raises(ResourceLimitExceeded, match="cannot be verified"):
        converter(service)._image_to_html(
            io.BytesIO(payload), StreamInfo(mimetype="image/png")
        )
    service.extract_text.assert_not_called()
