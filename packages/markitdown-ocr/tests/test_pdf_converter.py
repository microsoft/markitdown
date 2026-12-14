"""
Unit tests for PdfConverterWithOCR.

For each PDF test file: convert with a mock OCR service then compare the
full output string against the expected snapshot. Also covers bounded rendering,
service overrides, and native JPEG extraction.

OCR block format used by the converter:
    *[Image OCR]
    MOCK_OCR_TEXT_12345
    [End OCR]*
"""

import base64
import io
import sys
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import fitz
import pdfplumber
import pytest
from PIL import Image
from pdfminer.psparser import LIT

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from markitdown_ocr._ocr_service import (
    LLMVisionOCRService,
    OCRLimits,
    OCRResult,
)  # noqa: E402
from markitdown_ocr import _pdf_converter_with_ocr as pdf_ocr  # noqa: E402
from markitdown_ocr._pdf_converter_with_ocr import (  # noqa: E402
    PdfConverterWithOCR,
    _extract_images_from_page,
    _render_page_to_png,
)
from markitdown import (  # noqa: E402
    MarkItDown,
    PdfLimits,
    ResourceLimitExceeded,
    StreamInfo,
    UnsupportedFormatException,
)
from markitdown._pdf_limits import pdf_context  # noqa: E402

from ._ocr_helpers import _client, _png

TEST_DATA_DIR = Path(__file__).parent / "ocr_test_data"


def _text_pdf(text="A" * 20):
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), text)
        return io.BytesIO(document.tobytes())


