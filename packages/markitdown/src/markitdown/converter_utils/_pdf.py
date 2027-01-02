"""Local pdfplumber/pdfminer adapters; no global library modifications.

Keep the layout construction and text-converter setup aligned with the supported
pdfplumber/pdfminer versions. Every device shares the current conversion budget.
"""

import io
import re
from contextlib import contextmanager
from typing import Any, BinaryIO, Iterable, Iterator
from unicodedata import normalize

from pdfminer.converter import PDFLayoutAnalyzer, TextConverter
from pdfminer.layout import (
    LAParams,
    LTAnno,
    LTChar,
    LTComponent,
    LTFigure,
    LTPage,
    LTTextBoxHorizontal,
    LTTextGroup,
    LTTextGroupLRTB,
)
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfplumber.pdf import PDF
from pdfplumber.page import Page, PDFPageAggregatorWithMarkedContent
from pdfplumber.utils import extract_words

from .._pdf_limits import pdf_budget, pdf_context, PdfTextBuffer
from ._rtl import Glyph, LineReader, arrange, has_rtl

_LIGATURES = re.compile("[\ufb00-\ufb06]")


class _BoundedCharacters(PDFLayoutAnalyzer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._budget = pdf_budget()
        self._page_characters = 0

    def begin_page(self, *args: Any, **kwargs: Any) -> Any:
        self._page_characters = 0
        return super().begin_page(*args, **kwargs)

    def render_char(self, *args: Any, **kwargs: Any) -> float:
        self._budget.character(self._page_characters)
        self._page_characters += 1
        # Charge before the library constructs LTChar, including Form XObjects.
        return super().render_char(*args, **kwargs)


class _BoundedAggregator(_BoundedCharacters, PDFPageAggregatorWithMarkedContent):
    pass


def _glyph(
    text: str,
    matrix: Any,
    adv: float,
    x0: float,
    x1: float,
    height: float,
    source: Any,
    offset: float = 0,
) -> Glyph | None:
    """A glyph on a horizontal line, or None for rotated text.

    `offset` is the distance between x0 and the same position in the matrix.
    """
    a, b, c, d, x, y = matrix
    # Scanned pages are often tilted a little, and a mirrored text matrix occurs in
    # their text layer.
    if abs(b) >= 0.05 * abs(a) or (a < 0 and d < 0):
        return None
    if b or c:
        # Slanted, as producers do for fonts without italics, or tilted. That makes
        # the bounding box wider, so that it overlaps the neighbors.
        x0, x1 = sorted((x + offset, x + offset + a * adv))
    return Glyph(text, x0, x1, y - x * b / a, height, source)


def _glyphs(chars: Iterable[LTChar]) -> list[Glyph]:
    glyphs = (
        _glyph(
            char.get_text(), char.matrix, char.adv, char.x0, char.x1, char.height, char
        )
        for char in chars
    )
    return [glyph for glyph in glyphs if glyph is not None]


class _BoundedTextConverter(_BoundedCharacters, TextConverter):
    """Text in reading order. Pages without right-to-left text are untouched."""

    _reader: LineReader | None = None

    def end_page(self, page: PDFPage) -> None:
        self._reader = None
        if isinstance(self.cur_item, LTPage):
            self._sort_rtl_lines(self.cur_item)
        super().end_page(page)

    def _sort_rtl_lines(self, page: LTPage) -> None:
        """Order the glyphs of right-to-left lines by position.

        Layout analysis builds lines from consecutive glyphs, and producers draw
        the parts of a mixed line in any order.
        """
        figures = [item for item in page if isinstance(item, LTFigure)]
        in_figures: list[LTChar] = []
        for figure in figures:
            figures.extend(item for item in figure if isinstance(item, LTFigure))
            in_figures.extend(item for item in figure if isinstance(item, LTChar))
        if has_rtl("".join(char.get_text() for char in in_figures)):
            # Layout analysis skips figures, which can hold parts of the page.
            for figure in figures:
                figure._objs = [item for item in figure if not isinstance(item, LTChar)]
            page.extend(in_figures)

        chars = [item for item in page if isinstance(item, LTChar)]
        if not has_rtl("".join(char.get_text() for char in chars)):
            return
        glyphs = _glyphs(chars)
        rows = arrange(glyphs)
        ordered: list[LTComponent] = []
        skip = {id(glyph.source) for glyph in glyphs}
        for row in rows:
            in_order = has_rtl("".join(glyph.text for glyph in row))
            for glyph in row:
                char = glyph.source
                char._text = glyph.text
                char.set_bbox((glyph.x0, char.y0, glyph.x1, char.y1))
                if in_order:
                    ordered.append(char)
                else:
                    skip.discard(id(char))
        page._objs = ordered + [item for item in page if id(item) not in skip]

        margin = self.laparams.word_margin if self.laparams is not None else 0.1
        self._reader = LineReader(
            rows,
            lambda a, b: b.x0 - a.x1
            > margin * max(a.x1 - a.x0, b.x1 - b.x0, a.height, b.height),
        )

    def receive_layout(self, ltpage: LTPage) -> None:
        if self._reader is not None:
            if self._reader.rtl and ltpage.groups:
                self._order_rtl_boxes(ltpage)
            for box in ltpage:
                if isinstance(box, LTTextBoxHorizontal):
                    self._rewrite_rtl_lines(box, self._reader)
        super().receive_layout(ltpage)

    def _order_rtl_boxes(self, page: LTPage) -> None:
        """Read columns from right to left. Mirrors LTTextGroupLRTB.analyze()."""
        assert self.laparams is not None and page.groups is not None
        flow = self.laparams.boxes_flow or 0
        order: dict[int, int] = {}
        pending: list[Any] = list(reversed(page.groups))
        while pending:
            item = pending.pop()
            if isinstance(item, LTTextGroup):
                children = list(item)
                if isinstance(item, LTTextGroupLRTB):
                    children.sort(
                        key=lambda obj: -(1 - flow) * obj.x1
                        - (1 + flow) * (obj.y0 + obj.y1)
                    )
                pending.extend(reversed(children))
            else:
                order[id(item)] = len(order)
        page._objs.sort(key=lambda item: order.get(id(item), len(order)))

    def _rewrite_rtl_lines(self, box: LTTextBoxHorizontal, reader: LineReader) -> None:
        if not reader.rtl and not has_rtl(box.get_text()):
            return
        lines = [
            sorted(
                _glyphs(item for item in line if isinstance(item, LTChar)),
                key=lambda glyph: glyph.x0 + glyph.x1,
            )
            for line in box
        ]
        rtl = reader.is_rtl_paragraph([line for line in lines if line])
        if rtl:
            box._objs.sort(key=lambda line: (-line.y1, -line.x1))
        for line in box:
            chars = [item for item in line if isinstance(item, LTChar)]
            glyphs = _glyphs(chars)
            if glyphs and len(glyphs) == len(chars):
                text = reader.read(glyphs, rtl)
                line._objs = [LTAnno(text.strip() + "\n")]


class _BoundedPage(Page):
    @property
    def layout(self) -> LTPage:
        if not hasattr(self, "_layout"):
            device = _BoundedAggregator(
                self.pdf.rsrcmgr, pageno=self.page_number, laparams=self.pdf.laparams
            )
            PDFPageInterpreter(self.pdf.rsrcmgr, device).process_page(self.page_obj)
            self._layout = device.get_result()
        return self._layout


class _BoundedPDF(PDF):
    @property
    def pages(self) -> list[Page]:
        if not hasattr(self, "_pages"):
            self._pages = []
            doctop: float = 0
            for number, page in enumerate(PDFPage.create_pages(self.doc), 1):
                if (
                    self.pages_to_parse is not None
                    and number not in self.pages_to_parse
                ):
                    continue
                bounded = _BoundedPage(self, page, number, initial_doctop=doctop)
                self._pages.append(bounded)
                doctop += bounded.height
        return self._pages

    def close(self) -> None:
        # Do not construct pages during cleanup, especially following a failure.
        for page in getattr(self, "_pages", []):
            page.close()
        self.flush_cache()
        if not self.stream_is_external:
            self.stream.close()


@contextmanager
def open_pdf(stream: io.BytesIO) -> Iterator[PDF]:
    with pdf_context():
        with _BoundedPDF.open(stream) as document:
            yield document


def extract_text(stream: BinaryIO) -> str:
    """pdfminer high-level text extraction with bounded devices and output."""
    with pdf_context(), PdfTextBuffer() as output:
        manager = PDFResourceManager()
        device = _BoundedTextConverter(manager, output, laparams=LAParams())
        try:
            interpreter = PDFPageInterpreter(manager, device)
            for page in PDFPage.get_pages(stream):
                interpreter.process_page(page)
            return output.getvalue()
        finally:
            device.close()


class PageWords:
    """Words of a page with their positions, as pdfplumber's extract_words() finds
    them, with right-to-left text in reading order.

    On a page that is mostly right-to-left the x-coordinates are mirrored. The
    first word of a line and the first column of a table, both on the right, then
    have the smallest x0, and the same layout rules apply to both directions.
    """

    def __init__(self, page: Page) -> None:
        self._reader: LineReader | None = None
        self._glyphs: dict[int, list[Glyph]] = {}
        options = {"keep_blank_chars": True, "x_tolerance": 3, "y_tolerance": 3}
        self.words: list[dict[str, Any]] = page.extract_words(**options)
        if not any(has_rtl(word["text"]) for word in self.words):
            return

        glyphs: list[Glyph] = []
        chars: list[dict[str, Any]] = []
        for char in page.chars:
            glyph = _glyph(
                # As extract_words() does.
                _LIGATURES.sub(lambda m: normalize("NFKC", m[0]), char["text"]),
                char["matrix"],
                char["adv"],
                char["x0"],
                char["x1"],
                char["height"],
                char,
                page.mediabox[0],
            )
            if glyph is not None:
                glyphs.append(glyph)
            else:
                chars.append(char)
        for row in arrange(glyphs):
            top = page.height - row[0].baseline + page.mediabox[1]
            for glyph in row:
                position = {"x0": glyph.x0, "x1": glyph.x1, "top": top}
                chars.append(
                    {**glyph.source, **position, "text": glyph.text, "upright": True}
                )
        self.words = extract_words(chars, return_chars=True, **options)
        for word in self.words:
            self._glyphs[id(word)] = [
                Glyph(char["text"], char["x0"], char["x1"], 0, char["height"])
                for char in word.pop("chars")
            ]
        self._reader = LineReader(
            self._glyphs.values(), lambda a, b: b.x0 - a.x1 > options["x_tolerance"]
        )
        if self._reader.rtl:
            for word in self.words:
                left, right = word["x0"], word["x1"]
                word["x0"] = page.bbox[0] + page.bbox[2] - right
                word["x1"] = page.bbox[0] + page.bbox[2] - left

    def join(self, words: list[dict[str, Any]]) -> str:
        """Text of the words of one line or table cell."""
        if self._reader is None:
            return " ".join(word["text"] for word in words)
        glyphs = [glyph for word in words for glyph in self._glyphs[id(word)]]
        return self._reader.read(glyphs)

    def to_text(self) -> str:
        """Plain text, line by line."""
        rows: list[list[dict[str, Any]]] = []
        for word in sorted(self.words, key=lambda word: word["top"]):
            if rows and word["top"] - rows[-1][0]["top"] <= 3:
                rows[-1].append(word)
            else:
                rows.append([word])
        return "\n".join(
            self.join(sorted(row, key=lambda word: word["x0"])) for row in rows
        )
