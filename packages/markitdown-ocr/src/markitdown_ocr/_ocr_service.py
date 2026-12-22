"""
OCR Service Layer for MarkItDown
Provides LLM Vision-based image text extraction.
"""

import base64
import inspect
from typing import Any, BinaryIO
from dataclasses import dataclass, field
from warnings import warn

from markitdown import ResourceLimitExceeded, StreamInfo

from ._limits import OCRLimits, pillow_guard, read_image, validate_image
from ._math import verify_formulas


@dataclass
class OCRResult:
    """Result from OCR extraction.

    warnings lists problems that did not stop recognition, such as formulas that
    could not be verified against the image.
    """

    text: str
    confidence: float | None = None
    backend_used: str | None = None
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


class LLMVisionOCRService:
    """OCR service using LLM vision models (OpenAI-compatible)."""

    def __init__(
        self,
        client: Any,
        model: str,
        default_prompt: str | None = None,
        *,
        ocr_limits: OCRLimits | None = None,
        verify_math: bool = True,
    ) -> None:
        """
        Initialize LLM Vision OCR service.

        Args:
            client: OpenAI-compatible client
            model: Model name (e.g., 'gpt-6-luna', 'gemini-2.0-flash')
            default_prompt: Default prompt for OCR extraction
            ocr_limits: Per-image pixel and byte limits (defaults to OCRLimits()).
            verify_math: Check each formula in a reply by drawing it back and
                asking the same model to confirm it against the image, repairing
                any that differ. False makes exactly one call per image.
        """
        self.client = client
        self.model = model
        if ocr_limits is not None and not isinstance(ocr_limits, OCRLimits):
            raise TypeError("ocr_limits must be an OCRLimits instance")
        self.limits = ocr_limits if ocr_limits is not None else OCRLimits()
        self.verify_math = verify_math
        self.default_prompt = default_prompt or (
            "Extract all text from this image. "
            "Return ONLY the extracted text, maintaining the original "
            "layout and order. Do not add any commentary or description. "
            "Write mathematical formulas in LaTeX, using $...$ for math within "
            "a line of text and $$...$$ for a formula on its own line."
        )

    def extract_text(
        self,
        image_stream: BinaryIO,
        prompt: str | None = None,
        stream_info: StreamInfo | None = None,
        **kwargs: Any,
    ) -> OCRResult:
        """Extract text using LLM vision."""
        if self.client is None:
            return OCRResult(
                text="",
                backend_used="llm_vision",
                error="LLM client not configured",
            )

        try:
            image_bytes = read_image(image_stream, self.limits)
            detected_type = validate_image(image_bytes, self.limits)

            content_type: str | None = None
            if stream_info:
                content_type = stream_info.mimetype

            content_type = content_type or detected_type

            base64_image = base64.b64encode(image_bytes).decode("utf-8")
            data_uri = f"data:{content_type};base64,{base64_image}"

            actual_prompt = prompt or self.default_prompt
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": actual_prompt},
                            {
                                "type": "image_url",
                                "image_url": {"url": data_uri},
                            },
                        ],
                    }
                ],
            )

            text = response.choices[0].message.content
            text = text.strip() if text else ""
            notes: list[str] = []
            if self.verify_math and text:
                try:
                    text, notes = verify_formulas(
                        self.client, self.model, data_uri, text
                    )
                except Exception as e:  # never lose the transcription to a check
                    notes = [f"The formula check failed ({e}); it was skipped."]
        except ResourceLimitExceeded:
            raise
        except Exception as e:
            return OCRResult(text="", backend_used="llm_vision", error=str(e))
        finally:
            image_stream.seek(0)

        for note in notes:
            warn(note, RuntimeWarning, stacklevel=2)
        return OCRResult(text=text, backend_used="llm_vision", warnings=notes)


def _extract_text_with_metadata(
    ocr_service: LLMVisionOCRService,
    image_stream: BinaryIO,
    stream_info: StreamInfo,
) -> OCRResult:
    """Forward metadata when supported, retaining the legacy stream-only call."""
    extract_text = ocr_service.extract_text
    try:
        inspect.signature(extract_text).bind(image_stream, stream_info=stream_info)
    except (TypeError, ValueError):
        # Unsupported or uninspectable signatures keep the legacy invocation.
        with pillow_guard():
            return extract_text(image_stream)
    # Keep service errors outside the signature check; never retry an OCR call.
    with pillow_guard():
        return extract_text(image_stream, stream_info=stream_info)


def _resolve_ocr_limits(
    ocr_service: LLMVisionOCRService | None, ocr_limits: OCRLimits | None = None
) -> OCRLimits:
    """Explicit converter policy wins over the active service's defaults."""
    if ocr_limits is not None:
        return ocr_limits
    if isinstance(ocr_service, LLMVisionOCRService):
        return ocr_service.limits
    return OCRLimits()


def _read_ocr_image(
    ocr_service: LLMVisionOCRService | None,
    stream: BinaryIO,
    *,
    ocr_limits: OCRLimits | None = None,
) -> bytes:
    """Bound Office image reads before hashing as well as before encoding."""
    limits = _resolve_ocr_limits(ocr_service, ocr_limits)
    image_bytes = read_image(stream, limits)
    validate_image(image_bytes, limits)
    return image_bytes
