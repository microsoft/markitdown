"""Reading order for right-to-left text (Hebrew, Arabic, Persian, ...) in PDFs.

A PDF stores positioned glyphs, not paragraphs. Most producers draw right-to-left
text from left to right, as it looks on the page, so taking glyphs in drawing
order (or sorted by x) reverses every word. The functions here take the glyphs of
one line and undo the visual ordering of the Unicode Bidirectional Algorithm
(UAX #9), relying only on positions, so they do not depend on the drawing order.

What a line looks like does not always determine how it was typed: for example,
"abc 12" inside a Hebrew sentence may have been typed in either order. In these
cases the order seen on the page is kept.
"""

import re
import unicodedata
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence

# Blocks that hold right-to-left scripts. A cheap test before looking at each
# character, so that documents without such text take their usual path.
_RTL_BLOCKS = re.compile(
    "[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc\U00010800-\U00010fff\U0001e800-\U0001efff]"
)
_PRESENTATION_FORMS = re.compile("[\ufb1d-\ufdff\ufe70-\ufefc]")
# Arabic vowel signs as separate characters. Their plain form is a sign on top of
# a space or a tatweel.
_MARK_FORMS = re.compile("[\ufc5e-\ufc63\ufcf2-\ufcf4\ufe70-\ufe72\ufe74\ufe76-\ufe7f]")
# Letters that Arabic has not, and letters that Persian has not either, such as
# those of Urdu and Kurdish. Without the ones in the tables below.
_NOT_ARABIC = re.compile("[\u0671-\u06bd\u06bf-\u06d5\ufb50-\ufba9\ufbae-\ufbfd]")
_NOT_PERSIAN = re.compile(
    "[\u0671-\u067d\u067f-\u0685\u0687-\u0697\u0699-\u06a8\u06aa-\u06ae\u06b0-\u06bd"
    "\u06bf-\u06cb\u06cd-\u06d5\ufb50-\ufb55\ufb5a-\ufb79\ufb7e-\ufb89\ufb8c-\ufb8d"
    "\ufb96-\ufba9\ufbae-\ufbfb]"
)
# Fonts draw these with the same glyph, and some producers then write the wrong
# one of the two: heh doachashmee, Farsi yeh, and digits that look the same in
# Arabic and Persian. (4, 5 and 6 do not.)
_HEH_TWINS = str.maketrans(dict.fromkeys("\u06be\ufbaa\ufbab\ufbac\ufbad", "\u0647"))
# In Urdu, heh doachashmee only follows these letters.
_BEFORE_HEH_DOACHASHMEE = "\u0628\u067e\u062a\u0679\u062c\u0686\u062f\u0688\u0631\u0691\u06a9\u06af\u0644\u0645\u0646"
# Letters that Arabic has and Urdu writes differently or does not have.
_NOT_URDU = re.compile("[\u0623\u0625\u0629\u0643\u0649\u064a]")
_ARABIC_TWINS = str.maketrans(
    {
        "\ufbfe": "\u064a",
        "\ufbff": "\u064a",
        "\ufdfc": "\u0631\u064a\u0627\u0644",
    }
)
_PERSIAN_TWINS = str.maketrans(
    {chr(0x660 + i): chr(0x6F0 + i) for i in (0, 1, 2, 3, 7, 8, 9)}
)
_ARABIC_ONLY_DIGITS = re.compile("[\u0664-\u0666]")
# LRM, RLM, ALM, embeddings and isolates. They only steer the visual order.
_BIDI_CONTROLS = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_SOFT_HYPHEN = "\u00ad"
# What pdfminer returns for a glyph without a known character.
_UNKNOWN = re.compile(r"\(cid:\d+\)")

_OPENING = "([{\u00ab\u2039"
_CLOSING = ")]}\u00bb\u203a"
_MIRROR = str.maketrans(_OPENING + _CLOSING + "<>", _CLOSING + _OPENING + "><")
_PUNCTUATION = ".,:;!?\u060c\u061b\u061f"
_BULLETS = "\u2022\u25cf\u25a0\u25aa\u25e6"
# "C++", "A++" and "C#" on their own, as they look in a right-to-left line.
_SIGN_FIRST = re.compile(r"\s*(\++[A-Za-z]([\w ]*\w)?|#[A-Z])\s*")
_DATE = re.compile(r"(19|20)\d\d|\d+([./])\d+\2\d+")

