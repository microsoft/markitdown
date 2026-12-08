"""Local pdfplumber/pdfminer adapters; no global library modifications.

Keep the layout construction and text-converter setup aligned with the supported
pdfplumber/pdfminer versions. Every device shares the current conversion budget.
"""

import io
from contextlib import contextmanager
from typing import Any, BinaryIO, Iterator

from pdfminer.converter import PDFLayoutAnalyzer, TextConverter
from pdfminer.layout import LAParams, LTPage
from pdfminer.pdfinterp import PDFPageInterpreter, PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfplumber.pdf import PDF
from pdfplumber.page import Page, PDFPageAggregatorWithMarkedContent

from .._pdf_limits import pdf_budget, pdf_context, PdfTextBuffer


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
    pass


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


def extract_pages_text(stream: BinaryIO, page_numbers: list[int]) -> dict[int, str]:
    """pdfminer text for the given pages, in document order, bounded per page.

    Interprets only the requested 1-based pages in a single pass and maps each
    page number to that page's text. Non-requested pages are skipped without
    interpretation, so the caller can re-interleave plain pages with form-page
    tables.
    """
    result: dict[int, str] = {}
    if not page_numbers:
        return result
    wanted = set(page_numbers)
    with pdf_context(), PdfTextBuffer() as output:
        manager = PDFResourceManager()
        device = _BoundedTextConverter(manager, output, laparams=LAParams())
        try:
            interpreter = PDFPageInterpreter(manager, device)
            previous = 0
            for number, page in enumerate(PDFPage.get_pages(stream), 1):
                if number not in wanted:
                    continue
                interpreter.process_page(page)
                text = output.getvalue()[previous:]
                previous = len(output.getvalue())
                result[number] = text
            return result
        finally:
            device.close()