@pytest.mark.parametrize("signature", [b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"])
@pytest.mark.parametrize(
    "info", [StreamInfo(extension=".pdf"), StreamInfo(mimetype="application/pdf")]
)
def test_pdf_converter_rejects_zip_without_poisoning_budget(signature, info):
    class ShortReads(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 4
            return super().read(min(size, 1))

    stream = ShortReads(signature + b"x" * 100)
    stream.seek(7)
    converter = PdfConverterWithOCR()
    assert not converter.accepts(stream, info)
    assert stream.tell() == 7

    with pdf_context(PdfLimits(max_input_bytes=1)) as budget:
        with pytest.raises(UnsupportedFormatException, match="ZIP"):
            converter.convert(stream, info)
        budget.check()
    assert stream.tell() == 0
    assert not stream.closed


@pytest.mark.parametrize("over_limit", [False, True])
def test_pdf_converter_probes_the_origin_it_rewinds_to(over_limit):
    pdf = _text_pdf("READ FROM START").getvalue()
    data = pdf + b"PK\x03\x04trailing content"
    stream = io.BytesIO(data)
    stream.seek(len(pdf))
    converter = PdfConverterWithOCR()
    info = StreamInfo(extension=".pdf")
    assert converter.accepts(stream, info)
    assert stream.tell() == len(pdf)

    limits = PdfLimits(max_input_bytes=len(data) - int(over_limit))
    if over_limit:
        with pytest.raises(ResourceLimitExceeded, match="input byte"):
            converter.convert(stream, info, pdf_limits=limits)
    else:
        result = converter.convert(stream, info, pdf_limits=limits)
        assert "READ FROM START" in result.markdown
    assert not stream.closed


@pytest.mark.parametrize(
    "info", [StreamInfo(extension=".pdf"), StreamInfo(mimetype="application/pdf")]
)
@pytest.mark.parametrize("seekable", [False, True])
def test_mislabeled_zip_reaches_archive_converter(info, seekable):
    class Input(io.BytesIO):
        def seekable(self):
            return seekable

        def read(self, size=-1):
            assert size >= 0
            return super().read(min(size, 3))

    with io.BytesIO() as buffer:
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr("readme.txt", b"Archive text content\n" * 100)
        data = buffer.getvalue()
    converter = MarkItDown(pdf_limits=PdfLimits(max_input_bytes=128))
    converter.register_converter(PdfConverterWithOCR(), priority=-1)
    stream = Input(data) if not seekable else io.BytesIO(data)
    result = converter.convert_stream(stream, stream_info=info)
    assert "Archive text content" in result.markdown
    assert not stream.closed


def test_native_characters_are_bounded_before_allocation(monkeypatch):
    import pdfminer.converter

    construct = Mock(wraps=pdfminer.converter.LTChar)
    monkeypatch.setattr(pdfminer.converter, "LTChar", construct)
    retry = Mock(side_effect=AssertionError("must not retry"))
    monkeypatch.setattr(pdf_ocr, "extract_text", retry)
    with pytest.raises(ResourceLimitExceeded, match="per-page character"):
        PdfConverterWithOCR().convert(
            _text_pdf(),
            StreamInfo(extension=".pdf"),
            pdf_limits=PdfLimits(max_chars_per_page=12),
        )
    assert construct.call_count == 12
    retry.assert_not_called()


def test_image_inspection_shares_native_character_budget():
    service = Mock()
    with pytest.raises(ResourceLimitExceeded, match="total character"):
        PdfConverterWithOCR(service).convert(
            _text_pdf("AAAAAA"),
            StreamInfo(extension=".pdf"),
            pdf_limits=PdfLimits(max_total_chars=11),
        )
    service.extract_text.assert_not_called()


@pytest.mark.parametrize(
    "limits, message",
    [
        (PdfLimits(max_input_bytes=32), "input byte"),
        (PdfLimits(max_output_chars=16), "output character"),
    ],
)
def test_native_input_and_output_limits_are_terminal(monkeypatch, limits, message):
    retry = Mock(side_effect=AssertionError("must not retry"))
    monkeypatch.setattr(pdf_ocr, "extract_text", retry)
    with pytest.raises(ResourceLimitExceeded, match=message):
        PdfConverterWithOCR().convert(
            _text_pdf(), StreamInfo(extension=".pdf"), pdf_limits=limits
        )
    retry.assert_not_called()


def test_ocr_output_is_bounded_without_fallback(monkeypatch):
    service = Mock()
    service.extract_text.return_value = OCRResult(text="x" * 200, backend_used="mock")
    retry = Mock(side_effect=AssertionError("must not retry"))
    monkeypatch.setattr(pdf_ocr, "extract_text", retry)
    with pytest.raises(ResourceLimitExceeded, match="output character"):
        PdfConverterWithOCR(service).convert(
            _pdf_with_image(_image()),
            StreamInfo(extension=".pdf"),
            pdf_limits=PdfLimits(max_output_chars=100),
        )
    retry.assert_not_called()


_MOCK_TEXT = "MOCK_OCR_TEXT_12345"
_OCR_BLOCK = f"*[Image OCR]\n{_MOCK_TEXT}\n[End OCR]*"
_PAGE_1_SCANNED = f"## Page 1\n\n\n\n\n{_OCR_BLOCK}"


class MockOCRService:
    def extract_text(
        self,  # noqa: ANN101
        image_stream: Any,
        **kwargs: Any,
    ) -> OCRResult:
        return OCRResult(text=_MOCK_TEXT, backend_used="mock")


@pytest.fixture(scope="module")
def svc() -> MockOCRService:
    return MockOCRService()


def _convert(filename: str, ocr_service: MockOCRService) -> str:
    path = TEST_DATA_DIR / filename
    if not path.exists():
        pytest.skip(f"Test file not found: {path}")
    converter = PdfConverterWithOCR()
    with open(path, "rb") as f:
        return converter.convert(
            f, StreamInfo(extension=".pdf"), ocr_service=ocr_service
        ).text_content


# ---------------------------------------------------------------------------
# pdf_image_start.pdf
# ---------------------------------------------------------------------------


def test_pdf_image_start(svc: MockOCRService) -> None:
    expected = (
        "## Page 1\n\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n"
        "This is text BEFORE the image.\n\n"
        "The image should appear above this text.\n\n"
        "This is more content after the image."
    )
    assert _convert("pdf_image_start.pdf", svc) == expected


# ---------------------------------------------------------------------------
# pdf_image_middle.pdf
# ---------------------------------------------------------------------------


def test_pdf_image_middle(svc: MockOCRService) -> None:
    expected = (
        "## Page 1\n\n\n"
        "Section 1: Introduction\n\n"
        "This document contains an image in the middle.\n\n"
        "Here is some introductory text.\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n"
        "Section 2: Details\n\n"
        "This text appears AFTER the image."
    )
    assert _convert("pdf_image_middle.pdf", svc) == expected


# ---------------------------------------------------------------------------
# pdf_image_end.pdf
# ---------------------------------------------------------------------------


def test_pdf_image_end(svc: MockOCRService) -> None:
    expected = (
        "## Page 1\n\n\n"
        "Main Content\n\n"
        "This is the main text content.\n\n"
        "The image will appear at the end.\n\n"
        "Keep reading...\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*"
    )
    assert _convert("pdf_image_end.pdf", svc) == expected


# ---------------------------------------------------------------------------
# pdf_multiple_images.pdf
# ---------------------------------------------------------------------------


def test_pdf_multiple_images(svc: MockOCRService) -> None:
    expected = (
        "## Page 1\n\n\n"
        "Document with Multiple Images\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n"
        "Text between first and second image.\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n"
        "Final text after all images."
    )
    assert _convert("pdf_multiple_images.pdf", svc) == expected


# ---------------------------------------------------------------------------
# pdf_complex_layout.pdf
# ---------------------------------------------------------------------------


def test_pdf_complex_layout(svc: MockOCRService) -> None:
    expected = (
        "## Page 1\n\n\n"
        "Complex Layout Document\n\n"
        "Table:\n\n"
        "ItemQuantity\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n"
        "Widget A5"
    )
    assert _convert("pdf_complex_layout.pdf", svc) == expected


# ---------------------------------------------------------------------------
# pdf_multipage.pdf
# ---------------------------------------------------------------------------


def test_pdf_multipage(svc: MockOCRService) -> None:
    expected = (
        "## Page 1\n\n\n"
        "Page 1 - Content before image\n\n"
        "This is important text that appears BEFORE the image.\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n"
        "This text appears AFTER the image on page 1.\n\n"
        "More content follows here.\n\n\n"
        "## Page 2\n\n\n"
        "Page 2 - Content with image at end\n\n"
        "Main content of page 2 starts here.\n\n"
        "This is paragraph 1.\n\n"
        "This is paragraph 2.\n\n"
        "Final paragraph before image.\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n\n"
        "## Page 3\n\n\n"
        "Page 3 - Image at top\n\n\n\n"
        "*[Image OCR]\nMOCK_OCR_TEXT_12345\n[End OCR]*\n\n\n"
        "Content that follows the image.\n\n"
        "This text is AFTER the image."
    )
    assert _convert("pdf_multipage.pdf", svc) == expected


# ---------------------------------------------------------------------------
# pdf_scanned_*.pdf — raster-only pages → full-page OCR
# ---------------------------------------------------------------------------


def test_pdf_scanned_invoice(svc: MockOCRService) -> None:
    assert _convert("pdf_scanned_invoice.pdf", svc) == _PAGE_1_SCANNED


def test_pdf_scanned_meeting_minutes(svc: MockOCRService) -> None:
    assert _convert("pdf_scanned_meeting_minutes.pdf", svc) == _PAGE_1_SCANNED


def test_pdf_scanned_minimal(svc: MockOCRService) -> None:
    assert _convert("pdf_scanned_minimal.pdf", svc) == _PAGE_1_SCANNED


def test_pdf_scanned_sales_report(svc: MockOCRService) -> None:
    assert _convert("pdf_scanned_sales_report.pdf", svc) == _PAGE_1_SCANNED


def test_pdf_scanned_report(svc: MockOCRService) -> None:
    expected = (
        f"{_PAGE_1_SCANNED}\n\n\n\n"
        f"## Page 2\n\n\n\n\n{_OCR_BLOCK}\n\n\n\n"
        f"## Page 3\n\n\n\n\n{_OCR_BLOCK}"
    )
    assert _convert("pdf_scanned_report.pdf", svc) == expected


# ---------------------------------------------------------------------------
# Scanned PDF fallback path (pdfplumber finds no text → full-page OCR)
# ---------------------------------------------------------------------------


def test_pdf_scanned_fallback_format() -> None:
    """Render a real PDF, replacing only the remote OCR service."""
    from PIL import Image

    path = TEST_DATA_DIR / "pdf_image_start.pdf"
    seen = []

    class RecordingOCRService:
        def extract_text(self, image_stream: Any) -> OCRResult:
            assert image_stream.tell() == 0
            with Image.open(image_stream) as image:
                assert image.format == "PNG"
                assert image.width > 0 and image.height > 0
                image.load()
                seen.append(image.size)
            return OCRResult(text=_MOCK_TEXT, backend_used="mock")

    converter = PdfConverterWithOCR()
    markdown = converter._ocr_full_pages(
        io.BytesIO(path.read_bytes()), RecordingOCRService()
    )

    assert len(seen) == 1
    assert markdown == "## Page 1\n\n\n" + _OCR_BLOCK


def test_scanned_page_uses_full_page_ocr() -> None:
    """An empty-text page is rendered instead of OCRing embedded decorations."""
    from PIL import Image

    path = TEST_DATA_DIR / "pdf_scanned_minimal.pdf"
    calls = []

    class RecordingOCRService:
        def extract_text(self, image_stream: Any) -> OCRResult:
            with Image.open(image_stream) as image:
                calls.append(image.size)
            return OCRResult(text=_MOCK_TEXT, backend_used="mock")

    converter = PdfConverterWithOCR()
    with open(path, "rb") as f:
        result = converter.convert(
            f,
            StreamInfo(extension=".pdf"),
            ocr_service=RecordingOCRService(),
        )

    assert _OCR_BLOCK in result.text_content
    # One 300 DPI full-page render, not one OCR call per embedded image.
    assert len(calls) == 1
    assert calls[0][0] >= 2000


def test_scanned_page_falls_back_to_embedded_image_ocr_when_rendering_fails(
    svc: MockOCRService, monkeypatch
) -> None:
    """A render failure must not discard a decodable embedded scan."""
    path = TEST_DATA_DIR / "pdf_scanned_minimal.pdf"
    converter = PdfConverterWithOCR()

    def fail_render(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("render failed")

    monkeypatch.setattr(PdfConverterWithOCR, "_ocr_page", fail_render)

    with open(path, "rb") as f:
        result = converter.convert(
            f,
            StreamInfo(extension=".pdf"),
            ocr_service=svc,
        )

    assert _OCR_BLOCK in result.text_content


# ---------------------------------------------------------------------------
# No OCR service — no OCR tags emitted
# ---------------------------------------------------------------------------


def test_pdf_no_ocr_service_no_tags() -> None:
    path = TEST_DATA_DIR / "pdf_image_middle.pdf"
    if not path.exists():
        pytest.skip(f"Test file not found: {path}")
    converter = PdfConverterWithOCR()
    with open(path, "rb") as f:
        md = converter.convert(f, StreamInfo(extension=".pdf")).text_content
    assert "*[Image OCR]" not in md
    assert "[End OCR]*" not in md


# Rendering limits and service overrides


def _pdf_page(width, height):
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
    with pdfplumber.open(_pdf_page(20000, 20000)) as document:
        crop = document.pages[0].within_bbox((0, 0, 10, 10))
        render = Mock(side_effect=AssertionError("must not render"))
        monkeypatch.setattr(crop, "to_image", render)
        with pytest.raises(ResourceLimitExceeded, match="pixel"):
            _render_page_to_png(crop, 150, OCRLimits())
        render.assert_not_called()


def test_native_renderer_dimensions_are_also_checked(monkeypatch):
    with pdfplumber.open(_pdf_page(20000, 20000)) as document:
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
            pdf_ocr, "open_pdf", Mock(side_effect=ValueError("malformed PDF"))
        )
    rasterize = Mock(side_effect=AssertionError("must not rasterize"))
    monkeypatch.setattr(pdfplumber.page.Page, "to_image", rasterize)
    monkeypatch.setattr(fitz.Page, "get_pixmap", rasterize)
    service = Mock()
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        PdfConverterWithOCR()._ocr_full_pages(_pdf_page(20000, 20000), service)
    rasterize.assert_not_called()
    service.extract_text.assert_not_called()


def test_pymupdf_fallback_still_renders_ordinary_pages(monkeypatch):
    monkeypatch.setattr(
        pdf_ocr, "open_pdf", Mock(side_effect=ValueError("malformed PDF"))
    )
    client = _client()
    service = LLMVisionOCRService(client, "vision")
    result = PdfConverterWithOCR()._ocr_full_pages(_pdf_page(72, 72), service)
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

    original_open = module.open_pdf
    opens = 0

    def open_for_render(*args, **kwargs):
        nonlocal opens
        opens += 1
        if opens == 1 or backend == "pymupdf":
            raise ValueError("force full-page OCR fallback")
        return original_open(*args, **kwargs)

    monkeypatch.setattr(module, "open_pdf", open_for_render)
    monkeypatch.setattr(module, "extract_text", Mock(return_value=""))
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
            _pdf_page(72, 72), StreamInfo(extension=".pdf"), ocr_service=service
        )
    recognize.assert_not_called()
    if limit == "pixels":
        render.assert_not_called()


def test_pdf_limit_does_not_retry_pdfminer(monkeypatch):
    import markitdown_ocr._pdf_converter_with_ocr as module

    retry = Mock(side_effect=AssertionError("must not retry"))
    monkeypatch.setattr(module, "extract_text", retry)
    converter = PdfConverterWithOCR(ocr_service=Mock())
    monkeypatch.setattr(
        converter,
        "_extract_page_images",
        Mock(side_effect=ResourceLimitExceeded("pixel limit")),
    )
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        converter.convert(_pdf_page(72, 72), StreamInfo(extension=".pdf"))
    retry.assert_not_called()


# Native JPEG extraction and rendering fallback


def _image(mode="RGB", format="JPEG", size=(640, 480)):
    output = io.BytesIO()
    with Image.new(mode, size, 128 if mode == "L" else "red") as image:
        image.save(output, format=format)
    return output.getvalue()


def _pdf_with_image(
    payload, *, mode="RGB", entries=None, include_png=False, clipped=False, text=None
):
    with fitz.open() as document:
        page = document.new_page(width=144, height=144)
        rectangle = fitz.Rect(-36, 0, 36, 54) if clipped else fitz.Rect(0, 0, 72, 54)
        xref = page.insert_image(rectangle, stream=payload)
        # Keep the fixture independent of whether PyMuPDF emits an ICC profile.
        document.xref_set_key(
            xref, "ColorSpace", "/DeviceGray" if mode == "L" else "/DeviceRGB"
        )
        for key, value in (entries or {}).items():
            document.xref_set_key(xref, key, value)
        if include_png:
            page.insert_image(
                fitz.Rect(0, 72, 20, 92), stream=_image(format="PNG", size=(10, 10))
            )
        if text:
            page.insert_text((10, 110), text)
        return io.BytesIO(document.tobytes())


@pytest.mark.parametrize("mode", ["RGB", "L"])
@pytest.mark.parametrize("filter", ["/DCTDecode", "[/DCTDecode]"])
def test_native_jpeg_preserves_pixels_and_bytes_without_decoding_or_rendering(
    monkeypatch, mode, filter
):
    payload = _image(mode)
    render = Mock(side_effect=AssertionError("must not render"))
    monkeypatch.setattr(pdf_ocr, "_render_page_to_png", render)
    with pdfplumber.open(
        _pdf_with_image(payload, mode=mode, entries={"Filter": filter})
    ) as document:
        page = document.pages[0]
        stream = page.images[0]["stream"]
        decode = Mock(side_effect=AssertionError("must not decode PDF image stream"))
        monkeypatch.setattr(stream, "get_data", decode)
        with monkeypatch.context() as inspection:
            load = Mock(side_effect=AssertionError("must not decode JPEG pixels"))
            inspection.setattr(Image.Image, "load", load)
            images = pdf_ocr._extract_images_from_page(
                page,
                OCRLimits(max_image_bytes=len(payload), max_image_pixels=640 * 480),
            )
            load.assert_not_called()

        assert len(images) == 1
        assert images[0]["mimetype"] == "image/jpeg"
        with images[0]["stream"] as result:
            assert result.tell() == 0
            assert result.read() == payload
            result.seek(0)
            with Image.open(result) as image:
                assert image.size == (640, 480)
                assert image.format == "JPEG"
        decode.assert_not_called()
    render.assert_not_called()


@pytest.mark.parametrize("limit", ["bytes", "pixels"])
def test_native_jpeg_limits_use_actual_bytes_and_header_before_fallback(
    monkeypatch, limit
):
    payload = _image()
    render = Mock(side_effect=AssertionError("must not render after limit failure"))
    monkeypatch.setattr(pdf_ocr, "_render_page_to_png", render)
    # Understated PDF dimensions must not conceal the JPEG header dimensions.
    with pdfplumber.open(
        _pdf_with_image(payload, entries={"Width": "1", "Height": "1"})
    ) as document:
        page = document.pages[0]
        stream = page.images[0]["stream"]
        stream.attrs["Length"] = 1
        assert page.images[0]["srcsize"] == (1, 1)
        limits = (
            OCRLimits(max_image_bytes=len(payload) - 1)
            if limit == "bytes"
            else OCRLimits(max_image_pixels=100_000)
        )
        if limit == "bytes":
            inspect = Mock(
                side_effect=AssertionError("must not inspect oversized bytes")
            )
            monkeypatch.setattr(Image, "open", inspect)
        with pytest.raises(ResourceLimitExceeded, match=limit.rstrip("s")):
            pdf_ocr._extract_images_from_page(page, limits)
        if limit == "bytes":
            inspect.assert_not_called()
    render.assert_not_called()


@pytest.mark.parametrize(
    "reason",
    ["clipped", "decode-array", "color-transform", "mask", "color-space", "no-raw"],
)
@pytest.mark.parametrize("limit", ["bytes", "pixels"])
def test_jpeg_limits_precede_rendering_despite_pdf_processing_requirements(
    monkeypatch, reason, limit
):
    payload = _image()
    entries = {"Width": "1", "Height": "1"}
    if reason == "decode-array":
        entries["Decode"] = "[1 0 1 0 1 0]"
    elif reason == "color-transform":
        entries["DecodeParms"] = "<< /ColorTransform 0 >>"
    elif reason == "mask":
        entries["Mask"] = "[0 255 0 255 0 255]"
    elif reason == "color-space":
        entries["ColorSpace"] = "/DeviceCMYK"
    render = Mock(return_value=io.BytesIO(b"rendered"))
    monkeypatch.setattr(pdf_ocr, "_render_page_to_png", render)
    with pdfplumber.open(
        _pdf_with_image(payload, entries=entries, clipped=reason == "clipped")
    ) as document:
        page = document.pages[0]
        assert page.images[0]["srcsize"] == (1, 1)
        stream = page.images[0]["stream"]
        if reason == "no-raw":
            stream.data, stream.rawdata = stream.rawdata, None
        decode = Mock(side_effect=AssertionError("must not decode PDF image stream"))
        monkeypatch.setattr(stream, "get_data", decode)
        load = Mock(side_effect=AssertionError("must not decode JPEG pixels"))
        monkeypatch.setattr(Image.Image, "load", load)
        limits = (
            OCRLimits(max_image_bytes=len(payload) - 1)
            if limit == "bytes"
            else OCRLimits(max_image_pixels=100_000)
        )
        with pytest.raises(ResourceLimitExceeded, match=limit.rstrip("s")):
            pdf_ocr._extract_images_from_page(page, limits)
        decode.assert_not_called()
        load.assert_not_called()
    render.assert_not_called()


@pytest.mark.parametrize("path", ["earlier-image-crop", "full-page"])
def test_jpeg_header_limits_precede_rendering_any_part_of_the_page(monkeypatch, path):
    with pdfplumber.open(
        _pdf_with_image(
            _image(), entries={"Width": "1", "Height": "1"}, include_png=True
        )
    ) as document:
        page = document.pages[0]
        # Rendering the small PNG also decodes the JPEG elsewhere on the page.
        page.images.reverse()
        render = Mock(side_effect=AssertionError("must not rasterize the page"))
        monkeypatch.setattr(pdfplumber.page.Page, "to_image", render)
        limits = OCRLimits(max_image_pixels=100_000)
        with pytest.raises(ResourceLimitExceeded, match="pixel"):
            if path == "earlier-image-crop":
                pdf_ocr._extract_images_from_page(page, limits)
            else:
                pdf_ocr._render_page_to_png(page, 150, limits)
        render.assert_not_called()


@pytest.mark.parametrize("payload", [b"invalid JPEG", _image(format="PNG"), None])
@pytest.mark.parametrize("needs_render", [False, True])
def test_claimed_jpeg_requires_verifiable_jpeg_header(
    monkeypatch, payload, needs_render
):
    render = Mock(side_effect=AssertionError("must not retry unverifiable image"))
    monkeypatch.setattr(pdf_ocr, "_render_page_to_png", render)
    entries = {"Decode": "[1 0 1 0 1 0]"} if needs_render else {}
    with pdfplumber.open(
        _pdf_with_image(_image(), entries=entries, clipped=needs_render)
    ) as document:
        page = document.pages[0]
        page.images[0]["stream"].rawdata = payload
        with pytest.raises(ResourceLimitExceeded, match="cannot be verified"):
            pdf_ocr._extract_images_from_page(page)
    render.assert_not_called()


@pytest.mark.parametrize(
    "entries",
    [
        {"Filter": [LIT("FlateDecode"), LIT("DCTDecode")]},
        {"Filter": [LIT("FlateDecode"), LIT("DCTDecode")], "DecodeParms": [{}]},
        {"Filter": LIT("FlateDecode")},
        {"Filter": None},
        {"DecodeParms": {"ColorTransform": 0}},
        {"Decode": [1, 0, 1, 0, 1, 0]},
        {"Mask": [0, 255, 0, 255, 0, 255]},
        {"SMask": LIT("None")},
        {"ImageMask": True},
        {"ColorSpace": LIT("DeviceCMYK")},
        {"ColorSpace": [LIT("ICCBased"), None]},
        {"BitsPerComponent": 16},
        {"F": b"external.jpg"},
    ],
    ids=[
        "filter-chain",
        "filter-chain-truncated-parameters",
        "flate",
        "unfiltered",
        "color-transform",
        "decode-array",
        "color-key-mask",
        "soft-mask",
        "image-mask",
        "cmyk",
        "icc",
        "bit-depth",
        "external-stream",
    ],
)
def test_pdf_processing_requirements_decline_native_path_without_decoding(
    monkeypatch, entries
):
    with pdfplumber.open(_pdf_with_image(_image())) as document:
        image = document.pages[0].images[0]
        stream = image["stream"]
        stream.attrs.update(entries)
        decode = Mock(side_effect=AssertionError("must not decode PDF image stream"))
        monkeypatch.setattr(stream, "get_data", decode)
        jpeg = pdf_ocr._inspect_jpeg(image, OCRLimits())
        if "Filter" not in entries:
            assert jpeg is not None
            assert jpeg.size == (640, 480)
        assert pdf_ocr._try_native_jpeg(image, jpeg) is None
        decode.assert_not_called()


def test_encrypted_stream_does_not_enter_native_path(monkeypatch):
    with pdfplumber.open(_pdf_with_image(_image())) as document:
        image = document.pages[0].images[0]
        stream = image["stream"]
        stream.decipher = Mock(side_effect=AssertionError("must not decrypt"))
        read = Mock(side_effect=AssertionError("must not read encrypted bytes"))
        monkeypatch.setattr(stream, "get_rawdata", read)
        jpeg = pdf_ocr._inspect_jpeg(image, OCRLimits())
        assert jpeg is None
        assert pdf_ocr._try_native_jpeg(image, jpeg) is None
        read.assert_not_called()
        stream.decipher.assert_not_called()


@pytest.mark.parametrize("reason", ["decode-array", "dimensions", "clipped", "no-raw"])
def test_jpeg_needing_pdf_processing_still_renders(monkeypatch, reason):
    entries = {}
    if reason == "decode-array":
        entries["Decode"] = "[1 0 1 0 1 0]"
    elif reason == "dimensions":
        entries.update(Width="1", Height="1")
    with pdfplumber.open(
        _pdf_with_image(_image(), entries=entries, clipped=reason == "clipped")
    ) as document:
        page = document.pages[0]
        stream = page.images[0]["stream"]
        if reason == "no-raw":
            stream.data, stream.rawdata = stream.rawdata, None
        decode = Mock(side_effect=AssertionError("must not decode PDF image stream"))
        monkeypatch.setattr(stream, "get_data", decode)
        images = pdf_ocr._extract_images_from_page(page)
        assert len(images) == 1
        assert images[0]["mimetype"] == "image/png"
        with images[0]["stream"] as result, Image.open(result) as image:
            image.load()
            assert image.format == "PNG"
        decode.assert_not_called()


def test_mixed_native_and_rendered_images_send_correct_mime_and_bytes():
    payload = _image()
    client = Mock()
    client.chat.completions.create.return_value.choices = [
        SimpleNamespace(message=SimpleNamespace(content="recognized"))
    ]
    # A text layer keeps this on the embedded-image path; zero-text pages are
    # handled by full-page OCR in the scanned-page regression tests.
    result = PdfConverterWithOCR(LLMVisionOCRService(client, "vision")).convert(
        _pdf_with_image(payload, include_png=True, text="invoice"),
        StreamInfo(extension=".pdf"),
    )
    assert result.text_content.count("recognized") == 2
    calls = client.chat.completions.create.call_args_list
    assert len(calls) == 2
    urls = [
        call.kwargs["messages"][0]["content"][1]["image_url"]["url"] for call in calls
    ]
    assert urls[0] == "data:image/jpeg;base64," + base64.b64encode(payload).decode(
        "ascii"
    )
    assert urls[1].startswith("data:image/png;base64,")


@pytest.mark.parametrize("needs_render", [False, True])
def test_native_jpeg_limit_failure_stops_conversion_before_ocr_or_retry(
    monkeypatch, needs_render
):
    retry = Mock(side_effect=AssertionError("must not retry with pdfminer"))
    monkeypatch.setattr(pdf_ocr, "extract_text", retry)
    client = Mock()
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_pixels=100_000)
    )
    entries = {"Width": "1", "Height": "1"}
    if needs_render:
        entries["Decode"] = "[1 0 1 0 1 0]"
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        PdfConverterWithOCR(service).convert(
            _pdf_with_image(_image(), entries=entries, clipped=needs_render),
            StreamInfo(extension=".pdf"),
        )
    retry.assert_not_called()
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize("outcome", ["text", "empty", "ocr_error", "encode_error"])
def test_ocr_page_closes_rendered_images(monkeypatch, outcome: str) -> None:
    import pdfplumber

    converter = PdfConverterWithOCR()
    rendered = []

    class OCR:
        def extract_text(self, stream):
            assert stream.read(8) == b"\x89PNG\r\n\x1a\n"
            if outcome == "ocr_error":
                raise RuntimeError("OCR failed")
            return OCRResult(
                text=_MOCK_TEXT if outcome == "text" else "", backend_used="mock"
            )

    with pdfplumber.open(TEST_DATA_DIR / "pdf_scanned_minimal.pdf") as pdf:
        page = pdf.pages[0]
        to_image = page.to_image

        def capture_render(**kwargs):
            image = to_image(**kwargs)
            rendered.append(image)
            if outcome == "encode_error":

                def fail_save(*args, **kwargs):
                    raise RuntimeError("encoding failed")

                monkeypatch.setattr(image.original, "save", fail_save)
            return image

        monkeypatch.setattr(page, "to_image", capture_render)
        if outcome.endswith("error"):
            message = "OCR failed" if outcome == "ocr_error" else "encoding failed"
            with pytest.raises(RuntimeError, match=message):
                converter._ocr_page(page, OCR())
        else:
            result = converter._ocr_page(page, OCR())
            assert result == (
                _OCR_BLOCK
                if outcome == "text"
                else "*[No text could be extracted from this page]*"
            )

        assert len(rendered) == 1
        assert rendered[0].original is not rendered[0].annotated
        for image in (rendered[0].original, rendered[0].annotated):
            with pytest.raises(ValueError, match="closed image"):
                image.getpixel((0, 0))
