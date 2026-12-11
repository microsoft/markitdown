"""DOCX image OCR using the core document conversion pipeline."""

import hashlib
import html
from typing import Any, BinaryIO, Optional
from warnings import warn

from markitdown import DocumentConverterResult, StreamInfo
from markitdown.converters import DocxConverter

from ._limits import OCRLimits
from ._ocr_service import (
    LLMVisionOCRService,
    _extract_text_with_metadata,
    _read_ocr_image,
    _resolve_ocr_limits,
)


class DocxConverterWithOCR(DocxConverter):
    """Recognize embedded images while inheriting native DOCX conversion."""

    def __init__(
        self,
        ocr_service: Optional[LLMVisionOCRService] = None,
        *,
        ocr_limits: OCRLimits | None = None,
    ):
        super().__init__()
        if not hasattr(DocxConverter, "_image_to_html"):
            raise RuntimeError(
                "DOCX OCR requires markitdown>=0.1.10,<2.0 for the "
                "DocxConverter._image_to_html hook. "
                "Upgrade with: pip install --upgrade 'markitdown>=0.1.10,<2.0'."
            )
        self.ocr_service = ocr_service
        if ocr_limits is not None and not isinstance(ocr_limits, OCRLimits):
            raise TypeError("ocr_limits must be an OCRLimits instance")
        self._explicit_limits = ocr_limits

    @property
    def limits(self) -> OCRLimits:
        """Limits for the instance service, before any per-call override."""
        return _resolve_ocr_limits(self.ocr_service, self._explicit_limits)

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        # Keep repeated-image recognition local to this document, not the instance.
        kwargs["_docx_ocr_cache"] = {}
        return super().convert(file_stream, stream_info, **kwargs)

    def _image_to_html(
        self,
        image_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> Optional[str]:
        ocr_service = kwargs.get("ocr_service") or self.ocr_service
        if ocr_service is None:
            return None

        cache: dict[bytes, Optional[str]] = kwargs.get("_docx_ocr_cache", {})
        key = hashlib.sha256(
            _read_ocr_image(ocr_service, image_stream, ocr_limits=self._explicit_limits)
        ).digest()
        image_stream.seek(0)
        if key in cache:
            return cache[key]

        result = _extract_text_with_metadata(ocr_service, image_stream, stream_info)
        if result.error:
            warn(
                f"DOCX image OCR failed: {result.error}. Keeping the native image.",
                RuntimeWarning,
                stacklevel=2,
            )
            cache[key] = None
            return None
        text = result.text.strip()
        if not text:
            cache[key] = None
            return None

        text = text.replace("\r\n", "\n").replace("\r", "\n")
        content = html.escape(text).replace("\n", "<br>")
        fragment = f"<p><em>[Image OCR]<br>{content}<br>[End OCR]</em></p>"
        cache[key] = fragment
        return fragment
