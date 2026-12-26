"""Image and mock-client fixtures shared by OCR service and converter tests."""

import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, UnidentifiedImageError


def _png():
    output = io.BytesIO()
    with Image.new("RGB", (10, 10), "red") as image:
        image.save(output, format="PNG")
    return output.getvalue()


def _client():
    client = Mock()
    client.chat.completions.create.return_value.choices = [
        SimpleNamespace(message=SimpleNamespace(content="recognized"))
    ]
    return client


@pytest.fixture
def unsupported_raster(monkeypatch):
    payload = _png()
    Image.init()
    # A real raster with no available decoder, like an unsupported HEIF image.
    # Exercise Pillow's actual identification failure without mocking Image.open.
    monkeypatch.setattr(Image, "ID", [name for name in Image.ID if name != "PNG"])
    with pytest.raises(UnidentifiedImageError):
        Image.open(io.BytesIO(payload))
    return payload
