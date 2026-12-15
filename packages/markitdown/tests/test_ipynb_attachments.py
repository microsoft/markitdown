import base64
import io
import json

from markitdown import MarkItDown, StreamInfo


def convert_cells(cells, **options):
    notebook = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": cells}
    stream = io.BytesIO(json.dumps(notebook).encode())
    return (
        MarkItDown(enable_plugins=False)
        .convert_stream(stream, stream_info=StreamInfo(extension=".ipynb"), **options)
        .markdown
    )


def markdown_cell(source, attachments):
    return {
        "cell_type": "markdown",
        "metadata": {},
        "source": source,
        "attachments": attachments,
    }


def test_notebook_attachment_belongs_to_its_cell():
    left = '<svg xmlns="http://www.w3.org/2000/svg"><text>左</text></svg>'
    right = '<svg xmlns="http://www.w3.org/2000/svg"><text>右</text></svg>'
    source = "![Chart](attachment:plot.svg)"
    cells = [
        markdown_cell([source], {"plot.svg": {"image/svg+xml": left}}),
        markdown_cell(source, {"plot.svg": {"image/svg+xml": [right]}}),
    ]
    assert convert_cells(cells) == source + "\n\n" + source
    expected = [
        "![Chart](data:image/svg+xml;base64,"
        + base64.b64encode(v.encode()).decode()
        + ")"
        for v in (left, right)
    ]
    assert convert_cells(cells, keep_data_uris=True) == "\n\n".join(expected)


def test_notebook_attachment_preserves_markdown_context():
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYPgPAAEDAQAIicLsAAAAAElFTkSuQmCC"
    dest = f"data:image/png;base64,{png}"
    source = (
        "Example ![draft](\n> attachment:plot.png)\n\n"
        '> ![report](\n>   attachment:plot.png\n>   "Monthly")\n\n'
        "![preview][plot] and [download][plot].\n\n"
        "`![literal][plot]` and $x + ![formula][plot]$.\n\n"
        '[plot]: attachment:plot.png "Monthly"'
    )
    cell = markdown_cell(
        source, {"plot.png": {"image/png": [png[:24] + "\n", png[24:]]}}
    )
    expected = source.replace(">   attachment:plot.png", ">   " + dest).replace(
        "![preview][plot]", f'![preview]({dest} "Monthly")'
    )
    assert convert_cells([cell], keep_data_uris=True) == expected


def test_notebook_attachment_keeps_missing_and_unsupported_images():
    source = "![Report](attachment:missing.png)\n\n![Table](attachment:values.csv)"
    cell = markdown_cell(source, {"values.csv": {"text/csv": "a,b\n1,2"}})
    assert convert_cells([cell], keep_data_uris=True) == source


def test_reference_title_preserves_a_table_cell():
    source = '| Month | Figure |\n|---|---|\n| Aug | ![Chart][plot] |\n\n[plot]: attachment:plot.gif "Actual | forecast\n2026"'
    gif = "R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
    cell = markdown_cell(source, {"plot.gif": {"image/gif": gif}})
    assert convert_cells([cell], keep_data_uris=True) == source.replace(
        "![Chart][plot]",
        f'![Chart](data:image/gif;base64,{gif} "Actual &#124; forecast&#10;2026")',
    )
