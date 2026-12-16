import re
from collections.abc import Iterable
from typing import Any, Optional

# Portuguese CP1252 sequences that ISO-8859-10 / CP1250 often misclassify:
# - c-cedilla followed by a-tilde or o-tilde ("çã", "çõ", and uppercase forms)
# - ordinal indicator ("º"/"ª") immediately after "n"/"N" or ASCII digits ("nº 12", "1º", "2ª")
_PORTUGUESE_CP1252_RE = re.compile(
    rb"[\xc7\xe7][\xc3\xe3\xd5\xf5]"
    rb"|(?<![A-Za-z0-9])[Nn][\xba\xaa](?![A-Za-z])"
    rb"|(?<![A-Za-z])[0-9]+[\xba\xaa](?![A-Za-z])"
)

# Bytes 0x80-0x9F are printable punctuation in CP1252 (smart quotes, euro, dashes)
# whereas in ISO-8859-* they decode to C1 control characters.
_C1_BYTE_RE = re.compile(rb"[\x80-\x9f]")


def select_best_charset(matches: Any, data: bytes) -> Any:
    """Select the best match from charset_normalizer results with CP1252 disambiguation.

    Respects UTF/ASCII winners and existing ``matches.best()`` behavior for non-competing
    encodings (including mocked ``CharsetMatches`` objects), while preferring ``cp1252``
    when a competing single-byte encoding wins only due to ISO-8859 C1 control bytes,
    exact score ties, or short Portuguese text patterns.
    """
    best = matches.best()
    if best is None or not isinstance(matches, Iterable):
        return best

    encoding: Optional[str] = getattr(best, "encoding", None)
    if (
        not encoding
        or encoding == "utf_8"
        or encoding.startswith(("utf_16", "utf_32", "ascii"))
    ):
        return best

    candidates = list(matches)
    cp1252_match = next(
        (m for m in candidates if getattr(m, "encoding", None) == "cp1252"), None
    )
    if cp1252_match is None or cp1252_match.chaos > best.chaos:
        return best

    if encoding.startswith("iso8859") and _C1_BYTE_RE.search(data):
        return cp1252_match

    if _PORTUGUESE_CP1252_RE.search(data):
        return cp1252_match

    if (cp1252_match.chaos, cp1252_match.coherence) == (best.chaos, best.coherence):
        return cp1252_match

    return best
