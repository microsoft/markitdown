import csv
import io
import re
import unicodedata
from typing import BinaryIO, Any
from charset_normalizer import from_bytes
from .._base_converter import DocumentConverter, DocumentConverterResult
from .._stream_info import StreamInfo


ACCEPTED_MIME_TYPE_PREFIXES = [
    "text/csv",
    "application/csv",
]
ACCEPTED_FILE_EXTENSIONS = [".csv"]


# Matches a pipe together with the (possibly empty) run of backslashes in front
# of it, so that run can be doubled before the pipe is escaped.
# The lookbehind avoids retrying from each position inside a backslash run.
_PIPE_ESCAPE_RE = re.compile(r"(?<!\\)(\\*)\|")


def _escape_table_cell(value: str) -> str:
    r"""Escape a CSV value so it is safe inside a Markdown table cell.

    A pipe is a column separator, so it must be escaped.
    Line breaks would end the row early, so they collapse to a single space.
    """
    value = _PIPE_ESCAPE_RE.sub(lambda m: m.group(1) * 2 + r"\|", value)
    return value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _trim_outer_blank_rows(rows: list[list[str]]) -> None:
    """Remove empty rows from the beginning and end, and immediately after the header. This operation is performed in-place."""
    start = 0
    while start < len(rows) and not rows[start]:
        start += 1

    if start == len(rows):
        rows.clear()
        return

    header_index = start
    start += 1
    while start < len(rows) and not rows[start]:
        start += 1

    end = len(rows)
    while end > start and not rows[end - 1]:
        end -= 1

    # Remove each blank run at once, rather than shifting the list per row.
    del rows[end:]
    del rows[header_index + 1 : start]
    del rows[:header_index]


# Fallback encodings to try when charset_normalizer fails to detect
# the encoding, or when its guess decodes poorly.
# Ordered by likelihood. latin-1 is the ultimate fallback because it never
# fails: it maps every byte 0-255 directly to Unicode U+0000-U+00FF.
_FALLBACK_ENCODINGS = ("utf-8", "euc-jp", "cp932", "shift_jis", "cp1252", "latin-1")

# UTF-8 with BOM: decode with utf-8-sig so the BOM does not leak into the
# first table cell (plain utf-8 would keep it).
_UTF8_BOM = b"\xef\xbb\xbf"

# charset_normalizer frequently mistakes Japanese text (euc-jp/cp932/shift_jis)
# for another CJK encoding such as big5 or gbk, because their byte statistics
# overlap. When the detected encoding is a Chinese CJK encoding but a Japanese
# encoding decodes the bytes cleanly, prefer the Japanese decoding.
_CJK_CHINESE_ENCODINGS = frozenset({"big5", "gb2312", "gbk", "gb18030"})
_JAPANESE_ENCODINGS = ("euc-jp", "cp932", "shift_jis", "iso-2022-jp")
# CJK encodings (Chinese and Japanese): charset_normalizer confuses them easily,
# so a cleanly-decoding CJK charset hint is respected over equal-scoring
# single-byte fallbacks (e.g. latin-1/cp1252 mojibake). This honors a declared
# CJK charset while still letting non-CJK wrong guesses be corrected.
_CJK_ENCODINGS = frozenset(_CJK_CHINESE_ENCODINGS) | frozenset(_JAPANESE_ENCODINGS)


def _decode_score(text: str) -> tuple[float, float]:
    """Score a decoded text; lower is better.

    The score is the ratio of Unicode replacement characters (decode errors)
    and the ratio of control characters. A correct encoding produces neither.
    """
    if not text:
        return (0.0, 0.0)
    length = len(text)
    replacement_ratio = text.count("\ufffd") / length
    control_ratio = (
        sum(1 for ch in text if unicodedata.category(ch) == "Cc" and ch not in "\n\t\r")
        / length
    )
    return (replacement_ratio, control_ratio)


