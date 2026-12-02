"""
Enhanced PDF Converter with OCR support for embedded images.
Extracts images from PDFs and performs OCR while maintaining document context.
"""

import io
import sys
from contextlib import closing
from typing import Any, BinaryIO, NamedTuple, Optional

from markitdown import (
    DocumentConverter,
    DocumentConverterResult,
    ResourceLimitExceeded,
    StreamInfo,
)
from markitdown._exceptions import (
    MissingDependencyException,
    MISSING_DEPENDENCY_MESSAGE,
)
from ._ocr_service import (
    LLMVisionOCRService,
    _extract_text_with_metadata,
    _resolve_ocr_limits,
)
from ._limits import OCRLimits, image_to_png, pillow_guard
from markitdown._pdf_limits import (
    pdf_context,
    pdf_budget,
    read_pdf,
    has_zip_header,
    PdfTextParts,
)

# Import dependencies
_dependency_exc_info = None
try:
    import pdfminer
    import pdfminer.high_level
    from pdfminer.pdftypes import LITERALS_DCT_DECODE, PDFStream, resolve1
    from pdfminer.psparser import LIT
    import pdfplumber
    from markitdown.converter_utils._pdf import open_pdf, extract_text
    import pypdfium2
    from PIL import Image
except ImportError:
    _dependency_exc_info = sys.exc_info()


class _PageOCRServiceLimit(Exception):
    """The OCR service rejected a rendered page under its own image limits."""


def _render_page_to_png(page: Any, resolution: int, limits: OCRLimits) -> io.BytesIO:
    # pdfplumber renders the full native page before applying a crop. Check both
    # its page/crop geometry and the dimensions used by PDFium's bitmap allocator.
    scale = resolution / 72
    for box in (page.root_page.mediabox, page.root_page.cropbox, page.bbox):
        limits.check_pixels(box[2] - box[0], box[3] - box[1], scale)
    # A crop still rasterizes the entire page, including other embedded images.
    for img_dict in page.root_page.images:
        _inspect_jpeg(img_dict, limits)
    source = page.pdf.path or page.pdf.stream
    if not page.pdf.path:
        source.seek(0)
    with closing(pypdfium2.PdfDocument(source, password=page.pdf.password)) as document:
        with closing(document.get_page(page.page_number - 1)) as native_page:
            width, height = native_page.get_size()
            limits.check_pixels(width, height, scale)
    with pillow_guard():
        rendered = page.to_image(resolution=resolution)
        try:
            return image_to_png(rendered.original, limits)
        finally:
            rendered.original.close()
            rendered.annotated.close()


class _JPEGInfo(NamedTuple):
    data: bytes
    size: tuple[int, int]
    mode: str
    format: str | None


def _inspect_jpeg(img_dict: dict, limits: OCRLimits) -> _JPEGInfo | None:
    """Validate accessible JPEG headers independently of forwarding eligibility.

    Only inspect unencrypted, single-DCT streams already in memory. Other filter
    chains require decoding, which must not be invoked here to read a header.
    """
    stream = img_dict.get("stream")
    if not isinstance(stream, PDFStream) or stream.decipher is not None:
        return None
    filters = resolve1(stream.get("Filter"))
    if not isinstance(filters, list):
        filters = [filters]
    if len(filters) != 1 or resolve1(filters[0]) not in LITERALS_DCT_DECODE:
        return None

    # get_rawdata() returns the existing encoded bytes without expanding them.
    # PDFMiner may already have cached the data: DCT decoding preserves JPEG
    # bytes, so inspect that existing buffer as well, without calling get_data().
    data = stream.get_rawdata()
    if data is None:
        data = stream.data
    if data is None:
        raise ResourceLimitExceeded(
            "OCR image pixel limit cannot be verified: missing JPEG data"
        )
    limits.check_bytes(len(data))
    try:
        with (
            io.BytesIO(data) as header,
            pillow_guard(),
            Image.open(header, formats=["JPEG"]) as image,
        ):
            limits.check_pixels(*image.size)
            return _JPEGInfo(data, image.size, image.mode, image.format)
    except ResourceLimitExceeded:
        raise
    except Exception as exc:
        raise ResourceLimitExceeded(
            "OCR image pixel limit cannot be verified: unreadable JPEG dimensions"
        ) from exc


