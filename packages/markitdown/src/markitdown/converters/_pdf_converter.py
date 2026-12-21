import sys
import io
import re
from typing import BinaryIO, Any

from .._base_converter import DocumentConverter, DocumentConverterResult
from .._stream_info import StreamInfo
from .._exceptions import (
    MissingDependencyException,
    MISSING_DEPENDENCY_MESSAGE,
    ResourceLimitExceeded,
)
from .._pdf_limits import (
    pdf_context,
    pdf_budget,
    read_pdf,
    has_zip_header,
    PdfTextParts,
)

# Pattern for MasterFormat-style partial numbering (e.g., ".1", ".2", ".10")
PARTIAL_NUMBERING_PATTERN = re.compile(r"^\.\d+$")


def _merge_partial_numbering_lines(text: str) -> str:
    """
    Post-process extracted text to merge MasterFormat-style partial numbering
    with the following text line.

    MasterFormat documents use partial numbering like:
        .1  The intent of this Request for Proposal...
        .2  Available information relative to...

    Some PDF extractors split these into separate lines:
        .1
        The intent of this Request for Proposal...

    This function merges them back together.
    """
    lines = text.split("\n")
    result_lines: list[str] = []
    i = 0

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # Check if this line is ONLY a partial numbering
        if PARTIAL_NUMBERING_PATTERN.match(stripped):
            # Look for the next non-empty line to merge with
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1

            if j < len(lines):
                # Merge the partial numbering with the next line
                next_line = lines[j].strip()
                result_lines.append(f"{stripped} {next_line}")
                i = j + 1  # Skip past the merged line
            else:
                # No next line to merge with, keep as is
                result_lines.append(line)
                i += 1
        else:
            result_lines.append(line)
            i += 1

    return "\n".join(result_lines)


# Load dependencies
_dependency_exc_info = None
try:
    import pdfminer
    import pdfminer.high_level
    import pdfplumber
    from ..converter_utils._pdf import open_pdf, extract_text
except ImportError:
    _dependency_exc_info = sys.exc_info()


ACCEPTED_MIME_TYPE_PREFIXES = [
    "application/pdf",
    "application/x-pdf",
]

ACCEPTED_FILE_EXTENSIONS = [".pdf"]


def _to_markdown_table(table: list[list[str]], include_separator: bool = True) -> str:
    """Convert a 2D list (rows/columns) into a nicely aligned Markdown table.

    Args:
        table: 2D list of cell values
        include_separator: If True, include header separator row (standard markdown).
                          If False, output simple pipe-separated rows.
    """
    if not table:
        return ""

    # Normalize None → ""
    table = [[cell if cell is not None else "" for cell in row] for row in table]

    # Filter out empty rows
    table = [row for row in table if any(cell.strip() for cell in row)]

    if not table:
        return ""

    # Column widths
    col_widths = [max(len(str(cell)) for cell in col) for col in zip(*table)]

    def fmt_row(row: list[str]) -> str:
        return (
            "|"
            + "|".join(str(cell).ljust(width) for cell, width in zip(row, col_widths))
            + "|"
        )

    if include_separator:
        header, *rows = table
        md = [fmt_row(header)]
        md.append("|" + "|".join("-" * w for w in col_widths) + "|")
        for row in rows:
            md.append(fmt_row(row))
    else:
        md = [fmt_row(row) for row in table]

    return "\n".join(md)


def _normalize_cell_text(cell: str | None) -> str:
    """Collapse multi-line cell text into a single Markdown-safe line."""
    if not cell:
        return ""
    text = " ".join(part.strip() for part in cell.splitlines() if part.strip())
    return text.replace("|", "\\|")


def _format_aligned_markdown_table(
    table_data: list[list[str]], result_lines: PdfTextParts
) -> None:
    """Append a padded Markdown pipe table to ``result_lines`` within the PDF budget."""
    if not table_data:
        return
    num_cols = len(table_data[0])
    if num_cols == 0:
        return

    col_widths = [max(len(row[col]) for row in table_data) for col in range(num_cols)]
    col_widths = [max(w, 3) for w in col_widths]

    # Check padded table expansion before allocating its rows.
    row_size = sum(col_widths) + 3 * num_cols + 1
    result_lines.check_addition(row_size * (len(table_data) + 1) + len(table_data))

    header = table_data[0]
    result_lines.append(
        "| "
        + " | ".join(cell.ljust(col_widths[i]) for i, cell in enumerate(header))
        + " |"
    )
    result_lines.append(
        "| " + " | ".join("-" * col_widths[i] for i in range(num_cols)) + " |"
    )
    for row in table_data[1:]:
        result_lines.append(
            "| "
            + " | ".join(cell.ljust(col_widths[i]) for i, cell in enumerate(row))
            + " |"
        )


