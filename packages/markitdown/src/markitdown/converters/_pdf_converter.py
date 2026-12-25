import sys
import io
import re
import unicodedata
from dataclasses import dataclass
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

    # Column widths, at least 3 for the separator dashes, laid out like the
    # tables read from forms so that one document holds a single table style.
    col_widths = [max(3, *(len(str(cell)) for cell in col)) for col in zip(*table)]

    def fmt_row(row: list[str]) -> str:
        return (
            "| "
            + " | ".join(str(cell).ljust(width) for cell, width in zip(row, col_widths))
            + " |"
        )

    if include_separator:
        header, *rows = table
        md = [fmt_row(header)]
        md.append("| " + " | ".join("-" * w for w in col_widths) + " |")
        for row in rows:
            md.append(fmt_row(row))
    else:
        md = [fmt_row(row) for row in table]

    return "\n".join(md)


def _extract_form_content_from_words(page: Any) -> str | None:
    """
    Extract form-style content from a PDF page by analyzing word positions.
    This handles borderless forms/tables where words are aligned in columns.

    Returns markdown with proper table formatting:
    - Tables have pipe-separated columns with header separator rows
    - Non-table content is rendered as plain text

    Returns None if the page doesn't appear to be a form-style document,
    indicating that pdfminer should be used instead for better text spacing.
    """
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


# Ruled tables split across pages
#
# A table that continues onto the next page is read from its ruling lines and
# written out once. Pages without such a table are converted as before.


# The text around ruled tables is read like a page, but is not a page of its own.
_extract_band_content = _extract_form_content_from_words


@dataclass
class _RuledTable:
    rows: list[list[str]]
    edges: list[float]  # x coordinates of the column boundaries
    top: float
    bottom: float
    page_height: float
    first_height: float  # height of the first row
    first_fill: Any  # background colour of the first row, if any
    header_fill: Any  # the same, if it sets the header apart from other rows


@dataclass
class _RuledPage:
    blocks: list[str | _RuledTable]  # the page's text and tables, in reading order
    top_lines: set[str]  # running header candidates
    bottom_lines: set[str]  # running footer candidates


def _follows(earlier: str, later: str) -> bool:
    """Whether two lines on consecutive pages can be one running header or footer.

    Numbers must stay the same or go up by one, as page numbers do. Lines such as
    per-page totals differ in other ways, and are content.
    """
    if re.sub(r"\d+", "#", earlier) != re.sub(r"\d+", "#", later):
        return False
    numbers = zip(re.findall(r"\d+", earlier), re.findall(r"\d+", later))
    return all(int(b) - int(a) in (0, 1) for a, b in numbers)


def _running_lines(earlier: set[str], later: set[str]) -> tuple[set[str], set[str]]:
    pairs = [(a, b) for a in earlier for b in later if _follows(a, b)]
    return {a for a, _ in pairs}, {b for _, b in pairs}


def _row_fill(page: Any, bbox: tuple[float, float, float, float]) -> Any:
    """The background colour behind a table row, or None if it is blank or white."""
    x0, top, x1, bottom = bbox
    middle = (top + bottom) / 2
    fill = None
    for rect in getattr(page, "rects", []):
        # Thin filled rectangles are how many producers draw ruling lines.
        if (
            rect.get("fill")
            and rect["height"] > 5
            and rect["width"] > 10
            and rect["top"] <= middle <= rect["bottom"]
            and rect["x0"] < x1
            and rect["x1"] > x0
        ):
            color = rect.get("non_stroking_color")
            fill = tuple(color) if isinstance(color, (list, tuple)) else color
    return None if fill in ((1,), (1, 1, 1), (0, 0, 0, 0)) else fill


