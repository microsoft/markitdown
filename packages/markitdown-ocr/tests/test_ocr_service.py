"""OCR service requests, image validation, metadata, and shared Office policies."""

import base64
import inspect
import io
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import Mock

import pytest
from PIL import Image

from markitdown import MarkItDown, ResourceLimitExceeded, StreamInfo
from markitdown.converters import _pptx_converter
from markitdown_ocr import (
    DocxConverterWithOCR,
    LLMVisionOCRService,
    OCRLimits,
    OCRResult,
    PptxConverterWithOCR,
    XlsxConverterWithOCR,
)
from markitdown_ocr._limits import image_to_png
from markitdown_ocr._ocr_service import _extract_text_with_metadata
from markitdown_ocr._plugin import register_converters

from ._ocr_helpers import _client, _png, unsupported_raster

_Converter = DocxConverterWithOCR | PptxConverterWithOCR | XlsxConverterWithOCR
_CONVERTERS = [DocxConverterWithOCR, PptxConverterWithOCR, XlsxConverterWithOCR]
_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><text>recognized</text></svg>'
_INFO = StreamInfo(mimetype="image/svg+xml", extension=".svg", filename="drawing.svg")


# Image limits and vision requests


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
@pytest.mark.parametrize("field", ["max_image_pixels", "max_image_bytes"])
def test_invalid_limits(field, value):
    with pytest.raises(ValueError):
        OCRLimits(**{field: value})


@pytest.mark.parametrize("mime", [None, "image/png", "image/svg+xml"])
def test_mime_cannot_bypass_pixel_check(monkeypatch, mime):
    client = _client()
    encode = Mock(side_effect=AssertionError("must not encode"))
    monkeypatch.setattr(base64, "b64encode", encode)
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_pixels=99)
    )
    stream = io.BytesIO(_png())
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        service.extract_text(stream, stream_info=StreamInfo(mimetype=mime))
    assert stream.tell() == 0
    encode.assert_not_called()
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize("threshold", [40, 60], ids=["error", "warning"])
@pytest.mark.parametrize("mime", [None, "image/png"])
def test_pillow_bomb_is_terminal_with_or_without_mime(monkeypatch, threshold, mime):
    payload = _png()
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", threshold)
    client = _client()
    service = LLMVisionOCRService(client, "vision")
    with pytest.raises(ResourceLimitExceeded, match="Pillow"):
        service.extract_text(io.BytesIO(payload), stream_info=StreamInfo(mimetype=mime))
    client.chat.completions.create.assert_not_called()


def test_byte_limit_precedes_inspection_and_encoding_even_with_short_reads(monkeypatch):
    class ShortReads(io.BytesIO):
        consumed = 0

        def read(self, size=-1):
            assert 0 < size <= 11
            chunk = super().read(min(size, 3))
            self.consumed += len(chunk)
            return chunk

    opened = Mock(side_effect=AssertionError("must not inspect"))
    encode = Mock(side_effect=AssertionError("must not encode"))
    monkeypatch.setattr(Image, "open", opened)
    monkeypatch.setattr(base64, "b64encode", encode)
    client = _client()
    stream = ShortReads(b"a" * 100)
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_bytes=10)
    )
    with pytest.raises(ResourceLimitExceeded, match="byte"):
        service.extract_text(stream)
    assert stream.consumed == 11 and stream.tell() == 0
    opened.assert_not_called()
    encode.assert_not_called()
    client.chat.completions.create.assert_not_called()


def test_exact_image_limits_preserve_vision_request():
    payload = _png()
    client = _client()
    service = LLMVisionOCRService(
        client,
        "vision",
        ocr_limits=OCRLimits(max_image_pixels=100, max_image_bytes=len(payload)),
    )
    assert service.extract_text(io.BytesIO(payload)).text == "recognized"
    request = client.chat.completions.create.call_args.kwargs
    uri = request["messages"][0]["content"][1]["image_url"]["url"]
    assert uri == "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


def test_png_encoder_enforces_byte_limit_during_writes():
    with Image.new("RGB", (10, 10)) as image:
        with pytest.raises(ResourceLimitExceeded, match="byte"):
            image_to_png(image, OCRLimits(max_image_bytes=32))


@pytest.mark.parametrize(
    "converter", [DocxConverterWithOCR, PptxConverterWithOCR, XlsxConverterWithOCR]
)
def test_office_image_reads_are_bounded_before_ocr(converter):
    client = _client()
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_bytes=5)
    )
    with pytest.raises(ResourceLimitExceeded, match="byte"):
        converter(service)._image_to_html(
            io.BytesIO(b"123456"), StreamInfo(mimetype="image/png")
        )
    client.chat.completions.create.assert_not_called()


def test_plugin_passes_limits_to_service_and_all_converters():
    converter = MarkItDown(enable_builtins=False)
    limits = OCRLimits(max_image_pixels=100, max_image_bytes=1000)
    register_converters(
        converter, llm_client=_client(), llm_model="vision", ocr_limits=limits
    )
    for registered in converter._converters:
        assert registered.converter.ocr_service.limits is limits
        assert registered.converter.limits is limits