def _try_native_jpeg(img_dict: dict, jpeg: _JPEGInfo | None) -> io.BytesIO | None:
    """Forward validated JPEGs only when no PDF-specific processing is needed."""
    if jpeg is None or jpeg.format != "JPEG":
        return None
    stream = img_dict["stream"]
    if stream.get_rawdata() is None:
        return None

    # Deliberately exclude decode parameters, masks, external streams, and
    # alternate images. These can change how the JPEG appears in the PDF.
    if any(
        key in stream.attrs
        for key in (
            "Decode",
            "D",
            "DecodeParms",
            "DP",
            "Mask",
            "SMask",
            "ImageMask",
            "IM",
            "Alternates",
            "F",
            "FFilter",
            "FDecodeParms",
        )
    ):
        return None
    color_space = resolve1(stream.get("ColorSpace"))
    mode = "RGB" if color_space is LIT("DeviceRGB") else None
    if color_space is LIT("DeviceGray"):
        mode = "L"
    if mode is None or resolve1(stream.get("BitsPerComponent")) != 8:
        return None

    if jpeg.mode != mode or jpeg.size != (
        resolve1(stream.get("Width")),
        resolve1(stream.get("Height")),
    ):
        return None
    return io.BytesIO(jpeg.data)


def _extract_images_from_page(page: Any, limits: OCRLimits | None = None) -> list[dict]:
    """
    Preserve eligible native JPEGs and render other PDF image regions.

    Returns:
        List of dicts with 'stream', 'mimetype', 'name', 'y_pos' keys
    """
    images_info = []
    limits = limits if limits is not None else OCRLimits()

    try:
        # Try multiple methods to detect images
        images = []

        # Method 1: Use page.images (standard approach)
        if hasattr(page, "images") and page.images:
            images = page.images

        # Method 2: If no images found, try underlying PDF objects
        if not images and hasattr(page, "objects") and "image" in page.objects:
            images = page.objects.get("image", [])

        # Method 3: Try filtering all objects for image types
        if not images and hasattr(page, "objects"):
            all_objs = page.objects
            for obj_type in all_objs.keys():
                if "image" in obj_type.lower() or "xobject" in obj_type.lower():
                    potential_imgs = all_objs.get(obj_type, [])
                    if potential_imgs:
                        images = potential_imgs
                        break

        for i, img_dict in enumerate(images):
            try:
                jpeg = _inspect_jpeg(img_dict, limits)
                if "srcsize" in img_dict:
                    limits.check_pixels(*img_dict["srcsize"])

                x0 = max(img_dict.get("x0", 0), page.bbox[0])
                y0 = max(img_dict.get("top", 0), page.bbox[1])
                x1 = min(img_dict.get("x1", 0), page.bbox[2])
                y1 = min(img_dict.get("bottom", 0), page.bbox[3])
                if x1 <= x0 or y1 <= y0:
                    continue

                bbox = (x0, y0, x1, y1)
                original_bbox = tuple(
                    img_dict.get(key) for key in ("x0", "top", "x1", "bottom")
                )
                img_stream = (
                    _try_native_jpeg(img_dict, jpeg) if bbox == original_bbox else None
                )
                mimetype = "image/jpeg"
                if img_stream is None:
                    # Never use PDFStream.get_data(): its expansion is unbounded.
                    cropped_page = page.within_bbox(bbox)
                    img_stream = _render_page_to_png(cropped_page, 150, limits)
                    mimetype = "image/png"

                images_info.append(
                    {
                        "stream": img_stream,
                        "mimetype": mimetype,
                        "name": f"page_{page.page_number}_img_{i}",
                        "y_pos": y0,
                    }
                )

            except ResourceLimitExceeded:
                raise
            except Exception:
                continue

    except ResourceLimitExceeded:
        raise
    except Exception:
        pass

    return images_info