# Classes of glyphs, see _class().
_STRONG = ("R", "L")
_WEAK = ("", "S", "T")


@dataclass(eq=False)
class Glyph:
    """One drawn glyph. A ligature has several characters, in reading order."""

    text: str
    x0: float
    x1: float
    baseline: float = 0
    height: float = 10
    source: Any = None


def has_rtl(text: str) -> bool:
    """True if the text has at least one right-to-left letter."""
    return _RTL_BLOCKS.search(text) is not None and any(
        unicodedata.bidirectional(char) in ("R", "AL") for char in text
    )


def count_words(text: str) -> tuple[int, int]:
    """Count the right-to-left and the left-to-right words."""
    rtl = ltr = 0
    for word in _UNKNOWN.sub(" ", text).split():
        if has_rtl(word):
            rtl += 1
        elif any(unicodedata.bidirectional(char) == "L" for char in word):
            ltr += 1
    return rtl, ltr


# Lines


def arrange(glyphs: Sequence[Glyph]) -> list[list[Glyph]]:
    """Group the glyphs of a page into lines from top to bottom, each from left to
    right. Takes them in drawing order. Leaves out glyphs that add nothing to the
    text, and adds vowel points to the text of their letter."""
    glyphs = _without_covered_spaces(_without_copies(glyphs))
    return [
        sorted(row, key=lambda glyph: glyph.x0 + glyph.x1)
        for row in _join_raised(_group_by_baseline(_join_marks(glyphs)))
    ]


