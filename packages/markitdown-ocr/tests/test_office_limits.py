"""Explicit Office limits survive service overrides and precede captioning."""

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from markitdown import MarkItDown, ResourceLimitExceeded, StreamInfo
from markitdown.converters import PptxConverter, _pptx_converter
from markitdown_ocr import (
    DocxConverterWithOCR,
    LLMVisionOCRService,
    OCRLimits,
    OCRResult,
    PptxConverterWithOCR,
    XlsxConverterWithOCR,
)
from markitdown_ocr._plugin import register_converters

_CONVERTERS = [DocxConverterWithOCR, PptxConverterWithOCR, XlsxConverterWithOCR]


def _client():
    client = Mock()
    client.chat.completions.create.return_value.choices = [
        SimpleNamespace(message=SimpleNamespace(content="recognized"))
    ]
    return client


def _png():
    output = io.BytesIO()
    with Image.new("RGB", (10, 10), "red") as image:
        image.save(output, format="PNG")
    return output.getvalue()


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


@pytest.mark.parametrize("kind", ["byte", "pixel"])
def test_explicit_pptx_limits_apply_to_precaption_check_without_ocr_service(
    monkeypatch, kind
):
    limits = (
        OCRLimits(max_image_bytes=32)
        if kind == "byte"
        else OCRLimits(max_image_pixels=99)
    )
    caption = Mock(return_value="caption")
    monkeypatch.setattr(PptxConverter, "_convert_picture_to_markdown", caption)
    shape = SimpleNamespace(image=SimpleNamespace(blob=_png()))
    with pytest.raises(ResourceLimitExceeded, match=kind):
        PptxConverterWithOCR(ocr_limits=limits)._convert_picture_to_markdown(shape)
    caption.assert_not_called()


@pytest.mark.parametrize("converter_type", _CONVERTERS)
def test_office_limits_argument_is_validated(converter_type):
    with pytest.raises(TypeError, match="OCRLimits instance"):
        converter_type(ocr_limits={"max_image_bytes": 100})
