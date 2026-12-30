import re
import struct
import sys
from typing import Any, BinaryIO

from .._base_converter import DocumentConverter, DocumentConverterResult
from .._exceptions import MISSING_DEPENDENCY_MESSAGE, MissingDependencyException
from .._stream_info import StreamInfo

_dependency_exc_info = None
olefile = None
try:
    import olefile  # type: ignore[no-redef]
except ImportError:
    _dependency_exc_info = sys.exc_info()

ACCEPTED_MIME_TYPE_PREFIXES = ["application/msword"]
ACCEPTED_FILE_EXTENSIONS = [".doc"]

# MS-DOC File Information Block (FIB) offsets.
_FIB_MAGIC = 0xA5EC
_FIB_FLAGS_OFFSET = 10
_F_WHICH_TABLE_STREAM = 0x0200
_F_ENCRYPTED = 0x0100
_CCP_TEXT_OFFSET = 76
_FC_CLX_OFFSET = 418


def _extract_doc_text(word_stream: bytes, table_stream: bytes) -> str:
    """Extract main-document text from a legacy Word (.doc) file.

    Implements the piece-table walk from [MS-DOC]: FIB -> fcClx/lcbClx ->
    Clx -> Pcdt (PlcPcd) -> pieces in the WordDocument stream. Formatting
    (styles, tables, images) is not preserved; paragraphs are.
    """
    if len(word_stream) < _FC_CLX_OFFSET + 8:
        raise ValueError("Invalid .doc file: WordDocument stream too short")
    magic, = struct.unpack_from("<H", word_stream, 0)
    if magic != _FIB_MAGIC:
        raise ValueError("Invalid .doc file: bad FIB magic")
    flags, = struct.unpack_from("<H", word_stream, _FIB_FLAGS_OFFSET)
    if flags & _F_ENCRYPTED:
        raise ValueError("Encrypted .doc files are not supported")
    ccp_text, = struct.unpack_from("<i", word_stream, _CCP_TEXT_OFFSET)
    fc_clx, lcb_clx = struct.unpack_from("<ii", word_stream, _FC_CLX_OFFSET)
    clx = table_stream[fc_clx : fc_clx + lcb_clx]

    # Walk Clx: 0x01 = Prc (skip), 0x02 = Pcdt (piece table).
    pos = 0
    plc = None
    while pos < len(clx):
        tag = clx[pos]
        pos += 1
        if tag == 0x01:
            size, = struct.unpack_from("<h", clx, pos)
            pos += 2 + size
        elif tag == 0x02:
            size, = struct.unpack_from("<i", clx, pos)
            pos += 4
            plc = clx[pos : pos + size]
            break
        else:
            raise ValueError(f"Invalid .doc file: unknown Clx tag {tag:#x}")
    if plc is None:
        raise ValueError("Invalid .doc file: no piece table found")

    # PlcPcd: (n + 1) character positions, then n 8-byte Pcds.
    n = (len(plc) - 4) // 12
    cps = struct.unpack_from(f"<{n + 1}i", plc, 0)
    parts: list[str] = []
    for i in range(n):
        char_count = cps[i + 1] - cps[i]
        if char_count <= 0:
            continue
        pcd_offset = 4 * (n + 1) + 8 * i
        fc, = struct.unpack_from("<I", plc, pcd_offset + 2)
        compressed = bool(fc & 0x40000000)
        offset = (fc & 0x3FFFFFFF) // 2 if compressed else fc & 0x3FFFFFFF
        if compressed:
            raw = word_stream[offset : offset + char_count]
            parts.append(raw.decode("cp1252", errors="replace"))
        else:
            raw = word_stream[offset : offset + 2 * char_count]
            parts.append(raw.decode("utf-16-le", errors="replace"))

    text = "".join(parts)
    if 0 < ccp_text < len(text):
        text = text[:ccp_text]
    # Word control characters: paragraph mark, cell mark, field markers.
    text = text.replace("\r", "\n").replace("\x07", "\n").replace("\x0b", "\n")
    text = re.sub(r"[\x00-\x08\x0c-\x1f\x7f]", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


class DocConverter(DocumentConverter):
    """Converts legacy Word (.doc, Word 97-2003) files to Markdown.

    Text and paragraphs are extracted via the MS-DOC piece table using
    olefile (already used for .msg); rich formatting is not preserved.
    """

    def accepts(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()
        if extension in ACCEPTED_FILE_EXTENSIONS:
            return True
        return any(mimetype.startswith(p) for p in ACCEPTED_MIME_TYPE_PREFIXES)

    def convert(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> DocumentConverterResult:
        if _dependency_exc_info is not None:
            raise MissingDependencyException(
                MISSING_DEPENDENCY_MESSAGE.format(
                    converter=type(self).__name__, extension=".doc", feature="doc"
                )
            ) from _dependency_exc_info[1].with_traceback(
                _dependency_exc_info[2]  # type: ignore[union-attr]
            )
        ole = olefile.OleFileIO(file_stream)
        try:
            word_stream = ole.openstream("WordDocument").read()
            flags, = struct.unpack_from("<H", word_stream, _FIB_FLAGS_OFFSET)
            table_name = "1Table" if flags & _F_WHICH_TABLE_STREAM else "0Table"
            table_stream = ole.openstream(table_name).read()
        finally:
            ole.close()
        return DocumentConverterResult(
            markdown=_extract_doc_text(word_stream, table_stream)
        )
