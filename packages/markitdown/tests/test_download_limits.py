"""Timeouts and size limits for HTTP(S) fetches."""

import io
from typing import Any, Dict, Iterator, Optional

import pytest
import requests

from markitdown import MarkItDown, ResourceLimitExceeded


class _Body(io.BytesIO):
    """A response body that records how much of it was consumed."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.consumed = 0

    def read(self, size: Optional[int] = -1) -> bytes:
        chunk = super().read(size)
        self.consumed += len(chunk)
        return chunk


def _response(
    data: bytes, content_length: Optional[str] = None
) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.url = "https://example.test/file.txt"
    response.headers["content-type"] = "text/plain; charset=utf-8"
    if content_length is not None:
        response.headers["content-length"] = content_length
    response.raw = _Body(data)
    return response


class _Session:
    def __init__(self, response: requests.Response) -> None:
        self.response = response
        self.calls: list[Dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        self.calls.append(kwargs)
        return self.response


def test_default_request_timeout_is_applied() -> None:
    session = _Session(_response(b"hello"))
    result = MarkItDown(requests_session=session).convert("https://example.test/a.txt")

    assert result.markdown == "hello"
    assert session.calls[0]["timeout"] == (10.0, 60.0)


@pytest.mark.parametrize("timeout", [5, (1.0, 2.0), None])
def test_request_timeout_is_configurable(timeout: Any) -> None:
    session = _Session(_response(b"hello"))
    MarkItDown(requests_session=session, request_timeout=timeout).convert(
        "https://example.test/a.txt"
    )

    assert session.calls[0]["timeout"] == timeout


def test_declared_content_length_over_limit_is_rejected_unread() -> None:
    response = _response(b"x" * 100, content_length="100")
    markitdown = MarkItDown(
        requests_session=_Session(response), max_download_bytes=99
    )

    with pytest.raises(ResourceLimitExceeded, match="Download size limit"):
        markitdown.convert("https://example.test/a.txt")
    assert response.raw.consumed == 0


def test_streamed_body_over_limit_is_stopped_without_content_length() -> None:
    response = _response(b"x" * 1_000_000)
    markitdown = MarkItDown(
        requests_session=_Session(response), max_download_bytes=70_000
    )

    with pytest.raises(ResourceLimitExceeded, match="Download size limit"):
        markitdown.convert("https://example.test/a.txt")
    # Stops after the first chunk past the limit, not after the whole body.
    assert response.raw.consumed <= 2 * 65536


def test_lying_content_length_cannot_bypass_the_limit() -> None:
    response = _response(b"x" * 200_000, content_length="10")
    markitdown = MarkItDown(
        requests_session=_Session(response), max_download_bytes=100_000
    )

    with pytest.raises(ResourceLimitExceeded):
        markitdown.convert("https://example.test/a.txt")


def test_body_at_the_limit_is_accepted() -> None:
    markitdown = MarkItDown(
        requests_session=_Session(_response(b"x" * 1000, content_length="1000")),
        max_download_bytes=1000,
    )

    assert markitdown.convert("https://example.test/a.txt").markdown == "x" * 1000


def test_download_limit_can_be_disabled() -> None:
    markitdown = MarkItDown(
        requests_session=_Session(_response(b"x" * 300_000)), max_download_bytes=None
    )

    assert len(markitdown.convert("https://example.test/a.txt").markdown) == 300_000


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "10"])
def test_invalid_download_limit_is_rejected(value: Any) -> None:
    with pytest.raises(ValueError, match="max_download_bytes"):
        MarkItDown(max_download_bytes=value)