def _decode_with_fallback(data: bytes, hint: str | None = None) -> str:
    """Decode bytes using charset_normalizer, falling back through common encodings.

    charset_normalizer's guess is a candidate, not an authority: it often
    confuses Japanese encodings with other CJK encodings, and single-byte
    encodings such as cp1250 and cp1252 decode every byte without errors, so
    a clean decode does not guarantee the right encoding. Every candidate
    that strictly decodes the bytes is scored, and the best-scoring decode is
    returned. The charset hint is tried first; on a tie, a cleanly-decoding
    CJK hint is respected over equal-scoring single-byte fallbacks, while a
    wrong non-CJK hint (e.g. cp1252 bytes guessed as cp1250) is displaced by
    an equal-scoring non-hint. latin-1 is the safety net because it never
    raises UnicodeDecodeError.
    """
    detected = from_bytes(data).best()
    detected_encoding = (
        (detected.encoding or "").lower() if detected is not None else ""
    )

    hint_encoding = hint.lower() if hint else None

    candidates: list[str] = []
    # The charset hint (explicitly provided charset) is tried first so an
    # explicitly declared encoding is respected and wins ties.
    if hint_encoding:
        candidates.append(hint_encoding)
    if data.startswith(_UTF8_BOM) and "utf-8-sig" not in candidates:
        # utf-8-sig strips the BOM; place it right after the hint so a BOM-less
        # decode wins ties over utf-8 (which would keep the BOM in the first cell).
        candidates.insert(1 if hint_encoding else 0, "utf-8-sig")
    for encoding in _FALLBACK_ENCODINGS + _JAPANESE_ENCODINGS:
        if encoding not in candidates:
            candidates.append(encoding)
    # The detected encoding is tried last: charset_normalizer frequently
    # mistakes single-byte encodings for cp1250-style siblings and Japanese
    # encodings for big5/gbk, so its guess should not override a clean fallback.
    if detected_encoding and detected_encoding not in candidates:
        candidates.append(detected_encoding)

    # UTF-16 without a BOM is unreliable; skip utf-16 variants unless a BOM is present.
    _has_utf16_bom = data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff")
    if not _has_utf16_bom:
        candidates = [
            c for c in candidates
            if c not in ("utf-16", "utf-16-le", "utf-16-be", "utf_16", "utf_16_le", "utf_16_be")
        ]

    best_text: str | None = None
    best_key: tuple[float, float] | None = None
    best_is_hint = False
    hint_is_cjk = bool(hint_encoding) and hint_encoding in _CJK_ENCODINGS
    for encoding in candidates:
        is_hint = bool(hint) and encoding == hint_encoding
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        except LookupError:
            # An unknown codec name is a configuration error: surface it when
            # the user explicitly asked for that encoding (the hint), otherwise
            # skip the candidate.
            if is_hint:
                raise
            continue
        key = _decode_score(text)
        if best_key is None or key < best_key:
            best_text, best_key, best_is_hint = text, key, is_hint
        elif key == best_key:
            # Tie-break: keep a cleanly-decoding CJK hint over equal-scoring
            # single-byte fallbacks (e.g. latin-1/cp1252 mojibake), but let an
            # equal-scoring non-hint displace a wrong non-CJK hint. This
            # corrects charset_normalizer mistakes such as cp1252 bytes being
            # guessed as cp1250 while still honoring a declared CJK charset.
            if not is_hint and best_is_hint and not hint_is_cjk:
                best_text, best_key, best_is_hint = text, key, is_hint

    # charset_normalizer often mistakes Japanese text for a Chinese CJK encoding.
    # When that happens and a Japanese encoding decodes the bytes cleanly, prefer
    # the Japanese decoding - unless an explicit charset hint already decodes cleanly.
    if best_text is not None and detected_encoding in _CJK_CHINESE_ENCODINGS:
        # Respect an explicit charset hint that already produces clean text.
        hint_clean = False
        if hint is not None:
            try:
                hint_clean = _decode_score(data.decode(hint)) == (0.0, 0.0)
            except (UnicodeDecodeError, LookupError):
                hint_clean = False
        if not hint_clean:
            for encoding in _JAPANESE_ENCODINGS:
                if encoding == detected_encoding:
                    continue
                try:
                    japanese_text = data.decode(encoding)
                except UnicodeDecodeError:
                    continue
                if japanese_text.count("\ufffd") == 0:
                    best_text = japanese_text
                    break

    if best_text is None:
        # latin-1 always succeeds; keep as a safety net.
        best_text = data.decode("latin-1")

    return best_text


class CsvConverter(DocumentConverter):
    """
    Converts CSV files to Markdown tables.
    """

    def __init__(self):
        super().__init__()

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
        for prefix in ACCEPTED_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return True
        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> DocumentConverterResult:
        # Read the file content and decode it robustly. charset_normalizer's
        # guess (or an explicitly supplied charset) is only a hint: it is scored
        # together with the fallbacks, and a Japanese encoding is preferred over
        # a Chinese CJK mis-detection, so mojibake is avoided without discarding
        # an explicitly correct charset.
        data = file_stream.read()
        content = _decode_with_fallback(data, hint=stream_info.charset)

        # Excel and other tools prepend a UTF-8 BOM to CSV exports; strip it so
        # it does not end up inside the first header cell.
        content = content.lstrip("\ufeff")

        # Parse CSV content
        reader = csv.reader(io.StringIO(content, newline=""))
        rows = list(reader)
        _trim_outer_blank_rows(rows)

        if not rows:
            return DocumentConverterResult(markdown="")

        # Pad all rows, including the header, to preserve the widest row.
        num_columns = max(len(row) for row in rows)
        for row in rows:
            row.extend([""] * (num_columns - len(row)))

        # Create markdown table
        markdown_table = []

        # Add header row
        header = [_escape_table_cell(cell) for cell in rows[0]]
        markdown_table.append("| " + " | ".join(header) + " |")

        # Add separator row
        markdown_table.append("| " + " | ".join(["---"] * num_columns) + " |")

        # Add data rows
        for row in rows[1:]:
            markdown_table.append(
                "| " + " | ".join(_escape_table_cell(cell) for cell in row) + " |"
            )

        result = "\n".join(markdown_table)

        return DocumentConverterResult(markdown=result)
