from contextlib import contextmanager
from typing import Any, BinaryIO, Iterator, Optional, Union
import base64
import io
import mimetypes
import warnings
from ._exiftool import exiftool_metadata
from .._base_converter import DocumentConverter, DocumentConverterResult
from .._exceptions import FileConversionException, ResourceLimitExceeded
from .._stream_info import StreamInfo

try:
    from PIL import Image as _PIL_IMAGE
    from PIL import UnidentifiedImageError as _PIL_UNIDENTIFIED_IMAGE_ERROR
except ImportError:
    _PIL_IMAGE = None  # type: ignore[assignment]
    _PIL_UNIDENTIFIED_IMAGE_ERROR = None  # type: ignore[assignment,misc]

ACCEPTED_MIME_TYPE_PREFIXES = [
    "image/jpeg",
    "image/png",
    "image/tiff",
]

ACCEPTED_FILE_EXTENSIONS = [".jpg", ".jpeg", ".png", ".tif", ".tiff"]

_TIFF_EXTENSIONS = (".tif", ".tiff")
_TIFF_MIME_PREFIX = "image/tiff"
_PNG_STREAM_INFO = StreamInfo(extension=".png", mimetype="image/png")

_METADATA_FIELDS = [
    "ImageSize",
    "Title",
    "Caption",
    "Description",
    "Keywords",
    "Artist",
    "Author",
    "DateTimeOriginal",
    "CreateDate",
    "GPSPosition",
]


@contextmanager
def _pillow_bomb_guard() -> Iterator[None]:
    """Convert Pillow decompression bomb protections into ResourceLimitExceeded."""
    if _PIL_IMAGE is None:
        yield
        return

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", _PIL_IMAGE.DecompressionBombWarning)
            yield
    except (
        _PIL_IMAGE.DecompressionBombError,
        _PIL_IMAGE.DecompressionBombWarning,
    ) as exc:
        raise ResourceLimitExceeded(
            "Pillow image decompression limit exceeded"
        ) from exc


def _is_tiff(stream_info: StreamInfo) -> bool:
    mimetype = (stream_info.mimetype or "").lower()
    extension = (stream_info.extension or "").lower()
    return extension in _TIFF_EXTENSIONS or mimetype.startswith(_TIFF_MIME_PREFIX)


def _format_metadata(metadata: Any) -> str:
    if not metadata:
        return ""
    md_content = ""
    for field in _METADATA_FIELDS:
        if field in metadata:
            md_content += f"{field}: {metadata[field]}\n"
    return md_content


def _encode_frame_as_png(frame: Any) -> io.BytesIO:
    """Encode a single Pillow image frame into an in-memory PNG stream."""
    png_stream = io.BytesIO()
    converted = None
    try:
        with _pillow_bomb_guard():
            target = frame
            if target.mode not in ("1", "L", "LA", "RGB", "RGBA"):
                has_alpha = (
                    "A" in target.mode
                    or "a" in target.mode
                    or "transparency" in getattr(target, "info", {})
                )
                target = frame.convert("RGBA" if has_alpha else "RGB")
                converted = target
            target.save(png_stream, format="PNG")
        png_stream.seek(0)
        return png_stream
    except BaseException:
        png_stream.close()
        raise
    finally:
        if converted is not None:
            converted.close()


