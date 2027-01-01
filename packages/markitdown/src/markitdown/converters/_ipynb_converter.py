from typing import BinaryIO, Any
import json

from .._base_converter import DocumentConverter, DocumentConverterResult
from .._exceptions import FileConversionException
from .._stream_info import StreamInfo

CANDIDATE_MIME_TYPE_PREFIXES = [
    "application/json",
]

ACCEPTED_FILE_EXTENSIONS = [".ipynb"]


def _iter_cells(notebook_content: dict):
    """Yield a notebook's cells, whichever nbformat version it uses.

    nbformat 4 keeps a flat ``cells`` list at the top level. nbformat 3 (IPython 3
    and Jupyter 4.0, still common in archives) nests them under
    ``worksheets[*].cells`` instead, so reading only the top level silently yielded
    nothing and the whole notebook converted to an empty document.
    """
    cells = notebook_content.get("cells")
    if cells is not None:
        yield from cells
        return

    for worksheet in notebook_content.get("worksheets", []):
        yield from worksheet.get("cells", [])


class IpynbConverter(DocumentConverter):
    """Converts Jupyter Notebook (.ipynb) files to Markdown."""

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

        for prefix in CANDIDATE_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                # Read further to see if it's a notebook
                cur_pos = file_stream.tell()
                try:
                    encoding = stream_info.charset or "utf-8"
                    notebook_content = file_stream.read().decode(encoding)
                    return (
                        "nbformat" in notebook_content
                        and "nbformat_minor" in notebook_content
                    )
                except (ValueError, LookupError):
                    return False
                finally:
                    file_stream.seek(cur_pos)

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> DocumentConverterResult:
        # Parse and convert the notebook
        encoding = stream_info.charset or "utf-8"
        notebook_content = file_stream.read().decode(encoding=encoding)

        # Editors and Windows tooling prepend a UTF-8 BOM, which json rejects
        # outright; strip it so the notebook is read as a notebook.
        notebook_content = notebook_content.lstrip("\ufeff")

        return self._convert(json.loads(notebook_content))

    def _convert(self, notebook_content: dict) -> DocumentConverterResult:
        """Helper function that converts notebook JSON content to Markdown."""
        try:
            md_output = []
            title = None

            for cell in _iter_cells(notebook_content):
                cell_type = cell.get("cell_type", "")
                # nbformat 3 stores code cell text under "input"; nbformat 4 uses
                # "source" for every cell type. Reading only "source" dropped the
                # content of every code cell in an nbformat 3 notebook.
                source = cell.get("source")
                if source is None:
                    source = cell.get("input", [])
                # Early v3 writers split lines without retaining terminators.
                # Match nbformat's v3 reader without changing v4 list semantics.
                if (
                    notebook_content.get("nbformat") == 3
                    and isinstance(source, list)
                    and source
                    and not source[0].endswith(("\n", "\r"))
                ):
                    source = "\n".join(source)
                # Both shapes are valid on disk, and the title match below
                # iterates per-line, so a plain string would iterate characters.
                if isinstance(source, str):
                    line_source = source.splitlines(keepends=True)
                else:
                    line_source = source
                cell_source = "".join(line_source)

                if cell_type == "heading":
                    # Match nbformat's v3-to-v4 heading upgrade, then apply the
                    # same Markdown title rule as a native v4 cell.
                    level = cell.get("level", 1)
                    try:
                        level = int(level)
                    except (TypeError, ValueError):
                        level = 1
                    level = max(level, 1)
                    head_text = " ".join(cell_source.splitlines())
                    cell_source = f"{'#' * level} {head_text}"
                    line_source = [cell_source]
                    cell_type = "markdown"

                if cell_type == "markdown":
                    md_output.append(cell_source)

                    # Extract the first # heading as title if not already found
                    if title is None:
                        for line in line_source:
                            if line.startswith("# "):
                                title = line.removeprefix("# ").strip()
                                break

                elif cell_type == "code":
                    # Code cells are wrapped in Markdown code blocks
                    md_output.append(f"```python\n{cell_source}\n```")
                elif cell_type == "raw":
                    md_output.append(f"```\n{cell_source}\n```")

            md_text = "\n\n".join(md_output)

            # Check for title in notebook metadata
            title = notebook_content.get("metadata", {}).get("title", title)

            return DocumentConverterResult(
                markdown=md_text,
                title=title,
            )

        except Exception as e:
            raise FileConversionException(
                f"Error converting .ipynb file: {str(e)}"
            ) from e
