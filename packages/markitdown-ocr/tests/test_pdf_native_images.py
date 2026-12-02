"""Preserve eligible JPEG bytes without invoking PDF stream decompression."""

import base64
import io
from types import SimpleNamespace
from unittest.mock import Mock

import fitz
import pdfplumber
import pytest
from PIL import Image
from pdfminer.psparser import LIT

from markitdown import ResourceLimitExceeded, StreamInfo
from markitdown_ocr import LLMVisionOCRService, OCRLimits, PdfConverterWithOCR
from markitdown_ocr import _pdf_converter_with_ocr as pdf_ocr


def _image(mode="RGB", format="JPEG", size=(640, 480)):
    output = io.BytesIO()
    with Image.new(mode, size, 128 if mode == "L" else "red") as image:
        image.save(output, format=format)
    return output.getvalue()


def _pdf(payload, *, mode="RGB", entries=None, include_png=False, clipped=False):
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
        _pdf(payload, mode=mode, entries={"Filter": filter})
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
        _pdf(payload, entries={"Width": "1", "Height": "1"})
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
        _pdf(payload, entries=entries, clipped=reason == "clipped")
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
        _pdf(_image(), entries={"Width": "1", "Height": "1"}, include_png=True)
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
        _pdf(_image(), entries=entries, clipped=needs_render)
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
    with pdfplumber.open(_pdf(_image())) as document:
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
    with pdfplumber.open(_pdf(_image())) as document:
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
        _pdf(_image(), entries=entries, clipped=reason == "clipped")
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
    result = PdfConverterWithOCR(LLMVisionOCRService(client, "vision")).convert(
        _pdf(payload, include_png=True), StreamInfo(extension=".pdf")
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
    monkeypatch.setattr(pdf_ocr.pdfminer.high_level, "extract_text", retry)
    client = Mock()
    service = LLMVisionOCRService(
        client, "vision", ocr_limits=OCRLimits(max_image_pixels=100_000)
    )
    entries = {"Width": "1", "Height": "1"}
    if needs_render:
        entries["Decode"] = "[1 0 1 0 1 0]"
    with pytest.raises(ResourceLimitExceeded, match="pixel"):
        PdfConverterWithOCR(service).convert(
            _pdf(_image(), entries=entries, clipped=needs_render),
            StreamInfo(extension=".pdf"),
        )
    retry.assert_not_called()
    client.chat.completions.create.assert_not_called()
