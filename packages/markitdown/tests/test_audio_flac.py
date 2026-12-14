"""FLAC metadata conversion does not require speech transcription."""

import io
from unittest.mock import Mock

import pytest

import markitdown.converters._audio_converter as audio_module
from markitdown import MarkItDown, StreamInfo
from markitdown.converters import AudioConverter


@pytest.mark.parametrize(
    "info",
    [
        StreamInfo(extension=".flac"),
        StreamInfo(mimetype="audio/flac"),
        StreamInfo(mimetype="audio/x-flac"),
    ],
)
def test_flac_metadata_without_transcription(info, monkeypatch):
    metadata = {"SampleRate": 16000, "Channels": 1, "BitsPerSample": 16}
    monkeypatch.setattr(audio_module, "exiftool_metadata", Mock(return_value=metadata))
    transcription = Mock(side_effect=AssertionError("unexpected transcription"))
    monkeypatch.setattr(audio_module, "transcribe_audio", transcription)

    stream = io.BytesIO(b"fLaC")
    assert AudioConverter().accepts(stream, info)
    result = MarkItDown().convert_stream(stream, stream_info=info)
    assert "SampleRate: 16000" in result.markdown
    assert "Channels: 1" in result.markdown
    assert "BitsPerSample: 16" in result.markdown
    transcription.assert_not_called()