def _find_ruled_tables(page: Any) -> list[Any]:
    """Find ruled tables, closing those a page break left open at the top or bottom."""
    edges = getattr(page, "edges", None)
    if not isinstance(edges, list):
        return []
    vertical = [
        e for e in edges if e["orientation"] == "v" and e["bottom"] - e["top"] > 3
    ]
    if not vertical:
        return []
    ends = [min(e["top"] for e in vertical), max(e["bottom"] for e in vertical)]
    return page.find_tables({"explicit_horizontal_lines": ends})


def _read_ruled_table(table: Any, page_height: float) -> _RuledTable | None:
    columns = table.columns
    if len(columns) < 2:
        return None
    # A row taller than most of the page is a decorative frame, not table data.
    if any(row.bbox[3] - row.bbox[1] > 0.6 * page_height for row in table.rows):
        return None
    rows = [
        [" ".join((cell or "").split()).replace("|", "\\|") for cell in row]
        for row in table.extract()
    ]
    if not any(sum(map(bool, row)) >= 2 for row in rows):
        return None
    edges = [float(c.bbox[0]) for c in columns] + [float(columns[-1].bbox[2])]
    if any(len(row) != len(edges) - 1 for row in rows):
        return None
    first = table.rows[0].bbox
    first_fill = _row_fill(table.page, first)
    # A header may be several rows tall, so compare with every row below.
    header_fill = first_fill
    if len(table.rows) > 1 and all(
        _row_fill(table.page, row.bbox) == first_fill for row in table.rows[1:]
    ):
        header_fill = None
    return _RuledTable(
        rows,
        edges,
        top=table.bbox[1],
        bottom=table.bbox[3],
        page_height=page_height,
        first_height=first[3] - first[1],
        first_fill=first_fill,
        header_fill=header_fill,
    )


def _read_ruled_page(page: Any) -> _RuledPage | None:
    """Split a page into text and ruled tables.

    Returns None when there is no ruled table, or when text stands beside one, as
    the page cannot then be read from top to bottom without losing that text.
    """
    found = _find_ruled_tables(page)
    if not found:
        return None
    height = float(page.height)
    tables = []
    for table in sorted(found, key=lambda t: t.bbox[1]):
        read = _read_ruled_table(table, height)
        if read is not None:
            tables.append((table.bbox, read))
    if not tables:
        return None

    if any(a[0][3] > b[0][1] + 1 for a, b in zip(tables, tables[1:])):
        return None
    for word in page.extract_words():
        middle = (word["top"] + word["bottom"]) / 2
        for (x0, top, x1, bottom), _ in tables:
            if top < middle < bottom and (word["x1"] < x0 or word["x0"] > x1):
                return None

    left, page_top, right, page_bottom = page.bbox
    blocks: list[str | _RuledTable] = []

    def append_text(top: float, bottom: float) -> None:
        if bottom - top <= 2:
            return
        band = page.crop((left, top, right, bottom))
        text = _extract_band_content(band)
        if text is None:
            text = band.extract_text()
        if text and text.strip():
            blocks.append(text.strip())

    cursor = page_top
    for bbox, read in tables:
        append_text(cursor, bbox[1])
        blocks.append(read)
        cursor = bbox[3]
    append_text(cursor, page_bottom)

    top_lines: set[str] = set()
    bottom_lines: set[str] = set()
    for line in page.extract_text_lines(return_chars=False):
        middle = (line["top"] + line["bottom"]) / 2
        if any(
            top < middle < bottom and line["x0"] < x1 and line["x1"] > x0
            for (x0, top, x1, bottom), _ in tables
        ):
            continue  # a table's own rows are never page furniture
        if line["bottom"] <= height * 0.1:
            top_lines.add("".join(line["text"].split()))
        elif line["top"] >= height * 0.88:  # page numbers often sit at 89%
            bottom_lines.add("".join(line["text"].split()))
    return _RuledPage(blocks, top_lines, bottom_lines)