def test_ordinary_client_error_remains_recoverable():
    client = _client()
    client.chat.completions.create.side_effect = RuntimeError("service unavailable")
    result = LLMVisionOCRService(client, "vision").extract_text(io.BytesIO(_png()))
    assert result.error == "service unavailable"


def test_length_limited_completion_warns_and_keeps_partial_text():
    client = _client()
    choice = client.chat.completions.create.return_value.choices[0]
    choice.finish_reason = "length"
    choice.message.content = "  Invoice number: 123\nTotal: "
    stream = io.BytesIO(_png())

    with pytest.warns(RuntimeWarning, match="truncated") as caught:
        result = LLMVisionOCRService(client, "vision").extract_text(stream)

    assert result.text == "Invoice number: 123\nTotal:"
    assert result.error is None
    assert "Invoice" not in str(caught[0].message)
    assert stream.tell() == 0
    client.chat.completions.create.assert_called_once()


# Raster and SVG validation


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


# Office service overrides and policy precedence


@pytest.mark.parametrize("extension", ["docx", "pptx", "xlsx"])
@pytest.mark.parametrize("kind", ["byte", "pixel"])
@pytest.mark.parametrize("custom_service", [False, True])
@pytest.mark.parametrize("initial_service", [False, True])
def test_plugin_explicit_limits_survive_office_service_overrides(
    monkeypatch, extension, kind, custom_service, initial_service
):
    limits = (
        OCRLimits(max_image_bytes=32)
        if kind == "byte"
        else OCRLimits(max_image_pixels=1)
    )
    md = MarkItDown(enable_builtins=False)
    options = (
        {"llm_client": _client(), "llm_model": "vision"} if initial_service else {}
    )
    register_converters(md, ocr_limits=limits, **options)
    original_services = [item.converter.ocr_service for item in md._converters]
    fallback = Mock()
    fallback.accepts.return_value = True
    md.register_converter(fallback, priority=1)
    service = Mock() if custom_service else LLMVisionOCRService(_client(), "vision")
    if not custom_service:
        service_limits = service.limits
    recognize = Mock(return_value=OCRResult(text="recognized"))
    monkeypatch.setattr(service, "extract_text", recognize)
    caption = Mock(return_value="caption")
    monkeypatch.setattr(_pptx_converter, "llm_caption", caption)
    path = (
        Path(__file__).parent / "ocr_test_data" / f"{extension}_image_start.{extension}"
    )

    with pytest.raises(ResourceLimitExceeded, match=kind):
        md.convert_stream(
            io.BytesIO(path.read_bytes()),
            stream_info=StreamInfo(extension=f".{extension}"),
            ocr_service=service,
            llm_client=_client(),
            llm_model="vision",
        )

    recognize.assert_not_called()
    caption.assert_not_called()
    fallback.convert.assert_not_called()
    registered = [
        item.converter for item in md._converters if item.converter is not fallback
    ]
    for converter, original in zip(registered, original_services):
        assert converter.ocr_service is original
        assert converter.limits is limits
    if not custom_service:
        assert service.limits is service_limits


@pytest.mark.parametrize("converter_type", _CONVERTERS)
@pytest.mark.parametrize("kind", ["byte", "pixel"])
def test_office_without_explicit_limits_uses_active_service_before_ocr(
    monkeypatch, converter_type, kind
):
    payload = _png()
    limits = (
        OCRLimits(max_image_bytes=len(payload) - 1)
        if kind == "byte"
        else OCRLimits(max_image_pixels=99)
    )
    original = LLMVisionOCRService(_client(), "vision")
    converter = converter_type(original)
    override = LLMVisionOCRService(_client(), "vision", ocr_limits=limits)
    recognize = Mock(return_value=OCRResult(text="recognized"))
    monkeypatch.setattr(override, "extract_text", recognize)
    with pytest.raises(ResourceLimitExceeded, match=kind):
        converter._image_to_html(
            io.BytesIO(payload), StreamInfo(mimetype="image/png"), ocr_service=override
        )
    recognize.assert_not_called()
    assert converter.limits is original.limits


@pytest.mark.parametrize("converter_type", _CONVERTERS)
@pytest.mark.parametrize("custom_service", [False, True])
def test_office_service_override_can_relax_implicit_limits_without_state_changes(
    converter_type, custom_service
):
    original = LLMVisionOCRService(
        _client(), "vision", ocr_limits=OCRLimits(max_image_pixels=99)
    )
    converter = converter_type(original)

    def recognize(stream, **kwargs):
        assert converter.ocr_service is original
        assert converter.limits is original.limits
        return OCRResult(text="recognized")

    override = (
        Mock(extract_text=Mock(side_effect=recognize))
        if custom_service
        else LLMVisionOCRService(_client(), "vision")
    )
    fragment = converter._image_to_html(
        io.BytesIO(_png()), StreamInfo(mimetype="image/png"), ocr_service=override
    )
    assert "recognized" in fragment
    assert converter.ocr_service is original
    assert converter.limits is original.limits
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        converter._image_to_html(io.BytesIO(_png()), StreamInfo(mimetype="image/png"))


