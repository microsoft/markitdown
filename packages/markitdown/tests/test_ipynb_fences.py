"""Markdown fence safety for notebook source cells."""

import io
import json

import pytest

from markitdown import StreamInfo
from markitdown.converters import IpynbConverter


@pytest.mark.parametrize(("cell_type", "language"), [("code", "python"), ("raw", "")])
@pytest.mark.parametrize(
    ("source", "expected_fence"),
    [
        (["ordinary = 42"], "```"),
        (["example = '''\n", "```markdown\n", "sample\n", "```\n", "'''"], "````"),
        (["first\n", "  `````\n", "last"], "``````"),
    ],
)
def test_notebook_source_stays_inside_its_outer_fence(
    cell_type, language, source, expected_fence
):
    notebook = {"cells": [{"cell_type": cell_type, "source": source}]}
    stream = io.BytesIO(json.dumps(notebook).encode("utf-8"))

    result = IpynbConverter().convert(stream, StreamInfo(extension=".ipynb"))

    assert result.markdown == (
        f"{expected_fence}{language}\n{''.join(source)}\n{expected_fence}"
    )