class PdfConverterWithOCR(DocumentConverter):
    """
    Enhanced PDF Converter with OCR support for embedded images.
    Maintains document structure while extracting text from images inline.
    """

    def __init__(
        self,
        ocr_service: Optional[LLMVisionOCRService] = None,
        *,
        ocr_limits: OCRLimits | None = None,
    ):
        super().__init__()
        self.ocr_service = ocr_service
        if ocr_limits is not None and not isinstance(ocr_limits, OCRLimits):
            raise TypeError("ocr_limits must be an OCRLimits instance")
        self._explicit_limits = ocr_limits

    @property
    def limits(self) -> OCRLimits:
        """Limits for the instance service, before any per-call override."""
        return self._resolve_limits(self.ocr_service)

    def _resolve_limits(self, ocr_service: LLMVisionOCRService | None) -> OCRLimits:
        return _resolve_ocr_limits(ocr_service, self._explicit_limits)

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        # Match convert(), which rewinds to the start of the stream.
        if extension == ".pdf":
            return not has_zip_header(file_stream, offset=0)

        if mimetype.startswith("application/pdf") or mimetype.startswith(
            "application/x-pdf"
        ):
            return not has_zip_header(file_stream, offset=0)

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        with pdf_context(kwargs.pop("pdf_limits", None)):
            file_stream.seek(0)
            with read_pdf(file_stream) as bounded_stream:
                return self._convert_pdf(bounded_stream, stream_info, **kwargs)

    def _convert_pdf(
        self,
        pdf_bytes: io.BytesIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        if _dependency_exc_info is not None:
            assert _dependency_exc_info[1] is not None
            raise MissingDependencyException(
                MISSING_DEPENDENCY_MESSAGE.format(
                    converter=type(self).__name__,
                    extension=".pdf",
                    feature="pdf",
                )
            ) from _dependency_exc_info[1].with_traceback(_dependency_exc_info[2])

        # Get OCR service if available (from kwargs or instance)
        ocr_service: LLMVisionOCRService | None = (
            kwargs.get("ocr_service") or self.ocr_service
        )
        limits = self._resolve_limits(ocr_service)

        markdown_content = PdfTextParts()

        try:
            with open_pdf(pdf_bytes) as pdf:
                for page_num, page in enumerate(pdf.pages, 1):
                    markdown_content.append(f"\n## Page {page_num}\n")
                    text_content = page.extract_text() or ""

                    # If OCR is enabled, interleave text and images by position
                    if ocr_service:
                        # Extract first so image limits are enforced even when the
                        # page itself is rendered for OCR. The extracted images also
                        # provide the recovery path if rendering fails.
                        images_on_page = self._extract_page_images(
                            pdf_bytes, page_num, limits=limits
                        )

                        # A page with no extractable text is scanned content. OCR the
                        # rendered page instead of any small embedded logos or icons.
                        if not text_content.strip():
                            try:
                                ocr_text = self._ocr_page(
                                    page, ocr_service, limits=limits
                                )
                            except ResourceLimitExceeded:
                                raise
                            except _PageOCRServiceLimit as e:
                                # The service allowance may still accept a smaller
                                # embedded image even when the full page does not fit.
                                image_ocr = self._ocr_images(
                                    images_on_page, ocr_service
                                )
                                if not image_ocr:
                                    raise ResourceLimitExceeded(str(e)) from e
                                ocr_text = "\n\n".join(image_ocr)
                            except Exception as e:  # noqa: BLE001
                                # Rendering can fail for a page even when its embedded
                                # image stream remains readable. Keep full-page OCR as the
                                # preferred path, but retain the previous image-level
                                # recovery behavior in that case.
                                image_ocr = self._ocr_images(
                                    images_on_page, ocr_service
                                )
                                ocr_text = "\n\n".join(image_ocr) or (
                                    f"*[Error processing page {page_num}: {e!s}]*"
                                )
                            markdown_content.append(f"\n\n{ocr_text}\n")
                            continue

                        if images_on_page:
                            # Extract text lines with Y positions
                            chars = page.chars
                            if chars:
                                # Group chars into lines based on Y position
                                lines_with_y = []
                                current_line = []
                                current_y = None

                                for char in sorted(
                                    chars, key=lambda c: (c["top"], c["x0"])
                                ):
                                    y = char["top"]
                                    if current_y is None:
                                        current_y = y
                                    elif abs(y - current_y) > 2:  # New line threshold
                                        if current_line:
                                            text = "".join(
                                                [c["text"] for c in current_line]
                                            )
                                            lines_with_y.append(
                                                {"y": current_y, "text": text.strip()}
                                            )
                                        current_line = []
                                        current_y = y
                                    current_line.append(char)

                                # Add last line
                                if current_line:
                                    text = "".join([c["text"] for c in current_line])
                                    lines_with_y.append(
                                        {"y": current_y, "text": text.strip()}
                                    )
                            else:
                                # Fallback: use simple text extraction
                                lines_with_y = [
                                    {"y": i * 10, "text": line}
                                    for i, line in enumerate(text_content.split("\n"))
                                ]

                            # OCR all images
                            image_data = []
                            ocr_characters = 0
                            for img_info in images_on_page:
                                ocr_result = _extract_text_with_metadata(
                                    ocr_service,
                                    img_info["stream"],
                                    StreamInfo(mimetype=img_info["mimetype"]),
                                )
                                ocr_characters += len(ocr_result.text)
                                pdf_budget().output_size(ocr_characters)
                                if ocr_result.text.strip():
                                    image_data.append(
                                        {
                                            "y_pos": img_info["y_pos"],
                                            "name": img_info["name"],
                                            "ocr_text": ocr_result.text,
                                            "backend": ocr_result.backend_used,
                                            "type": "image",
                                        }
                                    )

                            # Add text items
                            content_items = [
                                {
                                    "y_pos": item["y"],
                                    "text": item["text"],
                                    "type": "text",
                                }
                                for item in lines_with_y
                                if item["text"]
                            ]
                            content_items.extend(image_data)

                            # Sort all items by Y position (top to bottom)
                            content_items.sort(key=lambda x: x["y_pos"])

                            # Build markdown by interleaving text and images
                            for item in content_items:
                                if item["type"] == "text":
                                    markdown_content.append(item["text"])
                                else:  # image
                                    ocr_text = item["ocr_text"]
                                    markdown_content.check_addition(
                                        len(ocr_text)
                                        + len("\n\n*[Image OCR]\n\n[End OCR]*\n")
                                    )
                                    img_marker = (
                                        f"\n\n*[Image OCR]\n{ocr_text}\n[End OCR]*\n"
                                    )
                                    markdown_content.append(img_marker)
                        else:
                            # No images detected - just extract regular text
                            if text_content.strip():
                                markdown_content.append(text_content.strip())
                    else:
                        # No OCR, just extract text
                        if text_content.strip():
                            markdown_content.append(text_content.strip())

                    page.close()

                # Build final markdown
                markdown = markdown_content.join().strip()

                # Fallback to pdfminer if empty
                if not markdown:
                    pdf_bytes.seek(0)
                    markdown = extract_text(pdf_bytes)

        except ResourceLimitExceeded:
            raise
        except Exception:
            pdf_budget().check()
            # Fallback to pdfminer
            try:
                pdf_bytes.seek(0)
                markdown = extract_text(pdf_bytes)
            except ResourceLimitExceeded:
                raise
            except Exception:
                pdf_budget().check()
                markdown = ""

        # Final fallback: If still empty/whitespace and OCR is available,
        # treat as scanned PDF and OCR full pages
        if ocr_service and (not markdown or not markdown.strip()):
            pdf_bytes.seek(0)
            markdown = self._ocr_full_pages(pdf_bytes, ocr_service, limits=limits)

        pdf_budget().output_size(len(markdown))
        return DocumentConverterResult(markdown=markdown)

    def _extract_page_images(
        self,
        pdf_bytes: io.BytesIO,
        page_num: int,
        *,
        limits: OCRLimits | None = None,
    ) -> list[dict]:
        """
        Extract images from a PDF page using pdfplumber.

        Args:
            pdf_bytes: PDF file as BytesIO
            page_num: Page number (1-indexed)
            limits: Resolved conversion limits; defaults to the instance policy

        Returns:
            List of image info dicts with 'stream', 'bbox', 'name', 'y_pos'
        """
        limits = limits if limits is not None else self.limits
        images = []

        try:
            pdf_bytes.seek(0)
            with open_pdf(pdf_bytes) as pdf:
                if page_num <= len(pdf.pages):
                    page = pdf.pages[page_num - 1]  # 0-indexed
                    images = _extract_images_from_page(page, limits)
        except ResourceLimitExceeded:
            raise
        except Exception:
            pdf_budget().check()
            pass

        # Sort by vertical position (top to bottom)
        images.sort(key=lambda x: x["y_pos"])

        return images

    def _ocr_images(
        self,
        images_on_page: list[dict],
        ocr_service: LLMVisionOCRService,
    ) -> list[str]:
        image_ocr = []
        for img_info in images_on_page:
            ocr_result = _extract_text_with_metadata(
                ocr_service,
                img_info["stream"],
                StreamInfo(mimetype=img_info["mimetype"]),
            )
            if ocr_result.text.strip():
                image_ocr.append(f"*[Image OCR]\n{ocr_result.text.strip()}\n[End OCR]*")
        return image_ocr

    def _ocr_page(
        self,
        page: Any,
        ocr_service: LLMVisionOCRService,
        *,
        limits: OCRLimits | None = None,
    ) -> str:
        """Render and OCR one PDF page."""
        limits = limits if limits is not None else self._resolve_limits(ocr_service)
        img_stream = _render_page_to_png(page, 300, limits)
        try:
            try:
                ocr_result = _extract_text_with_metadata(
                    ocr_service, img_stream, StreamInfo(mimetype="image/png")
                )
            except ResourceLimitExceeded as exc:
                raise _PageOCRServiceLimit(str(exc)) from exc
        finally:
            img_stream.close()

        if ocr_result.text.strip():
            return f"*[Image OCR]\n{ocr_result.text.strip()}\n[End OCR]*"
        return "*[No text could be extracted from this page]*"

    def _ocr_full_pages(
        self,
        pdf_bytes: io.BytesIO,
        ocr_service: LLMVisionOCRService,
        *,
        limits: OCRLimits | None = None,
    ) -> str:
        """
        Fallback for scanned PDFs: Convert entire pages to images and OCR them.
        Used when text extraction returns empty/whitespace results.

        Args:
            pdf_bytes: PDF file as BytesIO
            ocr_service: OCR service to use
            limits: Resolved conversion limits; otherwise resolved from the service

        Returns:
            Markdown text extracted from OCR of full pages
        """
        limits = limits if limits is not None else self._resolve_limits(ocr_service)
        markdown_parts = PdfTextParts()

        try:
            pdf_bytes.seek(0)
            with open_pdf(pdf_bytes) as pdf:
                for page_num, page in enumerate(pdf.pages, 1):
                    try:
                        markdown_parts.append(f"\n## Page {page_num}\n")

                        # Render page to image
                        img_stream = _render_page_to_png(page, 300, limits)

                        # Run OCR
                        ocr_result = _extract_text_with_metadata(
                            ocr_service, img_stream, StreamInfo(mimetype="image/png")
                        )
                        markdown_parts.check_addition(
                            len(ocr_result.text) + len("*[Image OCR]\n\n[End OCR]*")
                        )

                        if ocr_result.text.strip():
                            text = ocr_result.text.strip()
                            markdown_parts.append(f"*[Image OCR]\n{text}\n[End OCR]*")
                        else:
                            markdown_parts.append(
                                "*[No text could be extracted from this page]*"
                            )

                    except ResourceLimitExceeded:
                        raise
                    except Exception as e:
                        pdf_budget().check()
                        markdown_parts.append(
                            f"*[Error processing page {page_num}: {str(e)}]*"
                        )
                        continue
                    finally:
                        page.close()

        except ResourceLimitExceeded:
            raise
        except Exception:
            pdf_budget().check()
            # pdfplumber failed (e.g. malformed EOF) — try PyMuPDF for rendering
            markdown_parts = PdfTextParts()
            try:
                import fitz  # PyMuPDF

                pdf_bytes.seek(0)
                with fitz.open(stream=pdf_bytes.read(), filetype="pdf") as doc:
                    for page_num in range(1, doc.page_count + 1):
                        try:
                            markdown_parts.append(f"\n## Page {page_num}\n")
                            page = doc[page_num - 1]
                            mat = fitz.Matrix(300 / 72, 300 / 72)  # 300 DPI
                            rectangle = page.rect * mat
                            limits.check_pixels(rectangle.width, rectangle.height)
                            bounds = rectangle.irect
                            limits.check_pixels(bounds.width, bounds.height)
                            with pillow_guard():
                                pix = page.get_pixmap(
                                    matrix=mat, colorspace=fitz.csRGB, alpha=False
                                )
                                limits.check_pixels(pix.width, pix.height)
                                with Image.frombytes(
                                    "RGB", (pix.width, pix.height), pix.samples
                                ) as image:
                                    img_stream = image_to_png(image, limits)

                            ocr_result = _extract_text_with_metadata(
                                ocr_service,
                                img_stream,
                                StreamInfo(mimetype="image/png"),
                            )
                            markdown_parts.check_addition(
                                len(ocr_result.text) + len("*[Image OCR]\n\n[End OCR]*")
                            )

                            if ocr_result.text.strip():
                                text = ocr_result.text.strip()
                                markdown_parts.append(
                                    f"*[Image OCR]\n{text}\n[End OCR]*"
                                )
                            else:
                                markdown_parts.append(
                                    "*[No text could be extracted from this page]*"
                                )

                        except ResourceLimitExceeded:
                            raise
                        except Exception as e:
                            pdf_budget().check()
                            markdown_parts.append(
                                f"*[Error processing page {page_num}: {str(e)}]*"
                            )
                            continue
            except ResourceLimitExceeded:
                raise
            except Exception:
                pdf_budget().check()
                return "*[Error: Could not process scanned PDF]*"

        return markdown_parts.join().strip()
