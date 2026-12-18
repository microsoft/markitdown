"""Words positioned without space glyphs must stay separated in OCR output."""

import io

from markitdown import StreamInfo
from markitdown_ocr import LLMVisionOCRService, PdfConverterWithOCR
from markitdown_ocr._pdf_converter_with_ocr import _join_line_chars


def _pdf(content: bytes) -> bytes:
    """One page: positioned text plus a tiny image, so OCR interleaving runs."""
    image = (
        b"<</Type/XObject/Subtype/Image/Width 1/Height 1/ColorSpace/DeviceGray"
        b"/BitsPerComponent 8/Length 1>>stream\n\x00\nendstream"
    )
    stream = content + b" q 10 0 0 10 100 100 cm /I Do Q"
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Count 1/Kids[6 0 R]>>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        image,
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream),
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]"
        b"/Resources<</Font<</F 3 0 R>>/XObject<</I 4 0 R>>>>/Contents 5 0 R>>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


class _Client:
    class chat:
        class completions:
            @staticmethod
            def create(**kwargs):
                message = type("M", (), {"content": "image text"})
                return type("R", (), {"choices": [type("C", (), {"message": message})]})


def test_separately_positioned_words_keep_their_space() -> None:
    data = _pdf(b"BT /F 12 Tf 72 700 Td (Hello) Tj 40 0 Td (World) Tj ET")
    converter = PdfConverterWithOCR(ocr_service=LLMVisionOCRService(_Client(), "m"))

    markdown = converter.convert(io.BytesIO(data), StreamInfo(extension=".pdf")).markdown

    assert "Hello World" in markdown
    assert "HelloWorld" not in markdown


def _char(text: str, x0: float, x1: float) -> dict:
    return {"text": text, "x0": x0, "x1": x1}


def test_join_line_chars_inserts_space_only_for_real_gaps() -> None:
    chars = [_char("a", 0, 5), _char("b", 5.5, 10), _char("c", 20, 25)]
    assert _join_line_chars(chars) == "ab c"


def test_join_line_chars_does_not_double_existing_spaces() -> None:
    chars = [_char("a", 0, 5), _char(" ", 5, 10), _char("b", 20, 25)]
    assert _join_line_chars(chars) == "a b"


def test_join_line_chars_orders_by_horizontal_position() -> None:
    chars = [_char("b", 6, 11), _char("a", 0, 5)]
    assert _join_line_chars(chars) == "ab"
