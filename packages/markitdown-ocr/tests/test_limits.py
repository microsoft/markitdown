"""Resource failures must stop before encoding/rendering and survive fallback."""

import base64
import io
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import fitz
import pdfplumber
import pytest
from PIL import Image

from markitdown import MarkItDown, ResourceLimitExceeded, StreamInfo
from markitdown_ocr import (
    DocxConverterWithOCR,
    LLMVisionOCRService,
    OCRLimits,
    PdfConverterWithOCR,
    PptxConverterWithOCR,
    XlsxConverterWithOCR,
)
from markitdown_ocr._limits import image_to_png
from markitdown_ocr._pdf_converter_with_ocr import (
    _extract_images_from_page,
    _render_page_to_png,
)
from markitdown_ocr._plugin import register_converters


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


def _pdf(width, height):
    # Page geometry only: no large pixel buffer is created by this fixture.
    with fitz.open() as document:
        document.new_page(width=width, height=height)
        return io.BytesIO(document.tobytes())


def _pdf_with_compressed_image():
    with fitz.open() as document:
        page = document.new_page(width=72, height=72)
        xref = page.insert_image(fitz.Rect(0, 0, 10, 10), stream=_png())
        # Keep the 10x10 image dimensions, but store much more decoded data.
        # The fixture stays small even if a regression expands it in a test.
        document.update_stream(xref, b"\x00" * (64 * 1024), compress=True)
        return io.BytesIO(document.tobytes())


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


def test_pdf_image_stream_is_not_decoded_despite_small_declared_dimensions(monkeypatch):
    limits = OCRLimits(max_image_bytes=1024)
    with pdfplumber.open(_pdf_with_compressed_image()) as document:
        page = document.pages[0]
        assert page.images[0]["srcsize"] == (10, 10)
        stream = page.images[0]["stream"]
        assert len(stream.get_rawdata()) < limits.max_image_bytes
        assert len(zlib.decompress(stream.get_rawdata())) > limits.max_image_bytes
        decode = Mock(wraps=stream.get_data)
        monkeypatch.setattr(stream, "get_data", decode)

        images = _extract_images_from_page(page, limits)

        decode.assert_not_called()
        assert len(images) == 1
        with images[0]["stream"] as rendered:
            assert len(rendered.getvalue()) <= limits.max_image_bytes
            with Image.open(rendered) as image:
                image.load()
                assert image.format == "PNG"
                assert image.width > 0 and image.height > 0


@pytest.mark.parametrize(
    "failure", [Image.DecompressionBombError, Image.DecompressionBombWarning]
)
def test_pdf_image_render_bomb_is_terminal(monkeypatch, failure):
    render = Mock(side_effect=failure("image too large"))
    monkeypatch.setattr(pdfplumber.page.Page, "to_image", render)
    with pdfplumber.open(_pdf_with_compressed_image()) as document:
        with pytest.raises(ResourceLimitExceeded, match="Pillow"):
            _extract_images_from_page(document.pages[0])
    render.assert_called_once()


def test_pdf_image_dimensions_are_checked_before_rendering():
    crop = Mock(side_effect=AssertionError("must not crop or render"))
    page = SimpleNamespace(
        images=[{"srcsize": (10000, 10000)}],
        within_bbox=crop,
    )
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        _extract_images_from_page(page)
    crop.assert_not_called()


def test_small_pdf_crop_does_not_hide_full_page_render_size(monkeypatch):
    with pdfplumber.open(_pdf(20000, 20000)) as document:
        crop = document.pages[0].within_bbox((0, 0, 10, 10))
        render = Mock(side_effect=AssertionError("must not render"))
        monkeypatch.setattr(crop, "to_image", render)
        with pytest.raises(ResourceLimitExceeded, match="pixel"):
            _render_page_to_png(crop, 150, OCRLimits())
        render.assert_not_called()


def test_native_renderer_dimensions_are_also_checked(monkeypatch):
    with pdfplumber.open(_pdf(20000, 20000)) as document:
        page = document.pages[0]
        # Model disagreement between the two parsers' view of page geometry.
        page.bbox = page.cropbox = page.mediabox = (0, 0, 10, 10)
        render = Mock(side_effect=AssertionError("must not render"))
        monkeypatch.setattr(page, "to_image", render)
        with pytest.raises(ResourceLimitExceeded, match="pixel"):
            _render_page_to_png(page, 150, OCRLimits())
        render.assert_not_called()


