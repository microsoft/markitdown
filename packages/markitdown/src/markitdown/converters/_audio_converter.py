from os.path import splitext
from typing import Any, BinaryIO

from ._exiftool import exiftool_metadata
from ._transcribe_audio import transcribe_audio
from ._video_ocr import extract_video_text
from .._base_converter import DocumentConverter, DocumentConverterResult
from .._stream_info import StreamInfo
from .._exceptions import MissingDependencyException

ACCEPTED_MIME_TYPE_PREFIXES = [
    "audio/x-wav",
    "audio/mpeg",
    "video/mp4",
]

ACCEPTED_FILE_EXTENSIONS = [
    ".wav",
    ".mp3",
    ".m4a",
    ".mp4",
]


class AudioConverter(DocumentConverter):
    """
    Converts audio files to markdown via extraction of metadata (if `exiftool` is installed), and speech transcription (if `speech_recognition` is installed).
    Adds timestamped on-screen text for MP4 video when local OCR tools are available.
    """

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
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
        md_content = ""
        extension = (stream_info.extension or "").lower()
        mimetype = (stream_info.mimetype or "").lower()

        # Add metadata
        metadata = exiftool_metadata(
            file_stream, exiftool_path=kwargs.get("exiftool_path")
        )
        if metadata:
            for f in [
                "Title",
                "Artist",
                "Author",
                "Band",
                "Album",
                "Genre",
                "Track",
                "DateTimeOriginal",
                "CreateDate",
                # "Duration", -- Wrong values when read from memory
                "NumChannels",
                "SampleRate",
                "AvgBytesPerSec",
                "BitsPerSample",
            ]:
                if f in metadata:
                    md_content += f"{f}: {metadata[f]}\n"

        # Figure out the audio format for transcription
        if extension == ".wav" or mimetype == "audio/x-wav":
            audio_format = "wav"
        elif extension == ".mp3" or mimetype == "audio/mpeg":
            audio_format = "mp3"
        elif extension in [".mp4", ".m4a"] or mimetype == "video/mp4":
            audio_format = "mp4"
        else:
            audio_format = None

        has_audio = audio_format is not None
        video_text = ""
        filename_extension = splitext(stream_info.filename or "")[1].lower()
        if (
            extension == ".mp4"
            and audio_format == "mp4"
            and filename_extension in ("", ".mp4")
        ):
            try:
                video_result = extract_video_text(file_stream)
            except OSError:
                # Temporary storage is optional for conversion of the audio track.
                video_result = None
            if video_result is not None:
                has_audio, video_text = video_result

        # Figure out the audio language for transcription, default to "en-US"
        language = kwargs.get("language", "en-US")

        # Transcribe
        if has_audio and audio_format:
            try:
                transcript = transcribe_audio(
                    file_stream, audio_format=audio_format, language=language
                )
                if transcript:
                    md_content += "\n\n### Audio Transcript:\n" + transcript
            except MissingDependencyException:
                pass
            except Exception:
                # A speech service or audio decoder failure should preserve the OCR output.
                if not video_text:
                    raise
                md_content += "\n\n### Audio Transcript:\nAudio transcription failed."

        if video_text:
            md_content += "\n\n### On-screen text\n\n" + video_text

        # Return the result
        return DocumentConverterResult(markdown=md_content.strip())
