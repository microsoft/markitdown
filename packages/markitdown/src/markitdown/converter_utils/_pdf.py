"""Local pdfplumber/pdfminer adapters; no global library modifications.

Keep the layout construction and text-converter setup aligned with the supported
pdfplumber/pdfminer versions. Every device shares the current conversion budget.
"""

import io
import unicodedata
from contextlib import contextmanager
from typing import Any, BinaryIO, Iterator

from pdfminer.converter import PDFLayoutAnalyzer, TextConverter
from pdfminer.layout import (
    LAParams,
    LTAnno,
    LTChar,
    LTPage,
    LTTextLineVertical,
)
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfplumber.pdf import PDF
from pdfplumber.page import Page, PDFPageAggregatorWithMarkedContent

from .._pdf_limits import pdf_budget, pdf_context, PdfTextBuffer

# Vertical CJK text typically uses leading slightly larger than pdfminer's
# default word_margin (0.1), which causes LTTextLineVertical.add to insert
# synthetic spaces between every upright character. Apply this relaxed margin
# only to vertical text lines so horizontal word spacing is unaffected.
_VERTICAL_WORD_MARGIN = 0.25


def _should_drop_vertical_space(line: LTTextLineVertical, index: int) -> bool:
    """Return True if line[index] is a synthetic inter-character space."""
    objs = line._objs
    if index <= 0 or index >= len(objs) - 1:
        return False
    prev_obj = objs[index - 1]
    next_obj = objs[index + 1]
    if not (isinstance(prev_obj, LTChar) and isinstance(next_obj, LTChar)):
        return False
    margin = _VERTICAL_WORD_MARGIN * max(next_obj.width, next_obj.height)
    return next_obj.y1 + margin >= prev_obj.y0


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


class _BoundedTextConverter(_BoundedCharacters, TextConverter):
    def end_page(self, page: Any) -> None:
        # Enable vertical grouping only on pages where most glyphs are CJK
        # (wide/fullwidth) or rotated, so stacked Latin letters (e.g. "A..D"
        # above a line at the same x) are not merged into a vertical run.
        if self.laparams is not None:
            chars = [obj for obj in self.cur_item if isinstance(obj, LTChar)]
            vertical = sum(
                not obj.upright
                or unicodedata.east_asian_width((obj.get_text() or " ")[0]) in "WF"
                for obj in chars
            )
            self.laparams.detect_vertical = 2 * vertical > len(chars)
        super().end_page(page)

    def receive_layout(self, ltpage: LTPage) -> None:
        # Remove synthetic inter-character spaces in vertical lines only when
        # their gap falls within _VERTICAL_WORD_MARGIN, leaving horizontal
        # text lines and real space glyphs untouched.
        stack: list[Any] = [ltpage]
        while stack:
            item = stack.pop()
            if isinstance(item, LTTextLineVertical):
                item._objs = [
                    obj
                    for idx, obj in enumerate(item._objs)
                    if not (
                        isinstance(obj, LTAnno)
                        and obj.get_text() == " "
                        and _should_drop_vertical_space(item, idx)
                    )
                ]
            elif hasattr(item, "_objs"):
                stack.extend(item._objs)
        super().receive_layout(ltpage)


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