@pytest.mark.parametrize("backend", ["pdfplumber", "pymupdf"])
def test_full_page_limit_precedes_render_and_survives_all_fallbacks(
    monkeypatch, backend
):
    if backend == "pymupdf":
        monkeypatch.setattr(
            pdfplumber, "open", Mock(side_effect=ValueError("malformed PDF"))
        )
    rasterize = Mock(side_effect=AssertionError("must not rasterize"))
    monkeypatch.setattr(pdfplumber.page.Page, "to_image", rasterize)
    monkeypatch.setattr(fitz.Page, "get_pixmap", rasterize)
    service = Mock()
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        PdfConverterWithOCR()._ocr_full_pages(_pdf(20000, 20000), service)
    rasterize.assert_not_called()
    service.extract_text.assert_not_called()


def test_pymupdf_fallback_still_renders_ordinary_pages(monkeypatch):
    monkeypatch.setattr(
        pdfplumber, "open", Mock(side_effect=ValueError("malformed PDF"))
    )
    client = _client()
    service = LLMVisionOCRService(client, "vision")
    result = PdfConverterWithOCR()._ocr_full_pages(_pdf(72, 72), service)
    assert "recognized" in result
    client.chat.completions.create.assert_called_once()


@pytest.mark.parametrize("limit", ["pixels", "bytes"])
def test_pdf_service_override_limits_precede_rendering_and_ocr(monkeypatch, limit):
    limits = (
        OCRLimits(max_image_pixels=10_000)
        if limit == "pixels"
        else OCRLimits(max_image_bytes=32)
    )
    service = LLMVisionOCRService(_client(), "vision", ocr_limits=limits)
    recognize = Mock(wraps=service.extract_text)
    monkeypatch.setattr(service, "extract_text", recognize)
    if limit == "pixels":
        render = Mock(side_effect=AssertionError("must not render"))
        monkeypatch.setattr(pdfplumber.page.Page, "to_image", render)
    converter = PdfConverterWithOCR()
    with pytest.raises(ResourceLimitExceeded, match=limit.rstrip("s")):
        converter.convert(
            _pdf_with_compressed_image(),
            StreamInfo(extension=".pdf"),
            ocr_service=service,
        )
    recognize.assert_not_called()
    if limit == "pixels":
        render.assert_not_called()
    assert converter.limits == OCRLimits()
    assert converter.ocr_service is None


@pytest.mark.parametrize("custom_service", [False, True])
def test_pdf_service_override_can_relax_limits_without_changing_instance(
    monkeypatch, custom_service
):
    original_limits = OCRLimits(max_image_pixels=100)
    original = LLMVisionOCRService(_client(), "vision", ocr_limits=original_limits)
    converter = PdfConverterWithOCR(original)
    service = (
        Mock()
        if custom_service
        else LLMVisionOCRService(
            _client(), "vision", ocr_limits=OCRLimits(max_image_pixels=200_000)
        )
    )

    def recognize(image_stream, **kwargs):
        # Check during conversion as well as afterward: even a temporary change
        # to shared converter state would affect overlapping calls.
        assert converter.limits is original_limits
        assert converter.ocr_service is original
        with Image.open(image_stream) as image:
            image.load()
        return SimpleNamespace(text="recognized", backend_used="test")

    monkeypatch.setattr(service, "extract_text", Mock(side_effect=recognize))
    result = converter.convert(
        _pdf_with_compressed_image(), StreamInfo(extension=".pdf"), ocr_service=service
    )
    assert "recognized" in result.text_content
    service.extract_text.assert_called_once()
    assert converter.limits is original_limits
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        converter.convert(_pdf_with_compressed_image(), StreamInfo(extension=".pdf"))


@pytest.mark.parametrize(
    "converter_pixels, service_pixels, reject",
    [(10_000, 200_000, True), (200_000, 1_000, False)],
)
def test_explicit_pdf_limits_take_precedence_over_service_override(
    converter_pixels, service_pixels, reject
):
    limits = OCRLimits(max_image_pixels=converter_pixels)
    converter = PdfConverterWithOCR(ocr_limits=limits)
    service = LLMVisionOCRService(
        _client(), "vision", ocr_limits=OCRLimits(max_image_pixels=service_pixels)
    )
    if reject:
        with pytest.raises(ResourceLimitExceeded, match="pixel"):
            converter.convert(
                _pdf_with_compressed_image(),
                StreamInfo(extension=".pdf"),
                ocr_service=service,
            )
        service.client.chat.completions.create.assert_not_called()
    else:
        # The cropped image fits the service limit even though the full-page
        # render requires the explicitly larger converter allowance.
        result = converter.convert(
            _pdf_with_compressed_image(),
            StreamInfo(extension=".pdf"),
            ocr_service=service,
        )
        assert "recognized" in result.text_content
    assert converter.limits is limits