def _is_valid_bordered_table(table: Any, raw_rows: list[list[str | None]]) -> bool:
    """Filter out decorative page frames and degenerate 1-column boxes."""
    if len(raw_rows) < 2:
        return False
    num_cols = len(raw_rows[0]) if raw_rows[0] else 0
    if num_cols < 2 or any(len(row) != num_cols for row in raw_rows):
        return False

    multi_cell_rows = 0
    for row in raw_rows:
        non_empty = 0
        for cell in row:
            if cell is not None:
                if cell.count("\n") > 5:
                    return False
                if cell.strip():
                    non_empty += 1
        if non_empty >= 2:
            multi_cell_rows += 1

    return multi_cell_rows >= 2 and multi_cell_rows * 2 >= len(raw_rows)


def _resolve_bordered_table(
    table: Any, raw_rows: list[list[str | None]]
) -> list[list[str]]:
    """Resolve spanned cells via cell geometry and flatten multi-row headers."""
    num_rows = len(raw_rows)
    num_cols = len(raw_rows[0])
    texts = [[_normalize_cell_text(cell) for cell in row] for row in raw_rows]

    # Map every grid slot (r, c) to its owning cell (owner_r, owner_c) using cell bboxes.
    owners: list[list[tuple[int, int]]] = [
        [(r, c) for c in range(num_cols)] for r in range(num_rows)
    ]
    rows_obj = getattr(table, "rows", None)
    cols_obj = getattr(table, "columns", None)
    if (
        rows_obj
        and cols_obj
        and len(rows_obj) == num_rows
        and len(cols_obj) == num_cols
    ):
        row_mids = [(row.bbox[1] + row.bbox[3]) / 2.0 for row in rows_obj]
        col_mids = [(col.bbox[0] + col.bbox[2]) / 2.0 for col in cols_obj]
        eps = 1.0
        for r in range(num_rows):
            row_cells = rows_obj[r].cells
            if len(row_cells) != num_cols:
                continue
            for c in range(num_cols):
                box = row_cells[c]
                if box is None:
                    continue
                bx0, btop, bx1, bbot = box
                for rr in range(r, num_rows):
                    if not (btop - eps <= row_mids[rr] <= bbot + eps):
                        continue
                    for cc in range(c, num_cols):
                        if bx0 - eps <= col_mids[cc] <= bx1 + eps:
                            owners[rr][cc] = (r, c)

    # Detect multi-row headers where a spanned parent header subdivides into child columns.
    header_rows = 1
    while header_rows < num_rows - 1:
        parent_row = header_rows - 1
        span_groups: dict[tuple[int, int], list[int]] = {}
        for c in range(num_cols):
            span_groups.setdefault(owners[parent_row][c], []).append(c)

        subdivided = False
        for cols in span_groups.values():
            if len(cols) < 2:
                continue
            child_owners = {owners[header_rows][c] for c in cols}
            if len(child_owners) >= 2 and any(
                texts[orow][ocol] for orow, ocol in child_owners
            ):
                subdivided = True
                break

        if subdivided:
            header_rows += 1
        else:
            break

    # Flatten header rows 0..header_rows-1 per column without repeating identical values.
    header: list[str] = []
    for c in range(num_cols):
        parts: list[str] = []
        seen_owners: set[tuple[int, int]] = set()
        for r in range(header_rows):
            owner = owners[r][c]
            if owner in seen_owners:
                continue
            seen_owners.add(owner)
            val = texts[owner[0]][owner[1]]
            if val and (not parts or parts[-1] != val):
                parts.append(val)
        header.append(" / ".join(parts))

    # Build body rows with spanned values propagated to every covered grid slot.
    resolved: list[list[str]] = [header]
    for r in range(header_rows, num_rows):
        row_values = [texts[owners[r][c][0]][owners[r][c][1]] for c in range(num_cols)]
        if any(cell.strip() for cell in row_values):
            resolved.append(row_values)

    return resolved


