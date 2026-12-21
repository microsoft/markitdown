import io
import socket
import threading
import time
import wave

import pytest

sr = pytest.importorskip("speech_recognition")

from markitdown.converters._transcribe_audio import (  # noqa: E402
    TRANSCRIPTION_TIMEOUT,
    transcribe_audio,
)


def _silent_wav() -> io.BytesIO:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)
    buf.seek(0)
    return buf


def test_recognizer_is_given_a_timeout(monkeypatch):
    seen = {}

    def fake_recognize_google(self, audio, **kwargs):
        seen["timeout"] = self.operation_timeout
        return "hello"

    monkeypatch.setattr(sr.Recognizer, "recognize_google", fake_recognize_google)

    assert transcribe_audio(_silent_wav()) == "hello"
    assert seen["timeout"] == TRANSCRIPTION_TIMEOUT

    assert transcribe_audio(_silent_wav(), timeout=5) == "hello"
    assert seen["timeout"] == 5


def test_stalled_service_raises_instead_of_hanging(monkeypatch):
    # A server that accepts the connection and never answers.
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    held = []

    def accept():
        try:
            conn, _ = server.accept()
            held.append(conn)
        except OSError:
            pass

    threading.Thread(target=accept, daemon=True).start()

    original = sr.Recognizer.recognize_google

    def to_local_server(self, audio, **kwargs):
        kwargs["endpoint"] = f"http://127.0.0.1:{port}/recognize"
        return original(self, audio, **kwargs)

    monkeypatch.setattr(sr.Recognizer, "recognize_google", to_local_server)

    started = time.monotonic()
    try:
        with pytest.raises((sr.RequestError, TimeoutError, socket.timeout)):
            transcribe_audio(_silent_wav(), timeout=0.5)
    finally:
        for conn in held:
            conn.close()
        server.close()
    assert time.monotonic() - started < 10