def _match_columns(a: list[float], b: list[float]) -> list[int] | None:
    """Line up the columns of two parts of a table.

    Parts of one table are often laid out a few points apart, and one part may
    subdivide a column of the other. Return, for each boundary of the part with
    fewer columns, the matching boundary of the other one, or None.
    """
    coarse, fine = sorted((a, b), key=len)
    if abs(coarse[0] - fine[0]) > 8 or abs(coarse[-1] - fine[-1]) > 8:
        return None
    matches = [0]
    for x in coarse[1:-1]:
        candidates = range(matches[-1] + 1, len(fine) - 1)
        best = min(candidates, key=lambda i: abs(fine[i] - x), default=None)
        if best is None or abs(fine[best] - x) > 12:
            return None
        matches.append(best)
    matches.append(len(fine) - 1)
    return matches


def _collapse_columns(rows: list[list[str]], matches: list[int]) -> list[list[str]]:
    return [
        [" ".join(filter(None, row[i:j])) for i, j in zip(matches, matches[1:])]
        for row in rows
    ]


# A cell holding a number, as data rows do and headers rarely do: digits with
# separators, a sign or percent, an exponent, written with a currency sign or
# code, or in parentheses as a negative amount.
_NUMBER = re.compile(r"[\d\s.,+%-]*\d[\d\s.,+%-]*(?:[eE][+-]?\d+)?")
_CURRENCY_CODE = re.compile(r"^[A-Z]{3}\s+|\s+[A-Z]{3}$")


def _is_number(cell: str) -> bool:
    cell = "".join(ch for ch in cell if unicodedata.category(ch) != "Sc")
    cell = _CURRENCY_CODE.sub("", cell.strip())
    if cell.startswith("(") and cell.endswith(")"):
        cell = cell[1:-1]
    return _NUMBER.fullmatch(cell) is not None


def _repeats_header(
    table: _RuledTable, part: _RuledTable, header: list[str], first: list[str]
) -> bool:
    """Whether the first row of a continuation is the table's header once more.

    A row holding a bare number may as well be data that recurs on every page,
    such as a balance brought forward, unless it is shaded like the header.
    """
    if [c.casefold() for c in header] != [c.casefold() for c in first]:
        return False
    if table.header_fill is not None and part.first_fill == table.header_fill:
        return True
    return not any(_is_number(c) for c in header)


def _continues(
    table: _RuledTable, part: _RuledTable, header: list[str], first: list[str]
) -> bool:
    """Whether matching columns on the next page really are the same table."""
    if _repeats_header(table, part, header, first):
        return True
    if table.header_fill is not None:
        # A new table would open with a header of its own.
        return part.first_fill != table.header_fill
    # Without a shaded header, a continuation opens with data, while a new table
    # opens with a header of its own, which holds no numbers. A table with no
    # number anywhere carries no such signal, so only the room left decides.
    if not any(_is_number(c) for c in first) and any(
        _is_number(c) for row in (*table.rows, *part.rows) for c in row
    ):
        return False
    # Both parts must still sit at the page break. The margins may differ, so the
    # room left is only bounded loosely.
    room = part.page_height - part.top - table.bottom
    return room <= 0.15 * part.page_height


def _is_furniture(blocks: list[Any], repeated: set[str]) -> bool:
    return all(
        isinstance(block, str)
        and all(
            "".join(line.split()) in repeated
            for line in block.splitlines()
            if line.strip()
        )
        for block in blocks
    )


