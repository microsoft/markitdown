"""Budgets for PDF input, character creation, and extracted text.

These do not bound PDF stream decompression, font/object parsing, CPU time,
or total process memory.
"""

import io
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import BinaryIO, Iterator, Optional, NoReturn

from ._exceptions import ResourceLimitExceeded, UnsupportedFormatException
from ._stream_info import StreamInfo

_ZIP_SIGNATURES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


@dataclass(frozen=True)
class PdfLimits:
    """Finite limits for native PDF extraction, including the OCR converter.

    Character counts measure glyph allocations, including repeated extraction.
    Output is measured in Python string characters, not UTF-8 bytes. Limits do
    not constrain allocations internal to third-party PDF parsers or OCR services.
    """

    max_input_bytes: int = 128 * 1024 * 1024
    max_chars_per_page: int = 100_000
    max_total_chars: int = 2_000_000
    max_output_chars: int = 10_000_000

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass
class _PdfBudget:
    limits: PdfLimits
    characters: int = 0
    failure: Optional[str] = None

    def check(self) -> None:
        if self.failure is not None:
            raise ResourceLimitExceeded(self.failure)

    def fail(self, message: str) -> NoReturn:
        self.failure = message
        raise ResourceLimitExceeded(message)

    def character(self, page_characters: int) -> None:
        self.check()
        if page_characters >= self.limits.max_chars_per_page:
            self.fail("PDF per-page character limit exceeded")
        if self.characters >= self.limits.max_total_chars:
            self.fail("PDF total character limit exceeded")
        self.characters += 1

    def input_size(self, size: int) -> None:
        self.check()
        if size > self.limits.max_input_bytes:
            self.fail("PDF input byte limit exceeded")

    def output_size(self, size: int) -> None:
        self.check()
        if size > self.limits.max_output_chars:
            self.fail("PDF output character limit exceeded")


_current_pdf_budget: ContextVar[Optional[_PdfBudget]] = ContextVar(
    "markitdown_pdf_budget", default=None
)


def pdf_budget() -> _PdfBudget:
    return _current_pdf_budget.get() or _PdfBudget(PdfLimits())


@contextmanager
def pdf_context(limits: Optional[PdfLimits] = None) -> Iterator[_PdfBudget]:
    if limits is not None and not isinstance(limits, PdfLimits):
        raise TypeError("pdf_limits must be a PdfLimits instance")
    budget = _current_pdf_budget.get()
    token = None
    if budget is None:
        budget = _PdfBudget(limits if limits is not None else PdfLimits())
        token = _current_pdf_budget.set(budget)
    try:
        budget.check()
        try:
            yield budget
        except Exception:
            # pdfplumber may wrap exceptions. Preserve terminal budget failures.
            budget.check()
            raise
        budget.check()
    finally:
        if token is not None:
            _current_pdf_budget.reset(token)


def has_zip_header(stream: BinaryIO, *, offset: Optional[int] = None) -> bool:
    """Probe the current cursor or an explicit offset, restoring stream position."""
    position = stream.tell()
    try:
        if offset is not None:
            stream.seek(offset)
        prefix = b""
        while len(prefix) < 4:
            data = stream.read(4 - len(prefix))
            if not data:
                break
            prefix += data
        return prefix in _ZIP_SIGNATURES
    finally:
        stream.seek(position)


def read_pdf(stream: BinaryIO) -> io.BytesIO:
    """Read bounded chunks, including short reads and a one-byte overflow probe."""
    if has_zip_header(stream):
        raise UnsupportedFormatException("ZIP input is not a PDF")
    budget = pdf_budget()
    output = io.BytesIO()
    try:
        while True:
            data = stream.read(
                min(65536, budget.limits.max_input_bytes - output.tell() + 1)
            )
            if not data:
                break
            budget.input_size(output.tell() + len(data))
            output.write(data)
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise


def is_pdf(info: StreamInfo, prefix: bytes = b"") -> bool:
    # An enclosing ZIP takes precedence over PDF hints or embedded content.
    # Wait for more bytes if a short read could still be a ZIP signature.
    if any(
        signature.startswith(prefix) or prefix.startswith(signature)
        for signature in _ZIP_SIGNATURES
    ):
        return False

    return (
        (info.extension or "").lower() == ".pdf"
        or (info.mimetype or "")
        .lower()
        .startswith(("application/pdf", "application/x-pdf"))
        # Only a leading version line is evidence of a top-level PDF.
        or re.match(rb"(?:\xef\xbb\xbf)?\s*%PDF-\d\.\d[\r\n]", prefix) is not None
    )


class PdfInputGuard:
    """Check recognized PDFs before buffering downloaded/nonseekable input."""

    def __init__(self, info: StreamInfo, limits: PdfLimits):
        self.budget = _PdfBudget(limits)
        self.info = info
        self.prefix = b""
        self.size = 0
        self.recognized = is_pdf(info)

    def add(self, data: bytes) -> None:
        self.size += len(data)
        if len(self.prefix) < 1024:
            self.prefix += data[: 1024 - len(self.prefix)]
            self.recognized = is_pdf(self.info, self.prefix)
        if self.recognized:
            self.budget.input_size(self.size)


class PdfTextBuffer(io.StringIO):
    """Bound text before storing it, including pdfminer's incremental writes."""

    def __init__(self) -> None:
        super().__init__()
        self.budget = pdf_budget()

    def write(self, text: str) -> int:
        self.budget.output_size(self.tell() + len(text))
        return super().write(text)


class PdfTextParts:
    """Bound joined Markdown before retaining parts or allocating the result."""

    def __init__(self, separator: str = "\n\n") -> None:
        self.separator = separator
        self.parts: list[str] = []
        self.size = 0
        self.budget = pdf_budget()

    def check_addition(self, size: int) -> None:
        self.budget.output_size(
            self.size + (len(self.separator) if self.parts else 0) + size
        )

    def append(self, text: str) -> None:
        self.check_addition(len(text))
        self.size += (len(self.separator) if self.parts else 0) + len(text)
        self.parts.append(text)

    def join(self) -> str:
        self.budget.check()
        return self.separator.join(self.parts)