def _extract_bordered_tables_content(page: Any) -> str | None:
    """Extract pages containing explicit bordered tables via pdfplumber geometry.

    Preserves spanned headers/cells, wrapped multi-line cell text, separate tables
    on the same page, and surrounding non-table text in reading order.
    """
    if not hasattr(page, "find_tables"):
        return None

    found_tables = page.find_tables()
    if not isinstance(found_tables, (list, tuple)) or not found_tables:
        return None

    valid_tables: list[tuple[Any, list[list[str]]]] = []
    for table in found_tables:
        raw_rows = table.extract()
        if not raw_rows or not _is_valid_bordered_table(table, raw_rows):
            continue
        resolved = _resolve_bordered_table(table, raw_rows)
        if len(resolved) >= 2:
            valid_tables.append((table, resolved))

    if not valid_tables:
        return None

    valid_tables.sort(key=lambda item: (item[0].bbox[1], item[0].bbox[0]))

    result_lines = PdfTextParts(separator="\n")
    page_height = float(getattr(page, "height", 0) or 0)
    page_width = float(getattr(page, "width", 0) or 0)
    cursor_y = 0.0
    prev_was_table = False

    def append_non_table_band(top_y: float, bottom_y: float) -> bool:
        if bottom_y - top_y <= 2.0 or page_width <= 0 or page_height <= 0:
            return False
        clamped_top = max(0.0, top_y)
        clamped_bottom = min(page_height, bottom_y)
        if clamped_bottom - clamped_top <= 2.0:
            return False
        cropped = page.crop((0.0, clamped_top, page_width, clamped_bottom))
        band_text = _extract_form_content_from_words(
            cropped, _check_bordered_tables=False
        )
        if band_text is None:
            raw_text = cropped.extract_text()
            band_text = raw_text.strip() if raw_text else ""
        if band_text and band_text.strip():
            result_lines.append(band_text.strip())
            return True
        return False

    for table, resolved in valid_tables:
        t_top = float(table.bbox[1])
        t_bottom = float(table.bbox[3])
        had_prose = append_non_table_band(cursor_y, t_top)
        if prev_was_table and not had_prose:
            # Separate adjacent tables with a blank line so Markdown parsers don't merge them.
            result_lines.append("")
        _format_aligned_markdown_table(resolved, result_lines)
        cursor_y = max(cursor_y, t_bottom)
        prev_was_table = True

    append_non_table_band(cursor_y, page_height)
    return result_lines.join()


