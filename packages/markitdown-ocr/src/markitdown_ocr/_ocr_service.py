"""
OCR Service Layer for MarkItDown
Provides LLM Vision-based image text extraction.
"""

import base64
import inspect
import io
from typing import Any, BinaryIO
from dataclasses import dataclass

from PIL import Image, UnidentifiedImageError

from markitdown import ResourceLimitExceeded, StreamInfo

from ._limits import OCRLimits, pillow_guard, read_image


@dataclass
class OCRResult:
    """Result from OCR extraction."""

    text: str
    confidence: float | None = None
    backend_used: str | None = None
    error: str | None = None


class LLMVisionOCRService:
    """OCR service using LLM vision models (OpenAI-compatible)."""

    def __init__(
        self,
        client: Any,
        model: str,
        default_prompt: str | None = None,
        *,
        ocr_limits: OCRLimits | None = None,
    ) -> None:
        """
        Initialize LLM Vision OCR service.

        Args:
            client: OpenAI-compatible client
            model: Model name (e.g., 'gpt-4o', 'gemini-2.0-flash')
            default_prompt: Default prompt for OCR extraction
            ocr_limits: Per-image pixel and byte limits (defaults to OCRLimits()).
        """
        self.client = client
        self.model = model
        if ocr_limits is not None and not isinstance(ocr_limits, OCRLimits):
            raise TypeError("ocr_limits must be an OCRLimits instance")
        self.limits = ocr_limits if ocr_limits is not None else OCRLimits()
        self.default_prompt = default_prompt or (
            "Extract all text from this image. "
            "Return ONLY the extracted text, maintaining the original "
            "layout and order. Do not add any commentary or description."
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

            content_type: str | None = None
            if stream_info:
                content_type = stream_info.mimetype

            # MIME metadata must not bypass raster image validation. Vector
            # formats such as SVG are forwarded without local rasterization,
            # but remain subject to the encoded-byte limit.
            with pillow_guard():
                try:
                    with Image.open(io.BytesIO(image_bytes)) as img:
                        self.limits.check_pixels(*img.size)
                        if not content_type:
                            fmt = img.format.lower() if img.format else "png"
                            content_type = f"image/{fmt}"
                except UnidentifiedImageError:
                    pass
            content_type = content_type or "image/png"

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
            return OCRResult(
                text=text.strip() if text else "",
                backend_used="llm_vision",
            )
        except ResourceLimitExceeded:
            raise
        except Exception as e:
            return OCRResult(text="", backend_used="llm_vision", error=str(e))
        finally:
            image_stream.seek(0)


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


def _read_ocr_image(ocr_service: LLMVisionOCRService, stream: BinaryIO) -> bytes:
    """Bound Office image reads before hashing as well as before encoding."""
    limits = (
        ocr_service.limits
        if isinstance(ocr_service, LLMVisionOCRService)
        else OCRLimits()
    )
    image_bytes = read_image(stream, limits)
    with pillow_guard():
        try:
            with Image.open(io.BytesIO(image_bytes)) as image:
                limits.check_pixels(*image.size)
        except (
            ResourceLimitExceeded,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ):
            raise
        except Exception:
            # Leave undecodable images to the OCR service's recoverable error path.
            pass
    return image_bytes