def _without_copies(glyphs: Iterable[Glyph]) -> list[Glyph]:
    """Leave out glyphs drawn twice with a small shift, which makes them bold."""
    kept: list[Glyph] = []
    seen: set[tuple[str, float, int, int]] = set()
    for glyph in glyphs:
        unit = 0.05 * glyph.height or 1
        x, y = round(glyph.x0 / unit), round(glyph.baseline / unit)
        # The grid depends on the size, so positions compare only within one size.
        kind = (glyph.text, round(glyph.height, 1))
        near = ((*kind, x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
        if not any(key in seen for key in near):
            kept.append(glyph)
            seen.add((*kind, x, y))
    return kept


def _without_covered_spaces(glyphs: Sequence[Glyph]) -> list[Glyph]:
    """Leave out spaces that lie on top of letters.

    Producers leave such spaces behind for tabs and line ends. They separate
    nothing on the page, but would split a word once glyphs are sorted.
    """
    lines: dict[int, list[Glyph]] = {}
    for glyph in glyphs:
        if glyph.text and not glyph.text.isspace():
            lines.setdefault(round(glyph.baseline), []).append(glyph)
    # For each line, the left and right edges of its groups of touching letters.
    edges: dict[int, tuple[list[float], list[float]]] = {}
    for key, line in lines.items():
        left: list[float] = []
        right: list[float] = []
        for glyph in sorted(line, key=lambda glyph: glyph.x0):
            if left and glyph.x0 - right[-1] <= 0.03 * glyph.height:
                right[-1] = max(right[-1], glyph.x1)
            else:
                left.append(glyph.x0)
                right.append(glyph.x1)
        edges[key] = (left, right)

    def is_covered(glyph: Glyph) -> bool:
        if not glyph.text.isspace() or round(glyph.baseline) not in edges:
            return False
        left, right = edges[round(glyph.baseline)]
        slack = (glyph.x1 - glyph.x0) / 4
        for start, stop in (
            (glyph.x0 + slack, glyph.x1),
            (glyph.x0, glyph.x1 - slack),
        ):
            k = bisect_right(left, start) - 1
            if k >= 0 and right[k] >= stop:
                return True
        return False

    return [glyph for glyph in glyphs if not is_covered(glyph)]


def _is_mark(text: str) -> bool:
    """True for glyphs that belong to another letter: vowel points, joiners."""
    return bool(text) and all(
        _MARK_FORMS.match(char) is not None
        or (unicodedata.category(char) in ("Mn", "Me", "Cf") and char != _SOFT_HYPHEN)
        for char in text
    )


def _join_marks(glyphs: Sequence[Glyph]) -> list[Glyph]:
    """Add vowel points to the text of the right-to-left letter they belong to.

    They follow their letter in reading order, so they are drawn before it when
    the line is drawn from left to right.
    """
    forward = _is_drawn_left_to_right(glyphs)
    is_mark = [_is_mark(glyph.text) for glyph in glyphs]
    # The nearest glyphs before and after each position that are not marks.
    before: list[int | None] = []
    last = None
    for i, mark in enumerate(is_mark):
        before.append(last)
        last = last if mark else i
    after: list[int | None] = []
    last = None
    for i in range(len(glyphs) - 1, -1, -1):
        after.append(last)
        last = last if is_mark[i] else i
    after.reverse()

    joined: dict[int, str] = {}
    marks: set[int] = set()
    for i, glyph in enumerate(glyphs):
        if not is_mark[i]:
            continue
        for k in (after[i], before[i]) if forward else (before[i], after[i]):
            if (
                k is not None
                and (has_rtl(glyphs[k].text) or glyphs[k].text == "\0")
                and abs(glyph.baseline - glyphs[k].baseline) < 1.5 * glyphs[k].height
                and abs(glyph.x0 - glyphs[k].x0) < 1.5 * glyphs[k].height
            ):
                joined[k] = joined.get(k, "") + glyph.text
                marks.add(i)
                break
    for k, text in joined.items():
        glyphs[k].text += text
    return [glyph for i, glyph in enumerate(glyphs) if i not in marks]


def _is_drawn_left_to_right(glyphs: Iterable[Glyph]) -> bool:
    """Tell whether right-to-left letters are drawn in visual order."""
    rightward = leftward = 0
    previous = None
    for glyph in glyphs:
        if _is_mark(glyph.text):
            continue
        current = glyph if has_rtl(glyph.text) else None
        if previous and current and abs(previous.baseline - current.baseline) < 1:
            rightward += current.x0 > previous.x0
            leftward += current.x0 < previous.x0
        previous = current
    return rightward >= leftward


def _group_by_baseline(glyphs: Iterable[Glyph]) -> list[list[Glyph]]:
    """Group glyphs into lines, from top to bottom.

    Lines often mix a Hebrew or Arabic font with a Latin one, whose glyphs have
    another height and top, so lines are told apart by the baseline.
    """
    rows: list[list[Glyph]] = []
    for glyph in sorted(glyphs, key=lambda glyph: -glyph.baseline):
        if rows:
            first = rows[-1][0]
            limit = 0.25 * min(first.height, glyph.height)
            if first.baseline - glyph.baseline <= limit:
                rows[-1].append(glyph)
                continue
        rows.append([glyph])
    return rows


def _join_raised(rows: list[list[Glyph]]) -> list[list[Glyph]]:
    """Move superscripts and subscripts to the line that they touch."""
    for i, row in enumerate(rows):
        for other in (rows[i + 1 : i + 2], rows[i - 1 : i] if i > 0 else []):
            if not row or not other or not other[0]:
                continue
            line = other[0]
            height = max(glyph.height for glyph in line)
            if (
                max(glyph.height for glyph in row) > 0.9 * height
                or abs(row[0].baseline - line[0].baseline) > 0.6 * height
            ):
                continue
            left = sorted(glyph.x0 for glyph in line if not glyph.text.isspace())
            right = sorted(glyph.x1 for glyph in line if not glyph.text.isspace())
            stay: list[Glyph] = []
            for part in _split_at_gaps(row, 0.3 * height):
                start, end = part[0].x0, max(glyph.x1 for glyph in part)
                touches = _has_near(right, start, 0.2 * height) or _has_near(
                    left, end, 0.2 * height
                )
                (line if touches else stay).extend(part)
            row[:] = stay
    return [row for row in rows if row]


def _split_at_gaps(row: Iterable[Glyph], gap: float) -> list[list[Glyph]]:
    parts: list[list[Glyph]] = []
    for glyph in sorted(row, key=lambda glyph: glyph.x0):
        if parts and glyph.x0 - parts[-1][-1].x1 <= gap:
            parts[-1].append(glyph)
        else:
            parts.append([glyph])
    return parts


def _has_near(values: Sequence[float], value: float, distance: float) -> bool:
    k = bisect_right(values, value + distance) - 1
    return k >= 0 and values[k] >= value - distance


# Order within a line. `texts` are the glyphs of a line from left to right.


def _clean(text: str) -> str:
    """Replace shaped letter forms by the letters, and order vowel points."""
    if _PRESENTATION_FORMS.search(text):
        parts = []
        for char in text:
            if _PRESENTATION_FORMS.match(char):
                plain = unicodedata.normalize("NFKC", char)
                if _MARK_FORMS.match(char):
                    plain = plain.strip(" \u0640")
                char = plain
            parts.append(char)
        text = "".join(parts)
    return unicodedata.normalize("NFC", text) if has_rtl(text) else text


def _class(text: str) -> str:
    """R: right-to-left letter, L: left-to-right letter, D: digit, A: Arabic-Indic
    digit, S: separator inside a number, T: sign next to a number such as % or $,
    |: tab or wide gap, or "" (neutral)."""
    if _UNKNOWN.match(text):
        return ""
    classes = [unicodedata.bidirectional(char) for char in text]
    if "R" in classes or "AL" in classes:
        return "R"
    for bidi, cls in (("L", "L"), ("EN", "D"), ("AN", "A")):
        if bidi in classes:
            return cls
    first = classes[0] if classes else ""
    return {"ES": "S", "CS": "S", "ET": "T", "S": "|"}.get(first, "")


def _mark_numbers(texts: Sequence[str], classes: list[str]) -> None:
    """Extend the class of digits over whole numbers: 1,250.50, 12/03/2026, 50%."""
    size = len(texts)
    # Whether the last letter before each position, in reading order, is Arabic.
    after_arabic = [False] * size
    arabic = False
    for i in range(size - 1, -1, -1):
        after_arabic[i] = arabic
        if classes[i] in _STRONG:
            arabic = any(unicodedata.bidirectional(char) == "AL" for char in texts[i])
        elif classes[i] == "|":
            arabic = False

    for i in range(1, size - 1):
        if (
            classes[i] == "S"
            and classes[i - 1] in ("D", "A")
            and classes[i - 1] == classes[i + 1]
        ):
            # "+" and "-" do not join Arabic numbers (rule W4), and digits after
            # an Arabic letter count as such (rule W2).
            hyphen = unicodedata.bidirectional(texts[i][0]) == "ES"
            if not (hyphen and (after_arabic[i] or classes[i - 1] == "A")):
                classes[i] = classes[i - 1]
    for order in (range(1, size), range(size - 2, -1, -1)):
        for i in order:
            if classes[i] == "T" and classes[i - order.step] == "D":
                if not after_arabic[i]:
                    classes[i] = "D"

    # In right-to-left text a sign in front of a number is drawn on its right. If it
    # is on the left, the number was typed from left to right, on its own in a table
    # cell or as a phone number, or the sign follows the number: "18+", or "1-" for
    # a list item.
    has_rtl_text = "R" in classes
    rtl_on_left = False
    for i in range(size - 1):
        rtl_on_left = rtl_on_left or classes[i] == "R"
        if (
            texts[i] not in ("+", "-", "\u2212")
            or classes[i + 1] != "D"
            or not (i == 0 or texts[i - 1].isspace())
        ):
            continue
        end = i + 1
        while end < size and classes[end] == "D":
            end += 1
        if texts[i] == "+":
            phone = _phone_end(texts, classes, i)
            if phone > 0:
                classes[i:phone] = ["D"] * (phone - i)
                continue
        other_text = has_rtl_text if texts[i] == "+" else rtl_on_left
        if not other_text or not "".join(texts[i + 1 : end]).isdigit():
            classes[i] = "D"
    # The same for "6.1." at the start of a line.
    end = size
    while end > 0 and texts[end - 1].isspace():
        end -= 1
    if end > 1 and texts[end - 1] == "." and classes[end - 2] == "D":
        classes[end - 1] = "D"


def _phone_end(texts: Sequence[str], classes: Sequence[str], start: int) -> int:
    """End of a phone number such as "+1 (212) 555-0100", or 0 if it is not one."""
    end = digits = opened = 0
    for i in range(start + 1, min(len(texts), start + 30)):
        if classes[i] != "D" and texts[i] not in (" ", "-", "(", ")"):
            break
        digits += texts[i].isdigit()
        opened += (texts[i] == "(") - (texts[i] == ")")
        if texts[i].isdigit() and opened == 0:
            end = i + 1
    return end if digits >= 7 else 0


def _runs(
    classes: Sequence[str], strong: str, others: Sequence[str]
) -> list[tuple[int, int]]:
    """Longest spans that start and end with `strong` and contain no `others`."""
    runs: list[tuple[int, int]] = []
    start = end = -1
    for i, cls in enumerate(classes):
        if cls in others:
            if start >= 0:
                runs.append((start, end))
            start = -1
        elif cls == strong:
            start = i if start < 0 else start
            end = i + 1
    if start >= 0:
        runs.append((start, end))
    return runs


def _ltr_runs(texts: Sequence[str], classes: Sequence[str]) -> list[tuple[int, int]]:
    """Spans of right-to-left text that are read from left to right, apart from
    numbers on their own: "Claude Code", "Windows 11", "COVID-19", "f(x = 1)"."""
    runs = []
    for run in _runs(classes, "L", ("R", "A", "|")):
        for start, end in _split_run(texts, *run):
            # Each step can make room for another. The limit keeps the time linear.
            for _ in range(10):
                previous = (start, end)
                start, end = _with_brackets(texts, classes, start, end)
                end = _with_numbers_after(texts, classes, end)
                start = _with_number_before(texts, classes, start)
                if previous == (start, end):
                    break
            runs.append((start, end))
    return runs


def _is_attached_right(texts: Sequence[str], i: int) -> bool:
    """True for punctuation as in "two ,one": right-to-left text, as punctuation
    follows a word without a space."""
    return (
        texts[i] in _PUNCTUATION
        and (i == 0 or texts[i - 1].isspace())
        and i + 1 < len(texts)
        and not texts[i + 1].isspace()
        and texts[i + 1] not in _PUNCTUATION
    )


def _split_run(texts: Sequence[str], start: int, end: int) -> list[tuple[int, int]]:
    """Split "one) (two" and "one ,two": two terms, not one left-to-right phrase."""
    spans: list[tuple[int, int]] = []
    depth = 0
    closing = -1
    for i in range(start, end):
        if texts[i] in _CLOSING:
            closing = i if depth == 0 else -1
            depth = max(0, depth - 1)
        elif texts[i] in _OPENING:
            if closing >= 0:
                spans.append((start, closing))
                start = i + 1
                closing = -1
            else:
                depth += 1
        elif depth == 0 and texts[i] != "." and _is_attached_right(texts, i):
            spans.append((start, i - 1))
            start = i + 1
            closing = -1
        elif not texts[i].isspace():
            closing = -1
    return spans + [(start, end)]


def _with_brackets(
    texts: Sequence[str], classes: Sequence[str], start: int, end: int
) -> tuple[int, int]:
    """Grow a span by the brackets that close a pair whose other half is inside,
    and by what is between them, as in: Acme Ltd. ("Acme")."""
    opened: list[str] = []
    unopened: list[str] = []
    for text in texts[start:end]:
        if text in _OPENING:
            opened.append(text)
        elif text in _CLOSING:
            if opened and opened[-1].translate(_MIRROR) == text:
                opened.pop()
            else:
                unopened.append(text)
    i = end
    while opened and i < len(texts) and classes[i] not in ("R", "L", "A", "|"):
        if texts[i].translate(_MIRROR) == opened[-1]:
            opened.pop()
            end = i + 1
        elif texts[i] in _OPENING + _CLOSING:
            break
        i += 1
    unopened.reverse()
    i = start - 1
    while unopened and i >= 0 and classes[i] not in ("R", "L", "A", "|"):
        if texts[i].translate(_MIRROR) == unopened[-1]:
            unopened.pop()
            start = i
        elif texts[i] in _OPENING + _CLOSING:
            break
        i -= 1
    return start, end


def _with_numbers_after(texts: Sequence[str], classes: Sequence[str], end: int) -> int:
    """Grow a left-to-right span by all numbers on its right, bare or in brackets."""
    while True:
        new = _with_number_after(texts, classes, end)
        if new == end:
            new = _with_bracketed_number_after(texts, classes, end)
        if new == end:
            return end
        end = new


def _with_bracketed_number_after(
    texts: Sequence[str], classes: Sequence[str], end: int
) -> int:
    """Grow a left-to-right span by: f(2), arr[0], Smith (2018), Cohen et al. (2018)."""
    size = len(texts)
    i = end
    if i < size and texts[i] == ".":
        i += 1
    while i < size and texts[i] == " ":
        i += 1
    if i == size or texts[i] not in ("(", "["):
        return end
    closing = texts[i].translate(_MIRROR)
    stop = i + 1
    while stop < size and (classes[stop] in ("D", "S", "T") or texts[stop] in " ;"):
        stop += 1
    if stop == size or texts[stop] != closing or "D" not in classes[i:stop]:
        return end
    # "(1)" at the start of a right-to-left line is the number of a list item.
    number = "".join(texts[i + 1 : stop])
    at_start = all(text.isspace() for text in texts[stop + 1 :])
    if at_start and i > end and closing == ")" and re.fullmatch(r"\d{1,2}", number):
        return end
    return stop + 1


def _with_number_after(texts: Sequence[str], classes: Sequence[str], end: int) -> int:
    """Grow a left-to-right span by the number on its right, if there is one."""
    size = len(texts)
    i = end
    while i < size and classes[i] in _WEAK and texts[i] not in _OPENING + _CLOSING:
        if _is_attached_right(texts, i):
            return end
        i += 1
    if i == size or classes[i] != "D":
        return end
    stop = i
    while stop < size and classes[stop] == "D":
        stop += 1
    # A year or date with a prefix stays with it, as in the Hebrew for "in-2024
    # Microsoft". Other numbers do not, as in the Hebrew for "to-Windows 11".
    k = stop
    while k < size and classes[k] in _WEAK and not texts[k].isspace():
        k += 1
    if (
        k < size
        and classes[k] == "R"
        and any(text.isspace() for text in texts[end:i])
        and _DATE.fullmatch("".join(texts[i:stop]))
    ):
        return end
    return stop


def _with_number_before(
    texts: Sequence[str], classes: Sequence[str], start: int
) -> int:
    """Grow a left-to-right span by the number on its left, as in "365 days"."""
    i = start - 1
    while i >= 0 and classes[i] in _WEAK and texts[i] not in _OPENING + _CLOSING:
        if texts[i] in _PUNCTUATION and (i == 0 or texts[i - 1].isspace()):
            return start
        i -= 1
    if i < 0 or classes[i] != "D":
        return start
    while i >= 0 and classes[i] == "D":
        i -= 1
    k = i
    while k >= 0 and classes[k] in _WEAK and not texts[k].isspace():
        k -= 1
    return start if k >= 0 and classes[k] == "R" else i + 1


def _bracket_score(text: str) -> int:
    """How well the brackets fit the text: pairs, and "(word" but not "( word"."""
    opened: list[str] = []
    score = 0
    for i, char in enumerate(text):
        before = text[i - 1] if i > 0 else " "
        after = text[i + 1] if i + 1 < len(text) else " "
        if char in _OPENING:
            opened.append(char)
            score += before.isspace() and not after.isspace()
        elif char in _CLOSING:
            if opened and opened[-1].translate(_MIRROR) == char:
                opened.pop()
                score += 2
            score += not before.isspace() and not after.isalnum()
    return score


def _reverse(texts: Sequence[str]) -> tuple[str, str]:
    """Reading order of one right-to-left span given as it looks, left to right.

    Returns it with the brackets of right-to-left text mirrored, and as mapped.
    They are drawn mirrored. Most producers map the glyph to the shape that is
    drawn, but some map it to the character that was typed.
    """
    classes = [_class(text) for text in texts]
    _mark_numbers(texts, classes)
    forward = [cls in ("D", "A") for cls in classes]
    for start, end in _ltr_runs(texts, classes):
        forward[start:end] = [True] * (end - start)

    def build(mirror: bool) -> str:
        parts: list[str] = []
        i = len(texts)
        while i > 0:
            j = i - 1
            if forward[j]:
                while j > 0 and forward[j - 1]:
                    j -= 1
                parts.extend(texts[j:i])
            else:
                text = texts[j]
                mirror_it = mirror and len(text) == 1
                parts.append(text.translate(_MIRROR) if mirror_it else text)
            i = j
        return "".join(parts)

    return build(True), build(False)


def _is_rtl_line(texts: Sequence[str], rtl_page: bool, at_left: bool = False) -> bool:
    """Tell the base direction of a line from its looks.

    `at_left` is true for a line that starts at a left margin and does not end at
    a right margin."""
    classes = [_class(text) for text in texts]
    strong = [cls for cls in classes if cls in _STRONG]
    _mark_numbers(texts, classes)
    if not strong:
        return rtl_page
    # Punctuation follows a word without a space: on its right in a left-to-right
    # line, on its left in a right-to-left line. Within a phrase in the other
    # direction this says nothing about the line.
    inside = [False] * len(texts)
    for start, end in _ltr_runs(texts, classes) + _runs(classes, "R", ("L", "|")):
        inside[start:end] = [True] * (end - start)
    evidence = 0
    for i, text in enumerate(texts):
        if inside[i] or classes[i] == "D":
            continue
        space_before = i == 0 or texts[i - 1].isspace()
        space_after = i + 1 == len(texts) or texts[i + 1].isspace()
        if text in _PUNCTUATION:
            evidence += space_before - space_after
        elif text in _BULLETS:
            on_right = all(text.isspace() for text in texts[i + 1 :])
            on_left = all(text.isspace() for text in texts[:i])
            evidence += on_right - on_left
    if "R" not in strong:
        signs_first = _SIGN_FIRST.fullmatch("".join(texts)) is not None
        return rtl_page and (evidence > 0 or (evidence == 0 and signs_first))
    # The words do not need to be in reading order to be counted.
    rtl, ltr = count_words("".join(texts))
    if rtl_page:
        if evidence < 0:
            first = next(cls for cls in classes if cls in ("R", "L", "D"))
            return first == "R" and ltr <= 3 * rtl
        return evidence > 0 or ltr <= 3 * rtl or strong[0] == "R" or strong[-1] == "R"
    return evidence > 0 or (evidence == 0 and rtl > ltr and not at_left)


class LineReader:
    """Puts the glyphs of the lines of one page into reading order.

    Args:
        lines: All lines of the page, or its words, each from left to right. They
            tell how the page is written.
        is_gap: Whether the distance between two neighbors stands for a space.
    """

    def __init__(
        self,
        lines: Iterable[Sequence[Glyph]],
        is_gap: Callable[[Glyph, Glyph], bool],
    ) -> None:
        lines = list(lines)
        self._is_gap = is_gap
        text = "".join(glyph.text for line in lines for glyph in line)
        self._twins: dict[int, str] = {}
        if not _NOT_ARABIC.search(text):
            self._twins = _ARABIC_TWINS
        elif not _NOT_PERSIAN.search(text) and not _ARABIC_ONLY_DIGITS.search(text):
            self._twins = _PERSIAN_TWINS
        if self._twins and (
            _NOT_URDU.search(unicodedata.normalize("NFKC", text))
            or any(_has_misplaced_heh(line) for line in lines)
        ):
            self._twins = {**self._twins, **_HEH_TWINS}
        rtl = ltr = mirrored = as_mapped = 0
        for line in lines:
            texts = self._texts(line)
            counts = count_words("".join(texts))
            rtl += counts[0]
            ltr += counts[1]
            for candidates in self._spans(texts, rtl_page=True):
                mirrored += _bracket_score(candidates[0])
                as_mapped += _bracket_score(candidates[-1])
        # Whether the page is laid out from right to left. It decides the order
        # of columns, and the direction of lines that tell nothing themselves. Names
        # and terms can outnumber the words of the main language, so unless the
        # words are clear, the margins decide.
        self._left, self._right = _margins(lines)
        self.rtl = rtl > 0 and rtl >= ltr
        if rtl > 0 and ltr <= 5 * rtl <= 25 * ltr:
            aligned_left, aligned_right = (
                sum(count for count in edges.values() if count >= 3)
                for edges in (self._left, self._right)
            )
            if self.rtl:
                self.rtl = aligned_left <= 2 * aligned_right
            else:
                self.rtl = aligned_right > 2 * aligned_left
        self._mirrored = mirrored >= as_mapped

    def is_rtl_paragraph(self, lines: Sequence[Sequence[Glyph]]) -> bool:
        """Main direction of a paragraph with right-to-left text."""
        if self.rtl:
            return True
        rtl, ltr = count_words(" ".join("".join(self._texts(line)) for line in lines))
        if rtl <= ltr:
            return False
        if len(lines) == 1:
            return not self._is_at_left(lines[0])
        left, right = (max(edges.values()) for edges in _margins(lines))
        return left <= right

    def _is_at_left(self, line: Sequence[Glyph]) -> bool:
        """True if a line shares its left edge with others, but not its right."""
        left, right = (next(iter(edges), 0) for edges in _margins([line]))
        return (
            sum(self._left[left + i] for i in (-1, 0, 1)) >= 2
            and sum(self._right[right + i] for i in (-1, 0, 1)) < 3
        )

    def read(self, glyphs: Sequence[Glyph], rtl: bool | None = None) -> str:
        """Reading order of one line, whose glyphs may come in any order.

        `rtl` overrides the main direction of the page, for a paragraph.
        """
        if rtl is None:
            rtl = self.rtl
        at_left = not rtl and self._is_at_left(glyphs)
        spans = self._spans(self._texts(glyphs), rtl, at_left)
        parts: list[str] = []
        for candidates in spans:
            mirrored, as_mapped = candidates[0], candidates[-1]
            difference = _bracket_score(mirrored) - _bracket_score(as_mapped)
            use_mirrored = difference > 0 or (difference == 0 and self._mirrored)
            parts.append(mirrored if use_mirrored else as_mapped)
        return "".join(parts).replace("\t", " ")

    def _texts(self, glyphs: Sequence[Glyph]) -> list[str]:
        """Texts from left to right, with a space or, if wide, a tab in the gaps."""
        texts: list[str] = []
        previous = None
        for glyph in sorted(glyphs, key=lambda glyph: glyph.x0 + glyph.x1):
            text = glyph.text.replace(_SOFT_HYPHEN, "-").translate(self._twins)
            text = _clean(_BIDI_CONTROLS.sub("", text))
            if not text:
                continue
            if previous is not None:
                wide = glyph.x0 - previous.x1 > 2 * max(glyph.height, previous.height)
                spaced = previous.text.isspace() or text.isspace()
                if wide or (self._is_gap(previous, glyph) and not spaced):
                    texts.append("\t" if wide else " ")
            texts.append(text)
            previous = glyph
        return texts

    def _spans(
        self, texts: Sequence[str], rtl_page: bool, at_left: bool = False
    ) -> list[tuple[str, ...]]:
        """Parts of a line in reading order. Right-to-left parts have two
        candidates, see _reverse()."""
        is_rtl = _is_rtl_line(texts, rtl_page, at_left)
        if "\t" in texts:
            # Columns. Each has its own direction.
            columns: list[list[str]] = [[]]
            for text in texts:
                if text == "\t":
                    columns.append([])
                elif columns[-1] or not text.isspace():
                    columns[-1].append(text)
            for column in columns:
                while column and column[-1].isspace():
                    column.pop()
            columns = [column for column in columns if column]
            if is_rtl or (rtl_page and has_rtl("".join(texts))):
                columns.reverse()
            parts: list[tuple[str, ...]] = []
            for column in columns:
                parts += [("\t",)] if parts else []
                parts += self._spans(column, is_rtl or rtl_page, at_left)
            return parts
        if is_rtl:
            return [_reverse(texts)]
        # A left-to-right line: only its right-to-left parts are out of order.
        classes = [_class(text) for text in texts]
        spans: list[tuple[str, ...]] = []
        position = 0
        for start, end in _runs(classes, "R", ("L", "|")):
            start, end = _with_brackets(texts, classes, start, end)
            spans.append(("".join(texts[position:start]),))
            spans.append(_reverse(texts[start:end]))
            position = end
        spans.append(("".join(texts[position:]),))
        return spans


def _has_misplaced_heh(line: Sequence[Glyph]) -> bool:
    """True if heh doachashmee stands where only the common heh can."""
    previous = " "
    for glyph in reversed(line):
        text = unicodedata.normalize("NFKC", glyph.text)
        if text[:1] == "\u06be" and previous not in _BEFORE_HEH_DOACHASHMEE:
            return True
        previous = text[:1] or " "
    return False


def _margins(
    lines: Iterable[Sequence[Glyph]],
) -> tuple[Counter[int], Counter[int]]:
    """Count the lines by their left and by their right edge."""
    left: Counter[int] = Counter()
    right: Counter[int] = Counter()
    for line in lines:
        visible = [glyph for glyph in line if not glyph.text.isspace()]
        if visible:
            left[round(min(glyph.x0 for glyph in visible))] += 1
            right[round(max(glyph.x1 for glyph in visible))] += 1
    return left, right
