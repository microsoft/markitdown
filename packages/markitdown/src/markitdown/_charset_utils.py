"""Charset detection utilities with byte-level heuristics for single-byte encodings.

charset_normalizer's coherence scoring can pick the wrong single-byte encoding
for short Western European text. This module adds byte-level tie-breaking:
when cp1252 is a close candidate, check whether the raw bytes contain digraphs
(byte pairs) common in Western European languages that would decode to rare or
unusual character pairs in the competing encoding.

Extends the tie-breaking approach from PR #2679 to also handle near-ties
(issue #3057), where cp1252 loses by a small coherence margin rather than
an exact tie.
"""

from typing import Optional

from charset_normalizer import CharsetMatch, from_bytes

# Digraphs (byte pairs) that are strong cp1252 signals. These form frequent
# letter combinations in Western European languages (Portuguese, French,
# Spanish, Italian, German) but would decode to rare or nonsensical character
# pairs in Baltic/Central European encodings (iso8859_4/10/13, cp1257, etc.).
#
# Portuguese: çã (Informação, Ação), çõ (razões), ão (coração), ça (lança),
#             çe (começa), çi (faça)
# French:     ée (créée), ès (très), êt (fête), à+space (à la)
# Spanish:    ño (año), ña (niña), ¿ (¿Qué), ¡ (¡Hola)
# German:     ß (Straße, Größe)
_CP1252_DIGRAPHS = frozenset(
    [
        # Portuguese - very strong signals
        b"\xe7\xe3",  # çã - Informação, Ação, Solicitação
        b"\xe7\xf5",  # çõ - razões, ações
        b"\xe3o",     # ão - coração, informação
        b"\xe3a",     # ãa - maçã
        b"\xe7a",     # ça - ça, lança
        b"\xe7e",     # çe - começa
        b"\xe7i",     # çi - faça
        b"\xe3e",     # ãe - mãe
        # French
        b"\xe9e",     # ée - créée, année
        b"\xe8s",     # ès - très, après
        b"\xeat",     # êt - fête
        b"\xe0 ",     # à+space - à la
        # Spanish
        b"\xf1o",     # ño - año, niño
        b"\xf1a",     # ña - niña
        # Italian
        b"\xe0l",     # àl - à la
    ]
)

# Single bytes that are strong cp1252 signals (used in specific languages).
_CP1252_SINGLE_BYTES = frozenset(
    b"\xbf\xa1\xdf"  # ¿ (Spanish), ¡ (Spanish), ß (German)
)


def _count_cp1252_signals(data: bytes) -> int:
    """Count byte patterns that strongly suggest cp1252 (Western European) text."""
    count = 0
    for i in range(len(data) - 1):
        pair = data[i : i + 2]
        if pair in _CP1252_DIGRAPHS:
            count += 1
    for byte in data:
        if byte in _CP1252_SINGLE_BYTES:
            count += 1
    return count


def best_charset_match(data: bytes) -> Optional[CharsetMatch]:
    """Return the best charset match, with byte-level heuristics for cp1252.

    When charset_normalizer's top candidate is a single-byte encoding other
    than cp1252, and cp1252 is a close second, check the raw bytes for
    Western European digraphs. If found, prefer cp1252; otherwise keep the
    detector's choice.

    This handles cases like short Portuguese text where iso8859_10 wins by
    a small margin but the bytes contain cp1252 Portuguese digraphs like
    çã and ão (issue #3057), while not breaking cases like Lithuanian text
    where cp1257 correctly wins (no Western European digraphs present).
    """
    matches = from_bytes(data)
    best = matches.best()

    if best is None:
        return None

    best_encoding = best.encoding.lower() if best.encoding else ""

    # If the best match is already cp1252 or a multi-byte encoding, we're done
    if best_encoding in ("cp1252", "utf_8", "utf_16", "utf_32", "ascii"):
        return best

    # Find cp1252 in the candidates
    cp1252_match = None
    for match in matches:
        if match.encoding and match.encoding.lower() == "cp1252":
            cp1252_match = match
            break

    if cp1252_match is None:
        return best

    # Check if cp1252 is close enough to warrant byte-level analysis.
    # cp1252 must be within ~15% coherence of the best match.
    best_coherence = best.coherence or 0.0
    cp1252_coherence = cp1252_match.coherence or 0.0

    if best_coherence > 0:
        coherence_ratio = cp1252_coherence / best_coherence
        if coherence_ratio < 0.85:
            return best

    # cp1252 is close. Check for Western European signals.
    signal_count = _count_cp1252_signals(data)

    if signal_count >= 1:
        return cp1252_match

    return best