class _SplitTableJoiner:
    """Write pages out in order, joining the tables that continue across them.

    A page whose last table may continue is held back. It is written as
    converted unless the next page does continue it. Running headers and footers
    found between two parts are kept, and written after the table.
    """

    def __init__(self, output: PdfTextParts) -> None:
        self.output = output
        self.joined_any = False
        self._clear()

    def _clear(self) -> None:
        self.markdown = ""  # the held page, as converted
        self.head: list[str | _RuledTable] = []  # up to and including the open table
        self.deferred: list[str | _RuledTable] = []  # furniture skipped by a join
        self.tail: list[str | _RuledTable] = []  # what follows the open table
        self.bottom_lines: set[str] = set()
        self.top_lines: set[str] = set()
        self.joined = False
        self.size = 0

    def add(self, markdown: str, page: _RuledPage | None) -> None:
        if page is None:
            self.flush()
            if markdown.strip():
                self.output.append(markdown)
            return

        blocks = page.blocks
        tables = [i for i, b in enumerate(blocks) if isinstance(b, _RuledTable)]
        first, last = tables[0], tables[-1]
        matches = self._continuation(page, first)

        if matches is None:
            self.flush()
            self.markdown = markdown
            self.head, self.tail = blocks[: last + 1], blocks[last + 1 :]
            self._grow(len(markdown))
        else:
            table, part = self.head[-1], blocks[first]
            assert isinstance(table, _RuledTable) and isinstance(part, _RuledTable)
            rows = part.rows
            if len(part.edges) > len(table.edges):
                rows = _collapse_columns(rows, matches)
            elif len(part.edges) < len(table.edges):
                table.rows = _collapse_columns(table.rows, matches)
                table.edges = part.edges
            if _repeats_header(table, part, table.rows[0], rows[0]):
                rows = rows[1:]
            table.rows.extend(rows)
            table.bottom, table.page_height = part.bottom, part.page_height
            self._grow(sum(len(cell) + 1 for row in rows for cell in row))
            self.joined = self.joined_any = True

            skipped = self.tail + blocks[:first]
            if last == first:
                self.deferred += skipped
                self.tail = blocks[first + 1 :]
            else:
                self.head += self.deferred + skipped + blocks[first + 1 : last + 1]
                self.deferred = []
                self.tail = blocks[last + 1 :]
        self.top_lines, self.bottom_lines = page.top_lines, page.bottom_lines

    def _continuation(self, page: _RuledPage, first: int) -> list[int] | None:
        if not self.head:
            return None
        table, part = self.head[-1], page.blocks[first]
        assert isinstance(table, _RuledTable) and isinstance(part, _RuledTable)
        footers, _ = _running_lines(self.bottom_lines, page.bottom_lines)
        _, headers = _running_lines(self.top_lines, page.top_lines)
        if not (
            _is_furniture(self.tail, footers)
            and _is_furniture(page.blocks[:first], headers)
        ):
            return None
        matches = _match_columns(table.edges, part.edges)
        if matches is None:
            return None
        header, row = table.rows[0], part.rows[0]
        if len(part.edges) > len(table.edges):
            (row,) = _collapse_columns([row], matches)
        elif len(part.edges) < len(table.edges):
            (header,) = _collapse_columns([header], matches)
        return matches if _continues(table, part, header, row) else None

    def _grow(self, size: int) -> None:
        # Enforce the output budget on what is held back.
        self.size += size
        self.output.check_addition(self.size)

    def flush(self) -> None:
        if not self.joined:
            if self.markdown.strip():
                self.output.append(self.markdown)
        else:
            parts = PdfTextParts()
            for block in self.head + self.deferred + self.tail:
                if isinstance(block, _RuledTable):
                    widths = [max(3, *map(len, column)) for column in zip(*block.rows)]
                    row_size = sum(widths) + 3 * len(widths) + 1
                    parts.check_addition(row_size * (len(block.rows) + 1))
                    parts.append(_to_markdown_table(block.rows))
                else:
                    parts.append(block)
            self.output.append(parts.join())
        self._clear()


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
                    joiner = _SplitTableJoiner(markdown_chunks)
                    for page in pdf.pages:
                        try:
                            page_content = _extract_form_content_from_words(page)
                            if page_content is not None:
                                form_page_count += 1
                            else:
                                page_content = (page.extract_text() or "").strip()
                            joiner.add(page_content, _read_ruled_page(page))
                        finally:
                            page.close()
                    joiner.flush()

                # Retain pdfminer's prose spacing, with the same character budget.
                if form_page_count == 0 and not joiner.joined_any:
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
