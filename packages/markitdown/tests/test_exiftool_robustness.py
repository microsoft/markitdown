"""Regression tests for ExifTool version suffixes and empty metadata output."""

import io
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from markitdown.converters._exiftool import _parse_version, exiftool_metadata


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        ("12.24", (12, 24)),
        ("12.76+dfsg-1", (12, 76)),
        ("13.00-beta", (13, 0)),
        ("12.24.1", (12, 24, 1)),
    ],
)
def test_parse_version_accepts_suffixed_components(reported, expected):
    """Distribution and pre-release suffixes must not break version checks."""
    assert _parse_version(reported) == expected


def test_parse_version_rejects_a_string_without_numbers():
    with pytest.raises(ValueError, match="Invalid ExifTool version"):
        _parse_version("not-a-version")


def test_exiftool_metadata_accepts_suffixed_version():
    """A patched ExifTool build must still be usable for metadata extraction."""

    def fake_run(args, **kwargs):
        if "-ver" in args:
            return SimpleNamespace(stdout="12.76+dfsg-1\n")
        return SimpleNamespace(stdout=b'[{"Title": "Example"}]\n')

    stream = io.BytesIO(b"fake image")
    with patch(
        "markitdown.converters._exiftool.subprocess.run", side_effect=fake_run
    ):
        metadata = exiftool_metadata(stream, exiftool_path="/usr/bin/exiftool")

    assert metadata == {"Title": "Example"}


def test_exiftool_metadata_with_no_metadata_returns_empty_dict():
    """ExifTool emits [] for files without metadata; that is not an error."""

    def fake_run(args, **kwargs):
        if "-ver" in args:
            return SimpleNamespace(stdout="12.24\n")
        return SimpleNamespace(stdout=b"[]\n")

    stream = io.BytesIO(b"0123456789")
    stream.seek(4)
    with patch(
        "markitdown.converters._exiftool.subprocess.run", side_effect=fake_run
    ):
        metadata = exiftool_metadata(stream, exiftool_path="/usr/bin/exiftool")

    assert metadata == {}
    assert stream.tell() == 4