class ImageConverter(DocumentConverter):
    """
    Converts images (JPEG, PNG, and single- or multi-page TIFF) to markdown via
    extraction of metadata (if `exiftool` is installed), and description via a
    multimodal LLM (if an llm_client is configured).
    """

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        if extension in ACCEPTED_FILE_EXTENSIONS:
            return True

        for prefix in ACCEPTED_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return True

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> DocumentConverterResult:
        # Add metadata
        metadata = exiftool_metadata(
            file_stream, exiftool_path=kwargs.get("exiftool_path")
        )

        if _is_tiff(stream_info):
            return self._convert_tiff(
                file_stream,
                stream_info,
                metadata=metadata,
                **kwargs,
            )

        md_content = _format_metadata(metadata)

        # Try describing the image with GPT
        llm_client = kwargs.get("llm_client")
        llm_model = kwargs.get("llm_model")
        if llm_client is not None and llm_model is not None:
            llm_description = self._get_llm_description(
                file_stream,
                stream_info,
                client=llm_client,
                model=llm_model,
                prompt=kwargs.get("llm_prompt"),
            )

            if llm_description is not None:
                md_content += "\n# Description:\n" + llm_description.strip() + "\n"

        return DocumentConverterResult(
            markdown=md_content,
        )

    def _convert_tiff(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        *,
        metadata: Any,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        llm_client = kwargs.get("llm_client")
        llm_model = kwargs.get("llm_model")
        llm_prompt = kwargs.get("llm_prompt")

        # Fall back to single-frame handling when Pillow is not installed.
        if _PIL_IMAGE is None:
            md_content = _format_metadata(metadata)
            if llm_client is not None and llm_model is not None:
                llm_description = self._get_llm_description(
                    file_stream,
                    stream_info,
                    client=llm_client,
                    model=llm_model,
                    prompt=llm_prompt,
                )
                if llm_description is not None:
                    md_content += "\n# Description:\n" + llm_description.strip() + "\n"
            return DocumentConverterResult(markdown=md_content)

        cur_pos = file_stream.tell()
        owned_stream: Optional[io.BytesIO] = None
        try:
            if cur_pos == 0:
                pillow_stream: BinaryIO = file_stream
            else:
                owned_stream = io.BytesIO(file_stream.read())
                pillow_stream = owned_stream

            open_errors: tuple[type[BaseException], ...] = (
                OSError,
                SyntaxError,
                ValueError,
            )
            if _PIL_UNIDENTIFIED_IMAGE_ERROR is not None:
                open_errors = (_PIL_UNIDENTIFIED_IMAGE_ERROR,) + open_errors

            try:
                with _pillow_bomb_guard():
                    img = _PIL_IMAGE.open(pillow_stream)
            except ResourceLimitExceeded:
                raise
            except open_errors as exc:
                raise FileConversionException(
                    f"Failed to read TIFF image: {exc}"
                ) from exc

            with img:
                n_frames = max(getattr(img, "n_frames", 1), 1)

                if n_frames == 1:
                    width, height = img.size
                    effective_metadata = dict(metadata) if metadata else {}
                    if "ImageSize" not in effective_metadata:
                        effective_metadata["ImageSize"] = f"{width}x{height}"
                    md_content = _format_metadata(effective_metadata)

                    if llm_client is not None and llm_model is not None:
                        try:
                            png_stream = _encode_frame_as_png(img)
                        except ResourceLimitExceeded:
                            raise
                        except open_errors as exc:
                            raise FileConversionException(
                                f"Failed to decode TIFF image: {exc}"
                            ) from exc

                        with png_stream:
                            llm_description = self._get_llm_description(
                                png_stream,
                                _PNG_STREAM_INFO,
                                client=llm_client,
                                model=llm_model,
                                prompt=llm_prompt,
                            )
                        if llm_description is not None:
                            md_content += (
                                "\n# Description:\n" + llm_description.strip() + "\n"
                            )

                    return DocumentConverterResult(markdown=md_content)

                # Multi-page TIFF: iterate frames lazily one at a time.
                md_content = _format_metadata(metadata)
                page_sections: list[str] = []

                for page_idx in range(n_frames):
                    try:
                        with _pillow_bomb_guard():
                            img.seek(page_idx)
                            width, height = img.size
                    except ResourceLimitExceeded:
                        raise
                    except EOFError:
                        break
                    except open_errors:
                        page_sections.append(
                            f"## Page {page_idx + 1}\n\n"
                            "[Unreadable or unsupported TIFF frame]\n"
                        )
                        continue

                    section = f"## Page {page_idx + 1}\n\nImageSize: {width}x{height}\n"

                    if llm_client is not None and llm_model is not None:
                        try:
                            png_stream = _encode_frame_as_png(img)
                        except ResourceLimitExceeded:
                            raise
                        except open_errors:
                            section += "\n[Unreadable or unsupported TIFF frame]\n"
                        else:
                            with png_stream:
                                llm_description = self._get_llm_description(
                                    png_stream,
                                    _PNG_STREAM_INFO,
                                    client=llm_client,
                                    model=llm_model,
                                    prompt=llm_prompt,
                                )
                            if llm_description is not None:
                                section += (
                                    "\n### Description:\n"
                                    + llm_description.strip()
                                    + "\n"
                                )

                    page_sections.append(section)

                if page_sections:
                    if md_content:
                        md_content += "\n"
                    md_content += "\n".join(page_sections)

                return DocumentConverterResult(markdown=md_content)
        finally:
            if owned_stream is not None:
                owned_stream.close()
            file_stream.seek(cur_pos)

    def _get_llm_description(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        *,
        client,
        model,
        prompt=None,
    ) -> Union[None, str]:
        if prompt is None or prompt.strip() == "":
            prompt = "Write a detailed caption for this image."

        # Get the content type
        content_type = stream_info.mimetype
        if not content_type:
            content_type, _ = mimetypes.guess_type(
                "_dummy" + (stream_info.extension or "")
            )
        if not content_type:
            content_type = "application/octet-stream"

        # Convert to base64
        cur_pos = file_stream.tell()
        try:
            base64_image = base64.b64encode(file_stream.read()).decode("utf-8")
        except Exception as e:
            return None
        finally:
            file_stream.seek(cur_pos)

        # Prepare the data-uri
        data_uri = f"data:{content_type};base64,{base64_image}"

        # Prepare the OpenAI API request
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": data_uri,
                        },
                    },
                ],
            }
        ]

        # Call the OpenAI API
        response = client.chat.completions.create(model=model, messages=messages)
        return response.choices[0].message.content
