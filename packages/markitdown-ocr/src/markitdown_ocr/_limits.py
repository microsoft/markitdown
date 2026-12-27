"""Limits on OCR image payloads and application-requested rasterization."""

import io
import math
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, BinaryIO, Iterator
from xml.etree.ElementTree import ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import DefusedXMLParser
from PIL import Image, UnidentifiedImageError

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
            raise ValueError("Invalid OCR image dimensions") from exc
        if not valid:
            raise ValueError("Invalid OCR image dimensions")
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


class _SVGValidationTarget:
    """Check the root while parsing the entire XML without building a tree."""

    def __init__(self) -> None:
        self._root_seen = False

    def start(self, tag: str, attributes: dict[str, str]) -> None:
        if not self._root_seen:
            if tag != "{http://www.w3.org/2000/svg}svg":
                raise ValueError("Not an SVG document")
            self._root_seen = True

    def end(self, tag: str) -> None:
        pass

    def data(self, text: str) -> None:
        pass

    def close(self) -> bool:
        return self._root_seen


def _is_svg(image_bytes: bytes) -> bool:
    parser = DefusedXMLParser(
        target=_SVGValidationTarget(),
        forbid_dtd=True,
        forbid_entities=True,
        forbid_external=True,
    )
    try:
        parser.feed(image_bytes)
        return parser.close()
    except (ParseError, DefusedXmlException, ValueError, LookupError):
        return False


def validate_image(image_bytes: bytes, limits: OCRLimits) -> str:
    """Check raster dimensions or identify SVG, returning the detected MIME type.

    SVG is a byte-limited exception forwarded without local rasterization. This
    checks its XML structure and root, not the cost of rendering its contents.
    """
    limits.check_bytes(len(image_bytes))
    with pillow_guard():
        try:
            with Image.open(io.BytesIO(image_bytes)) as image:
                limits.check_pixels(*image.size)
                return f"image/{image.format.lower() if image.format else 'png'}"
        except UnidentifiedImageError as exc:
            if _is_svg(image_bytes):
                return "image/svg+xml"
            raise ResourceLimitExceeded(
                "OCR image pixel limit cannot be verified: "
                "unrecognized image format or invalid SVG"
            ) from exc
        except (
            ResourceLimitExceeded,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
        ):
            raise
        except Exception as exc:
            raise ResourceLimitExceeded(
                "OCR image pixel limit cannot be verified: unreadable image dimensions"
            ) from exc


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
