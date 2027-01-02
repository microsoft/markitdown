"""Charset detection for plain text."""

import re

from charset_normalizer import from_bytes

# In windows-1255, and in ISO-8859-8 apart from the vowel points, 0xE0-0xFA are
# the Hebrew letters. 0xC0-0xCD, 0xCF, 0xD1 and 0xD2 are the vowel points that
# follow a letter, 0xCE is the Hebrew hyphen, 0xD3 the Hebrew full stop, and 0xFD
# and 0xFE are invisible direction marks. A word also takes in the bytes that are
# letters in other charsets but do not occur inside Hebrew words, so that words in
# those charsets do not look like Hebrew.
_WORD = re.compile(
    rb"[A-Za-z\x81\x83\x86-\x8a\x8c-\x90\x9a\x9c-\x9f\xa1-\xa3\xa5-\xaa\xac-\xaf\xc0-\xff]+"
)
_NOT_ASCII = re.compile(rb"[\x80-\xff]")
_HEBREW_WORD = re.compile(
    rb"[\xe0-\xfa][\xc0-\xcd\xcf\xd1\xd2\xe0-\xfa]*"
    rb"(?:\xce[\xe0-\xfa][\xc0-\xcd\xcf\xd1\xd2\xe0-\xfa]*)*\xd3?"
)
_POINTS = re.compile(rb"[\xc0-\xcd\xcf\xd1-\xd3]")
# Straight and curly quotes, as used in abbreviations.
_QUOTES = (b"'", b'"', b"\x92", b"\x94")

# In windows-1251 the bytes of the Hebrew letters are the small Cyrillic letters.
# For each of 0xE0-0xFA, how much more often (log2) it occurs in Hebrew words than
# in Russian, Ukrainian and Bulgarian ones: inside a word, and at its end, where
# five Hebrew letters have another form.
# fmt: off
_INSIDE = (-1, 1, -2, 0, 1, 1, 0, 0, -3, 4, -9, -1, 1, -9,
           -1, -9, -1, -2, -1, -8, 3, -6, 1, 1, 2, 3, 1)
_AT_END = (-4, 2, -3, 2, 3, -1, 0, 1, -4, 0, 0, -8, 0, 1,
           -8, 3, -8, -1, -2, -3, -1, -2, -5, 2, 3, 3, 9)
# fmt: on
_MIN_SCORE = 12

_DECLARATION = re.compile(rb"(?:charset|encoding|coding)\s*[=:]\s*[\"']?[\w-]", re.I)


def _is_hebrew(data: bytes) -> bool:
    """Tell whether text in a single-byte charset is Hebrew in windows-1255."""
    score = words = other = 0
    for match in _WORD.finditer(data):
        text = match[0].strip(b"\xfd\xfe")
        if not _NOT_ASCII.search(text):
            continue
        if not _HEBREW_WORD.fullmatch(text):
            other += 1
            continue
        quoted = data[match.end() : match.end() + 1] in _QUOTES
        for word in _POINTS.sub(b"", text).split(b"\xce"):
            if len(word) < 2:
                continue
            words += 1
            score += sum(_INSIDE[letter - 0xE0] for letter in word[:-1])
            if not quoted:
                score += _AT_END[word[-1] - 0xE0]
    return score >= _MIN_SCORE and other <= 0.05 * words


def detect_charset(data: bytes) -> str | None:
    """Detect the charset of text, or None if it is unknown.

    charset_normalizer takes short texts in windows-1255, which Excel and Notepad
    use on Hebrew systems, for windows-1251, and returns Cyrillic letters.
    """
    best = from_bytes(data).best()
    charset = best.encoding if best is not None else None
    if (
        charset not in ("ascii", "utf_8", "utf_16", "utf_32")
        and not _DECLARATION.search(data[:4096])
        and _is_hebrew(data)
    ):
        try:
            data.decode("cp1255")
            return "cp1255"
        except UnicodeDecodeError:
            pass
    return charset