def _extract_form_content_from_words(
    page: Any, *, _check_bordered_tables: bool = True
) -> str | None:
    """
    Extract form-style content from a PDF page by analyzing word positions.
    This handles borderless forms/tables where words are aligned in columns.

    Returns markdown with proper table formatting:
    - Tables have pipe-separated columns with header separator rows
    - Non-table content is rendered as plain text

    Returns None if the page doesn't appear to be a form-style document,
    indicating that pdfminer should be used instead for better text spacing.
    """
    if _check_bordered_tables:
        bordered = _extract_bordered_tables_content(page)
        if bordered is not None:
            return bordered

    words = page.extract_words(keep_blank_chars=True, x_tolerance=3, y_tolerance=3)
    if not words:
        return None

    # Group words by their Y position (rows)
    y_tolerance = 5
    rows_by_y: dict[float, list[dict]] = {}
    for word in words:
        y_key = round(word["top"] / y_tolerance) * y_tolerance
        if y_key not in rows_by_y:
            rows_by_y[y_key] = []
        rows_by_y[y_key].append(word)

    # Sort rows by Y position
    sorted_y_keys = sorted(rows_by_y.keys())
    page_width = page.width if hasattr(page, "width") else 612

    # First pass: analyze each row
    row_info: list[dict] = []
    for y_key in sorted_y_keys:
        row_words = sorted(rows_by_y[y_key], key=lambda w: w["x0"])
        if not row_words:
            continue

        first_x0 = row_words[0]["x0"]
        last_x1 = row_words[-1]["x1"]
        line_width = last_x1 - first_x0
        combined_text = " ".join(w["text"] for w in row_words)

        # Count distinct x-position groups (columns)
        x_positions = [w["x0"] for w in row_words]
        x_groups: list[float] = []
        for x in sorted(x_positions):
            if not x_groups or x - x_groups[-1] > 50:
                x_groups.append(x)

        # Determine row type
        is_paragraph = line_width > page_width * 0.55 and len(combined_text) > 60

        # Check for MasterFormat-style partial numbering (e.g., ".1", ".2")
        # These should be treated as list items, not table rows
        has_partial_numbering = False
        if row_words:
            first_word = row_words[0]["text"].strip()
            if PARTIAL_NUMBERING_PATTERN.match(first_word):
                has_partial_numbering = True

        row_info.append(
            {
                "y_key": y_key,
                "words": row_words,
                "text": combined_text,
                "x_groups": x_groups,
                "is_paragraph": is_paragraph,
                "num_columns": len(x_groups),
                "has_partial_numbering": has_partial_numbering,
            }
        )

    # Collect ALL x-positions from rows with 3+ columns (table-like rows)
    # This gives us the global column structure
    all_table_x_positions: list[float] = []
    for info in row_info:
        if info["num_columns"] >= 3 and not info["is_paragraph"]:
            all_table_x_positions.extend(info["x_groups"])

    if not all_table_x_positions:
        return None

    # Compute adaptive column clustering tolerance based on gap analysis
    all_table_x_positions.sort()

    # Calculate gaps between consecutive x-positions
    gaps = []
    for i in range(len(all_table_x_positions) - 1):
        gap = all_table_x_positions[i + 1] - all_table_x_positions[i]
        if gap > 5:  # Only significant gaps
            gaps.append(gap)

    # Determine optimal tolerance using statistical analysis
    if gaps and len(gaps) >= 3:
        # Use 70th percentile of gaps as threshold (balances precision/recall)
        sorted_gaps = sorted(gaps)
        percentile_70_idx = int(len(sorted_gaps) * 0.70)
        adaptive_tolerance = sorted_gaps[percentile_70_idx]

        # Clamp tolerance to reasonable range [25, 50]
        adaptive_tolerance = max(25, min(50, adaptive_tolerance))
    else:
        # Fallback to conservative value
        adaptive_tolerance = 35

    # Compute global column boundaries using adaptive tolerance
    global_columns: list[float] = []
    for x in all_table_x_positions:
        if not global_columns or x - global_columns[-1] > adaptive_tolerance:
            global_columns.append(x)

    # Adaptive max column check based on page characteristics
    # Calculate average column width
    if len(global_columns) > 1:
        content_width = global_columns[-1] - global_columns[0]
        avg_col_width = content_width / len(global_columns)

        # Forms with very narrow columns (< 30px) are likely dense text
        if avg_col_width < 30:
            return None

        # Compute adaptive max based on columns per inch
        # Typical forms have 3-8 columns per inch
        columns_per_inch = len(global_columns) / (content_width / 72)

        # If density is too high (> 10 cols/inch), likely not a form
        if columns_per_inch > 10:
            return None

        # Adaptive max: allow more columns for wider pages
        # Standard letter is 612pt wide, so scale accordingly
        adaptive_max_columns = int(20 * (page_width / 612))
        adaptive_max_columns = max(15, adaptive_max_columns)  # At least 15

        if len(global_columns) > adaptive_max_columns:
            return None
    else:
        # Single column, not a form
        return None

    # Now classify each row as table row or not
    # A row is a table row if it has words that align with 2+ of the global columns
    for info in row_info:
        if info["is_paragraph"]:
            info["is_table_row"] = False
            continue

        # Rows with partial numbering (e.g., ".1", ".2") are list items, not table rows
        if info["has_partial_numbering"]:
            info["is_table_row"] = False
            continue

        # Count how many global columns this row's words align with
        aligned_columns: set[int] = set()
        for word in info["words"]:
            word_x = word["x0"]
            for col_idx, col_x in enumerate(global_columns):
                if abs(word_x - col_x) < 40:
                    aligned_columns.add(col_idx)
                    break

        # If row uses 2+ of the established columns, it's a table row
        info["is_table_row"] = len(aligned_columns) >= 2

    # Find table regions (consecutive table rows)
    table_regions: list[tuple[int, int]] = []  # (start_idx, end_idx)
    i = 0
    while i < len(row_info):
        if row_info[i]["is_table_row"]:
            start_idx = i
            while i < len(row_info) and row_info[i]["is_table_row"]:
                i += 1
            end_idx = i
            table_regions.append((start_idx, end_idx))
        else:
            i += 1

    # Check if enough rows are table rows (at least 20%)
    total_table_rows = sum(end - start for start, end in table_regions)
    if len(row_info) > 0 and total_table_rows / len(row_info) < 0.2:
        return None

    # Build output - collect table data first, then format with proper column widths
    result_lines = PdfTextParts(separator="\n")
    num_cols = len(global_columns)

    # Helper function to extract cells from a row
    def extract_cells(info: dict) -> list[str]:
        cells: list[str] = ["" for _ in range(num_cols)]
        for word in info["words"]:
            word_x = word["x0"]
            # Find the correct column using boundary ranges
            assigned_col = num_cols - 1  # Default to last column
            for col_idx in range(num_cols - 1):
                col_end = global_columns[col_idx + 1]
                if word_x < col_end - 20:
                    assigned_col = col_idx
                    break
            if cells[assigned_col]:
                cells[assigned_col] += " " + word["text"]
            else:
                cells[assigned_col] = word["text"]
        return cells

    # Process rows, collecting table data for proper formatting
    idx = 0
    while idx < len(row_info):
        info = row_info[idx]

        # Check if this row starts a table region
        table_region = None
        for start, end in table_regions:
            if idx == start:
                table_region = (start, end)
                break

        if table_region:
            start, end = table_region
            # Each column needs at least three characters plus spacing/pipes.
            # Include the separator row and newlines before allocating cells.
            row_count = end - start
            minimum_size = (6 * num_cols + 1) * (row_count + 1) + row_count
            result_lines.check_addition(minimum_size)

            # Collect all rows in this table
            table_data: list[list[str]] = []
            for table_idx in range(start, end):
                cells = extract_cells(row_info[table_idx])
                table_data.append(cells)

            # Calculate column widths for this table
            if table_data:
                col_widths = [
                    max(len(row[col]) for row in table_data) for col in range(num_cols)
                ]
                # Ensure minimum width of 3 for separator dashes
                col_widths = [max(w, 3) for w in col_widths]

                # Check padded table expansion before allocating its rows.
                row_size = sum(col_widths) + 3 * num_cols + 1
                result_lines.check_addition(
                    row_size * (len(table_data) + 1) + len(table_data)
                )

                # Format header row
                header = table_data[0]
                header_str = (
                    "| "
                    + " | ".join(
                        cell.ljust(col_widths[i]) for i, cell in enumerate(header)
                    )
                    + " |"
                )
                result_lines.append(header_str)

                # Format separator row
                separator = (
                    "| "
                    + " | ".join("-" * col_widths[i] for i in range(num_cols))
                    + " |"
                )
                result_lines.append(separator)

                # Format data rows
                for row in table_data[1:]:
                    row_str = (
                        "| "
                        + " | ".join(
                            cell.ljust(col_widths[i]) for i, cell in enumerate(row)
                        )
                        + " |"
                    )
                    result_lines.append(row_str)

            idx = end  # Skip to end of table region
        else:
            # Check if we're inside a table region (not at start)
            in_table = False
            for start, end in table_regions:
                if start < idx < end:
                    in_table = True
                    break

            if not in_table:
                # Non-table content
                result_lines.append(info["text"])
            idx += 1

    return result_lines.join()