@pytest.mark.parametrize("backend", ["pdfplumber", "pymupdf"])
@pytest.mark.parametrize("limit", ["pixels", "bytes"])
def test_pdf_service_override_limits_reach_full_page_backends(
    monkeypatch, backend, limit
):
    import markitdown_ocr._pdf_converter_with_ocr as module

    original_open = pdfplumber.open
    opens = 0

    def open_for_render(*args, **kwargs):
        nonlocal opens
        opens += 1
        if opens == 1 or backend == "pymupdf":
            raise ValueError("force full-page OCR fallback")
        return original_open(*args, **kwargs)

    monkeypatch.setattr(pdfplumber, "open", open_for_render)
    monkeypatch.setattr(
        module.pdfminer.high_level, "extract_text", Mock(return_value="")
    )
    limits = (
        OCRLimits(max_image_pixels=10_000)
        if limit == "pixels"
        else OCRLimits(max_image_bytes=32)
    )
    service = LLMVisionOCRService(_client(), "vision", ocr_limits=limits)
    recognize = Mock(wraps=service.extract_text)
    monkeypatch.setattr(service, "extract_text", recognize)
    if limit == "pixels":
        render = Mock(side_effect=AssertionError("must not render"))
        monkeypatch.setattr(pdfplumber.page.Page, "to_image", render)
        monkeypatch.setattr(fitz.Page, "get_pixmap", render)
    with pytest.raises(ResourceLimitExceeded, match=limit.rstrip("s")):
        PdfConverterWithOCR().convert(
            _pdf(72, 72), StreamInfo(extension=".pdf"), ocr_service=service
        )
    recognize.assert_not_called()
    if limit == "pixels":
        render.assert_not_called()


def test_pdf_limit_does_not_retry_pdfminer(monkeypatch):
    import markitdown_ocr._pdf_converter_with_ocr as module

    retry = Mock(side_effect=AssertionError("must not retry"))
    monkeypatch.setattr(module.pdfminer.high_level, "extract_text", retry)
    converter = PdfConverterWithOCR(ocr_service=Mock())
    monkeypatch.setattr(
        converter,
        "_extract_page_images",
        Mock(side_effect=ResourceLimitExceeded("pixel limit")),
    )
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        converter.convert(_pdf(72, 72), StreamInfo(extension=".pdf"))
    retry.assert_not_called()


def test_real_docx_image_limit_stops_dispatcher_fallback():
    path = Path(__file__).parent / "ocr_test_data" / "docx_image_start.docx"
    client = _client()
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_pixels=1)
    )
    converter = MarkItDown(enable_builtins=False)
    converter.register_converter(DocxConverterWithOCR(service), priority=0)
    fallback = Mock()
    fallback.accepts.return_value = True
    converter.register_converter(fallback, priority=1)
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        converter.convert_stream(
            io.BytesIO(path.read_bytes()), stream_info=StreamInfo(extension=".docx")
        )
    client.chat.completions.create.assert_not_called()
    fallback.convert.assert_not_called()


def test_plugin_passes_limits_to_service_and_pdf_converter():
    converter = MarkItDown(enable_builtins=False)
    limits = OCRLimits(max_image_pixels=100, max_image_bytes=1000)
    register_converters(
        converter, llm_client=_client(), llm_model="vision", ocr_limits=limits
    )
    for registered in converter._converters:
        assert registered.converter.ocr_service.limits is limits
        if isinstance(registered.converter, PdfConverterWithOCR):
            assert registered.converter.limits is limits


def test_ordinary_client_error_remains_recoverable():
    client = _client()
    client.chat.completions.create.side_effect = RuntimeError("service unavailable")
    result = LLMVisionOCRService(client, "vision").extract_text(io.BytesIO(_png()))
    assert result.error == "service unavailable"