@pytest.mark.parametrize("converter_type", _CONVERTERS)
def test_office_explicit_policy_takes_precedence_over_service_precheck(
    monkeypatch, converter_type
):
    payload = _png()
    limits = OCRLimits(max_image_pixels=100, max_image_bytes=len(payload))
    converter = converter_type(ocr_limits=limits)
    service = LLMVisionOCRService(
        _client(), "vision", ocr_limits=OCRLimits(max_image_pixels=99)
    )
    # Isolate the converter's policy; a real service may impose its own stricter
    # checks after the converter permits the image to reach it.
    recognize = Mock(return_value=OCRResult(text="recognized"))
    monkeypatch.setattr(service, "extract_text", recognize)
    fragment = converter._image_to_html(
        io.BytesIO(payload), StreamInfo(mimetype="image/png"), ocr_service=service
    )
    assert "recognized" in fragment
    recognize.assert_called_once()
    assert converter.limits is limits
    assert service.limits.max_image_pixels == 99


@pytest.mark.parametrize("converter_type", _CONVERTERS)
def test_office_limits_argument_is_validated(converter_type):
    with pytest.raises(TypeError, match="OCRLimits instance"):
        converter_type(ocr_limits={"max_image_bytes": 100})


# Service metadata and signature compatibility


@pytest.mark.parametrize("converter_type", _CONVERTERS)
def test_bound_service_receives_metadata_by_keyword(
    converter_type: type[_Converter],
) -> None:
    seen = []

    class Service:
        def extract_text(
            self,
            image_stream: BinaryIO,
            prompt: str | None = None,
            *,
            stream_info: StreamInfo,
        ) -> OCRResult:
            assert prompt is None
            assert image_stream.tell() == 0
            seen.append((image_stream.read(), stream_info))
            return OCRResult(text="recognized")

    with io.BytesIO(_SVG) as stream:
        result = converter_type()._image_to_html(stream, _INFO, ocr_service=Service())
        assert not stream.closed

    assert seen == [(_SVG, _INFO)]
    assert seen[0][1] is _INFO
    assert result == "<p><em>[Image OCR]<br>recognized<br>[End OCR]</em></p>"


@pytest.mark.parametrize("converter_type", _CONVERTERS)
def test_service_accepting_kwargs_receives_only_image_metadata(
    converter_type: type[_Converter],
) -> None:
    seen = []

    class Service:
        def extract_text(self, image_stream: BinaryIO, **kwargs: Any) -> OCRResult:
            seen.append(kwargs)
            return OCRResult(text="recognized")

    with io.BytesIO(_SVG) as stream:
        converter_type()._image_to_html(
            stream,
            _INFO,
            ocr_service=Service(),
            url="https://example.test/parent.pptx",
            file_extension=".pptx",
        )

    assert seen == [{"stream_info": _INFO}]


@pytest.mark.parametrize("converter_type", _CONVERTERS)
def test_legacy_positional_only_service_remains_supported(
    converter_type: type[_Converter],
) -> None:
    seen = []

    class Service:
        def extract_text(self, image_stream: BinaryIO, /) -> OCRResult:
            seen.append(image_stream.read())
            return OCRResult(text="recognized")

    with io.BytesIO(_SVG) as stream:
        result = converter_type()._image_to_html(stream, _INFO, ocr_service=Service())

    assert seen == [_SVG]
    assert result == "<p><em>[Image OCR]<br>recognized<br>[End OCR]</em></p>"


@pytest.mark.parametrize("converter_type", _CONVERTERS)
def test_internal_type_error_is_not_retried(
    converter_type: type[_Converter],
) -> None:
    error = TypeError("service implementation failed")
    seen = []

    class Service:
        def extract_text(
            self, image_stream: BinaryIO, stream_info: StreamInfo | None = None
        ) -> OCRResult:
            seen.append(stream_info)
            raise error

    with io.BytesIO(_SVG) as stream:
        with pytest.raises(TypeError) as caught:
            converter_type()._image_to_html(stream, _INFO, ocr_service=Service())

    assert caught.value is error
    assert seen == [_INFO]


@pytest.mark.parametrize("signature_error", [TypeError, ValueError])
def test_uninspectable_service_retains_single_argument_invocation(
    signature_error: type[Exception],
) -> None:
    seen = []

    class Extractor:
        @property
        def __signature__(self) -> inspect.Signature:
            raise signature_error("signature unavailable")

        def __call__(self, image_stream: BinaryIO) -> OCRResult:
            seen.append(image_stream.read())
            return OCRResult(text="recognized")

    service = Mock(extract_text=Extractor())
    with io.BytesIO(_SVG) as stream:
        result = _extract_text_with_metadata(service, stream, _INFO)

    assert result.text == "recognized"
    assert seen == [_SVG]