def _extract_tables_from_words(page: Any) -> list[list[list[str]]]:
    """
    Extract tables from a PDF page by analyzing word positions.
    This handles borderless tables where words are aligned in columns.

    This function is designed for structured tabular data (like invoices),
    not for multi-column text layouts in scientific documents.
    """
    words = page.extract_words(keep_blank_chars=True, x_tolerance=3, y_tolerance=3)
    if not words:
        return []

    # Group words by their Y position (rows)
    y_tolerance = 5
    rows_by_y: dict[float, list[dict]] = {}
    for word in words:
        y_key = round(word["top"] / y_tolerance) * y_tolerance
        if y_key not in rows_by_y:
            rows_by_y[y_key] = []
        rows_by_y[y_key].append(word)

    # Sort rows by Y position
    sorted_y_keys = sorted(rows_by_y.keys())

    # Find potential column boundaries by analyzing x positions across all rows
    all_x_positions = []
    for words_in_row in rows_by_y.values():
        for word in words_in_row:
            all_x_positions.append(word["x0"])

    if not all_x_positions:
        return []

    # Cluster x positions to find column starts
    all_x_positions.sort()
    x_tolerance_col = 20
    column_starts: list[float] = []
    for x in all_x_positions:
        if not column_starts or x - column_starts[-1] > x_tolerance_col:
            column_starts.append(x)

    # Need at least 3 columns but not too many (likely text layout, not table)
    if len(column_starts) < 3 or len(column_starts) > 10:
        return []

    # Find rows that span multiple columns (potential table rows)
    table_rows = []
    for y_key in sorted_y_keys:
        words_in_row = sorted(rows_by_y[y_key], key=lambda w: w["x0"])

        # Assign words to columns
        row_data = [""] * len(column_starts)
        for word in words_in_row:
            # Find the closest column
            best_col = 0
            min_dist = float("inf")
            for i, col_x in enumerate(column_starts):
                dist = abs(word["x0"] - col_x)
                if dist < min_dist:
                    min_dist = dist
                    best_col = i

            if row_data[best_col]:
                row_data[best_col] += " " + word["text"]
            else:
                row_data[best_col] = word["text"]

        # Only include rows that have content in multiple columns
        non_empty = sum(1 for cell in row_data if cell.strip())
        if non_empty >= 2:
            table_rows.append(row_data)

    # Validate table quality - tables should have:
    # 1. Enough rows (at least 3 including header)
    # 2. Short cell content (tables have concise data, not paragraphs)
    # 3. Consistent structure across rows
    if len(table_rows) < 3:
        return []

    # Check if cells contain short, structured data (not long text)
    long_cell_count = 0
    total_cell_count = 0
    for row in table_rows:
        for cell in row:
            if cell.strip():
                total_cell_count += 1
                # If cell has more than 30 chars, it's likely prose text
                if len(cell.strip()) > 30:
                    long_cell_count += 1

    # If more than 30% of cells are long, this is probably not a table
    if total_cell_count > 0 and long_cell_count / total_cell_count > 0.3:
        return []

    return [table_rows]


