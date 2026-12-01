"""Limits on OCR image payloads and application-requested rasterization."""

import io
import math
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, BinaryIO, Iterator

from PIL import Image

from markitdown import ResourceLimitExceeded


@dataclass(frozen=True)
class OCRLimits:
    """Per-image limits, not a bound on PDF parsing or total process memory."""

    max_image_pixels: int = 40_000_000
    max_image_bytes: int = 20 * 1024 * 1024

    def __post_init__(self) -> None:
        for name in ("max_image_pixels", "max_image_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")

    def check_pixels(self, width: float, height: float, scale: float = 1) -> None:
        try:
            width, height = width * scale, height * scale
            valid = (
                math.isfinite(width)
                and math.isfinite(height)
                and width > 0
                and height > 0
            )
            pixels = math.ceil(width) * math.ceil(height) if valid else 0
        except (TypeError, ValueError, OverflowError) as exc:
            raise ResourceLimitExceeded("Invalid OCR image dimensions") from exc
        if not valid:
            raise ResourceLimitExceeded("Invalid OCR image dimensions")
        if pixels > self.max_image_pixels:
            raise ResourceLimitExceeded("OCR image pixel limit exceeded")

    def check_bytes(self, size: int) -> None:
        if size > self.max_image_bytes:
            raise ResourceLimitExceeded("OCR image byte limit exceeded")


@contextmanager
def pillow_guard() -> Iterator[None]:
    """Never turn Pillow's bomb protections into a recoverable OCR error."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            yield
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ResourceLimitExceeded(
            "Pillow image decompression limit exceeded"
        ) from exc


def read_image(stream: BinaryIO, limits: OCRLimits) -> bytes:
    """Read at most the byte limit plus one probe byte, including short reads."""
    stream.seek(0)
    try:
        with io.BytesIO() as output:
            while True:
                chunk = stream.read(
                    min(64 * 1024, limits.max_image_bytes + 1 - output.tell())
                )
                if not chunk:
                    return output.getvalue()
                limits.check_bytes(output.tell() + len(chunk))
                output.write(chunk)
    finally:
        stream.seek(0)


class _ImageBuffer(io.BytesIO):
    def __init__(self, limits: OCRLimits):
        super().__init__()
        self._limits = limits

    def write(self, data: Any) -> int:
        self._limits.check_bytes(self.tell() + memoryview(data).nbytes)
        return super().write(data)


def image_to_png(image: Image.Image, limits: OCRLimits) -> io.BytesIO:
    """Check pixels before encoding, and stop PNG writes at the byte limit."""
    limits.check_pixels(*image.size)
    output = _ImageBuffer(limits)
    try:
        with pillow_guard():
            image.save(output, format="PNG")
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
