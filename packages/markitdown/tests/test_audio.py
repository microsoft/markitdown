"""Audio conversion and format detection for transcription."""

import io
from typing import Optional
from unittest.mock import MagicMock

import pytest

import markitdown.converters._audio_converter as audio_module
from markitdown import MarkItDown, StreamInfo
from markitdown.converters import AudioConverter


@pytest.mark.parametrize(
    ("extension", "expected_format"),
    [
        (".wav", "wav"),
        (".WAV", "wav"),
        (".Wav", "wav"),
        (".mp3", "mp3"),
        (".MP3", "mp3"),
        (".m4a", "mp4"),
        (".M4A", "mp4"),
        (".mp4", "mp4"),
        (".MP4", "mp4"),
    ],
)
def test_audio_converter_detects_format_case_insensitive_extension(
    extension: str,
    expected_format: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_module, "exiftool_metadata", MagicMock(return_value={}))
    transcribe = MagicMock(return_value="hello world")
    monkeypatch.setattr(audio_module, "transcribe_audio", transcribe)

    converter = AudioConverter()
    stream = io.BytesIO(b"fake audio bytes")
    stream_info = StreamInfo(extension=extension)

    assert converter.accepts(stream, stream_info)
    result = converter.convert(stream, stream_info, language="en-US")

    transcribe.assert_called_once_with(
        stream, audio_format=expected_format, language="en-US"
    )
    assert "### Audio Transcript:\nhello world" in result.markdown


@pytest.mark.parametrize(
    ("mimetype", "expected_format"),
    [
        ("audio/x-wav", "wav"),
        ("AUDIO/X-WAV", "wav"),
        ("audio/x-wav; charset=binary", "wav"),
        ("audio/mpeg", "mp3"),
        ("AUDIO/MPEG", "mp3"),
        ("audio/mpeg; charset=binary", "mp3"),
        ("video/mp4", "mp4"),
        ("VIDEO/MP4", "mp4"),
        ('video/mp4; codecs="mp4a.40.2"', "mp4"),
    ],
)
def test_audio_converter_detects_format_from_mimetype_prefix_and_case(
    mimetype: str,
    expected_format: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_module, "exiftool_metadata", MagicMock(return_value={}))
    transcribe = MagicMock(return_value="transcribed text")
    monkeypatch.setattr(audio_module, "transcribe_audio", transcribe)

    converter = AudioConverter()
    stream = io.BytesIO(b"fake audio bytes")
    stream_info = StreamInfo(mimetype=mimetype)

    assert converter.accepts(stream, stream_info)
    result = converter.convert(stream, stream_info)

    transcribe.assert_called_once_with(
        stream, audio_format=expected_format, language="en-US"
    )
    assert "### Audio Transcript:\ntranscribed text" in result.markdown


@pytest.mark.parametrize(
    ("stream_info", "expected_format"),
    [
        (StreamInfo(extension=".WAV"), "wav"),
        (StreamInfo(extension=".M4A"), "mp4"),
        (StreamInfo(mimetype="audio/mpeg; charset=binary"), "mp3"),
    ],
)
def test_markitdown_dispatches_and_transcribes_uppercase_or_parameterized_audio(
    stream_info: StreamInfo,
    expected_format: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_module, "exiftool_metadata", MagicMock(return_value={}))
    transcribe = MagicMock(return_value="dispatched transcript")
    monkeypatch.setattr(audio_module, "transcribe_audio", transcribe)

    result = MarkItDown().convert_stream(
        io.BytesIO(b"fake audio bytes"), stream_info=stream_info
    )

    assert transcribe.call_count == 1
    assert transcribe.call_args.kwargs["audio_format"] == expected_format
    assert "### Audio Transcript:\ndispatched transcript" in result.markdown


@pytest.mark.parametrize(
    ("extension", "mimetype"),
    [
        (".ogg", "audio/ogg"),
        (None, None),
    ],
)
def test_audio_converter_skips_transcription_for_unknown_format(
    extension: Optional[str],
    mimetype: Optional[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_module, "exiftool_metadata", MagicMock(return_value={}))
    transcribe = MagicMock(return_value="should not run")
    monkeypatch.setattr(audio_module, "transcribe_audio", transcribe)

    result = AudioConverter().convert(
        io.BytesIO(b"fake audio bytes"),
        StreamInfo(extension=extension, mimetype=mimetype),
    )

    transcribe.assert_not_called()
    assert result.markdown == ""