class PdfConverter(DocumentConverter):
    """
    Converts PDFs to Markdown.
    Supports extracting tables into aligned Markdown format (via pdfplumber).
    Falls back to pdfminer if pdfplumber is missing or fails.
    """

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        if extension in ACCEPTED_FILE_EXTENSIONS:
            return not has_zip_header(file_stream)

        for prefix in ACCEPTED_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return not has_zip_header(file_stream)

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        with pdf_context(kwargs.pop("pdf_limits", None)):
            return self._convert_pdf(file_stream, stream_info, **kwargs)

    def _convert_pdf(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
    ) -> DocumentConverterResult:
        if _dependency_exc_info is not None:
            assert _dependency_exc_info[1] is not None
            raise MissingDependencyException(
                MISSING_DEPENDENCY_MESSAGE.format(
                    converter=type(self).__name__,
                    extension=".pdf",
                    feature="pdf",
                )
            ) from _dependency_exc_info[1].with_traceback(
                _dependency_exc_info[2]
            )  # type: ignore[union-attr]

        assert isinstance(file_stream, io.IOBase)

        with read_pdf(file_stream) as pdf_bytes:
            try:
                # Close page caches promptly; character budgets cover allocation
                # within each page and all extraction passes in this conversion.
                markdown_chunks = PdfTextParts()
                form_page_count = 0
                with open_pdf(pdf_bytes) as pdf:
                    for page in pdf.pages:
                        try:
                            page_content = _extract_form_content_from_words(page)
                            if page_content is not None:
                                form_page_count += 1
                                if page_content.strip():
                                    markdown_chunks.append(page_content)
                            else:
                                text = page.extract_text()
                                if text and text.strip():
                                    markdown_chunks.append(text.strip())
                        finally:
                            page.close()

                # Retain pdfminer's prose spacing, with the same character budget.
                if form_page_count == 0:
                    pdf_bytes.seek(0)
                    markdown = extract_text(pdf_bytes)
                else:
                    markdown = markdown_chunks.join().strip()
            except ResourceLimitExceeded:
                raise
            except Exception:
                # Also detects a budget failure wrapped by a parser exception.
                pdf_budget().check()
                pdf_bytes.seek(0)
                markdown = extract_text(pdf_bytes)

            if not markdown:
                pdf_bytes.seek(0)
                markdown = extract_text(pdf_bytes)

        # Post-process to merge MasterFormat-style partial numbering with following text
        markdown = _merge_partial_numbering_lines(markdown)
        pdf_budget().output_size(len(markdown))

        return DocumentConverterResult(markdown=markdown)
