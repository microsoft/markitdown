import io
import json

from markitdown import MarkItDown


def test_ipynb_markdown_cell_string_source_title():
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {},
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {},
                "source": "# String Source Title\n\nIntroductory text.",
            }
        ],
    }
    stream = io.BytesIO(json.dumps(notebook).encode("utf-8"))
    result = MarkItDown().convert_stream(stream, file_extension=".ipynb")

    assert result.title == "String Source Title"
    assert "# String Source Title" in result.markdown
