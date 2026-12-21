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
from pdfminer.pdftypes import PDFObjRef
from pdfminer.psexceptions import PSException
from pdfminer.psparser import PSLiteral
from pdfminer.utils import decode_text
from pdfplumber.pdf import PDF
from pdfplumber.page import Page, PDFPageAggregatorWithMarkedContent

from .._pdf_limits import pdf_budget, pdf_context, PdfTextBuffer


def _annotation_value(value: Any) -> Any:
    # Resolve only the requested field. A popup can point back to its parent.
    if isinstance(value, PDFObjRef):
        try:
            return value.resolve()
        except PSException:
            return None
    return value


def _annotation_text(value: Any) -> str:
    value = _annotation_value(value)
    if not isinstance(value, bytes):
        return ""
    text = (
        value.decode("utf-8-sig", errors="replace")
        if value.startswith(b"\xef\xbb\xbf")
        else decode_text(value)
    )
    return " ".join(text.split())


def review_annotations(page: Page) -> Iterator[str]:
    """Read each comment once without following popup or reply links."""
    entries = _annotation_value(page.page_obj.annots)
    if not isinstance(entries, list):
        return

    seen = set()
    for entry in entries:
        if isinstance(entry, PDFObjRef):
            if entry.objid in seen:
                continue
            seen.add(entry.objid)
        annotation = _annotation_value(entry)
        if not isinstance(annotation, dict):
            continue
        subtype = _annotation_value(annotation.get("Subtype"))
        if not isinstance(subtype, PSLiteral) or subtype.name not in {
            "Text",
            "FreeText",
            "Highlight",
            "Underline",
            "Squiggly",
            "StrikeOut",
        }:
            continue
        text = _annotation_text(annotation.get("Contents"))
        if not text:
            continue
        author = _annotation_text(annotation.get("T"))
        label = f"{subtype.name}, {author}" if author else subtype.name
        yield f"- Page {page.page_number} [{label}]: {text}"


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
