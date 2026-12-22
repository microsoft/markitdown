"""
Checks for the math formulas in an OCR reply.

Every $...$ and $$...$$ formula is checked for LaTeX syntax, drawn back into a
picture with matplotlib's mathtext, and sent to the OCR model together with the
original image, which confirms that each drawing shows what the image shows or
gives a corrected formula. Corrections are checked again, up to
MAX_REPAIR_ROUNDS times; formulas that never match are marked in the text.
"""

import base64
import io
import re
import warnings
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# A formula that still does not match after this many repairs is marked rather
# than repaired again, so an image with math costs at most
# MAX_REPAIR_ROUNDS + 2 model calls (the OCR call plus one check per round).
MAX_REPAIR_ROUNDS = 2
UNVERIFIED_NOTE = "[unverified formula]"

# Replies with more formulas than this are left unchecked (with a warning), to
# keep every check to a single request of reasonable size.
_MAX_FORMULAS = 100
# A correction must share at least this much with the formula it corrects
# (difflib ratio, ignoring whitespace) to be used.
_MIN_SIMILARITY = 0.4
# Longer formulas, and those too long to read once shrunk to the row width, are
# checked from their LaTeX instead of a drawing.
_MAX_DRAWN_LENGTH = 1000
_MAX_ROW_WIDTH = 2000
_MIN_ROW_HEIGHT = 40
_FONT_SIZE = 24
_DPI = 150
_MAX_SHEET_HEIGHT = 4000
_PADDING = 12
_LABEL_SIZE = 34

_CODE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)
_BLANK_LINE = re.compile(r"\n[ \t\r]*\n")
_CONTROL_WORD = re.compile(r"\\([A-Za-z]+)")
_ENVIRONMENT = re.compile(r"\s*\{([^{}]*)\}")
_TEXT_COMMAND = re.compile(r"\\(?:text|textrm|textit|textbf|mbox)\s*\{")
_MATH_LIKE = re.compile(r"\\[A-Za-z]|[\^_{=]")
_VERDICT = re.compile(
    r"^[^\w\n]*(?:formula\b[^\w\n]*)?(\d+)\b[^\w\n]*(MATCH|FIX)(?:ES|ED)?\b"
    r"\**[ \t]*[:–—]?[ \t]*(.*)$",
    re.IGNORECASE | re.MULTILINE,
)

# mathtext covers only part of LaTeX. These spellings draw the same thing in a
# form it understands; size hints are dropped, as size is not compared.
_DRAWING_ALIASES = {
    "le": r"\leq",
    "ge": r"\geq",
    "lt": "<",
    "gt": ">",
    "gets": r"\leftarrow",
    "land": r"\wedge",
    "lor": r"\vee",
    "lnot": r"\neg",
    "iff": r"\Leftrightarrow",
    "implies": r"\Rightarrow",
    "dotsc": r"\dots",
    "dotsb": r"\dots",
    "tfrac": r"\frac",
    "cfrac": r"\frac",
    "textbf": r"\mathbf",
    "textit": r"\mathit",
    "mbox": r"\text",
}
_DRAWING_IGNORED = set(
    "displaystyle textstyle scriptstyle limits nolimits "
    "big Big bigg Bigg bigl bigr Bigl Bigr biggl biggr Biggl Biggr".split()
)

_CHECK_PROMPT = (
    "The first image is the original. A transcription of it wrote the formulas "
    "below in LaTeX, numbered [1] to [{count}], each with the text around it. "
    "{drawn}Check each formula against the original at that place. It matches "
    "only if it shows exactly what the original shows: every letter, digit, "
    "symbol, sign, subscript, superscript, fraction, root and bracket. Ignore "
    "differences in font, size and spacing.\n\n"
    "{formulas}\n\n"
    "Reply with one line for each formula from 1 to {count}, in order, and "
    "nothing else, in this form:\n"
    "1: MATCH\n"
    "2: FIX: <the correct LaTeX for formula 2, on one line, without $ signs>"
)
_DRAWN = (
    "The second image shows them drawn back from that LaTeX, with the same "
    "numbers: compare each drawing with the original. "
)


@dataclass
class _Formula:
    """A formula found in the reply; start and end include its delimiters."""

    start: int
    end: int
    display: bool
    latex: str
    changed: bool = False
    unverified: bool = False

    @property
    def error(self) -> str | None:
        return latex_error(self.latex)


def find_formulas(text: str) -> list[_Formula]:
    """Find $...$ and $$...$$ formulas, following Pandoc's rules for dollar math.

    An inline formula's opening $ must be followed by a non-space, and its closing
    $ must follow a non-space and not be followed by a digit, so prices such as
    "$5 and $10" stay text. No formula continues past a blank line, \\$ is a
    literal dollar sign, and code spans are skipped. A $$ without a partner, an
    empty $$$$ and runs of three or more $ are left as text.
    """
    return _scan(text)[0]


def _scan(text: str) -> tuple[list[_Formula], int]:
    """Return the formulas, and how many unclosed $$ are followed by math."""
    code = [match.span() for match in _CODE.finditer(text)]
    formulas: list[_Formula] = []
    unclosed = 0
    i = 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] != "$":
            i += 1
            continue
        code_end = next((end for start, end in code if start <= i < end), None)
        if code_end is not None:
            i = code_end
            continue
        run = _dollar_run(text, i)
        # A formula ends within its paragraph, before any code span.
        next_code = next((start for start, _ in code if start > i), len(text))
        limit = min(_paragraph_end(text, i), next_code)
        formula = None
        if run == 1:
            formula = _inline_formula(text, i, limit)
        elif run == 2:
            formula = _display_formula(text, i, limit)
            if formula is None and _MATH_LIKE.search(text, i + 2, limit):
                unclosed += 1
        if formula is None:
            i += run
        else:
            formulas.append(formula)
            i = formula.end
    return formulas, unclosed


def _dollar_run(text: str, i: int) -> int:
    end = i
    while end < len(text) and text[end] == "$":
        end += 1
    return end - i


def _paragraph_end(text: str, i: int) -> int:
    blank_line = _BLANK_LINE.search(text, i)
    return blank_line.start() if blank_line else len(text)


def _skip_command(text: str, i: int) -> int:
    """Index after the backslash command at i, including a \\text{...} argument."""
    text_end = _text_argument_end(text, i)
    return text_end if text_end is not None else i + 2


def _text_argument_end(text: str, i: int) -> int | None:
    """If a \\text{...} command starts at i, the index after its closing brace.

    Text inside it may contain $ (math inside text), so it is skipped as a whole.
    """
    command = _TEXT_COMMAND.match(text, i)
    if command is None:
        return None
    depth, j = 1, command.end()
    while j < len(text) and depth:
        if text[j] == "\\":
            j += 2
            continue
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        j += 1
    return j if depth == 0 else None


def _display_formula(text: str, start: int, limit: int) -> _Formula | None:
    body = start + 2
    i = body
    while i < limit:
        if text[i] == "\\":
            i = _skip_command(text, i)
        elif text[i] == "$":
            run = _dollar_run(text, i)
            if run == 2:
                latex = text[body:i].strip()
                return _Formula(start, i + 2, True, latex) if latex else None
            i += run
        else:
            i += 1
    return None


def _inline_formula(text: str, start: int, limit: int) -> _Formula | None:
    i = start + 1
    if i >= limit or text[i].isspace():
        return None
    while i < limit:
        if text[i] == "\\":
            i = _skip_command(text, i)
        elif text[i].isspace():
            gap_end = i
            while gap_end < limit and text[gap_end].isspace():
                gap_end += 1
            if text.startswith("$", gap_end):
                return None  # a $ after a space cannot close a formula
            i = gap_end
        elif text[i] == "$":
            following = text[i + 1 : i + 2]
            if following == "$" or (following and following in "0123456789"):
                return None
            return _Formula(start, i + 1, False, text[start + 1 : i])
        else:
            i += 1
    return None


def latex_error(latex: str) -> str | None:
    """Return the first LaTeX syntax error in a formula body, or None.

    Checks braces, \\begin/\\end pairs, \\left/\\right pairs and their nesting,
    and that the formula is not empty and contains no unescaped $ (outside
    \\text{...}).
    """
    if not latex.strip():
        return "the formula is empty"
    open_groups: list[str] = []
    i = 0
    while i < len(latex):
        char = latex[i]
        if char == "\\":
            text_end = _text_argument_end(latex, i)
            if text_end is not None:
                i = text_end
                continue
            word = _CONTROL_WORD.match(latex, i)
            if word is None:
                if i + 1 == len(latex):
                    return "the formula ends with a lone backslash"
                i += 2  # a control symbol such as \{ or \\
                continue
            name, i = word.group(1), word.end()
            if name in ("begin", "end"):
                environment = _ENVIRONMENT.match(latex, i)
                if environment is None:
                    return f"\\{name} has no environment name"
                i = environment.end()
                name_in_braces = "{" + environment.group(1).strip() + "}"
                if name == "begin":
                    open_groups.append(f"\\begin{name_in_braces}")
                elif open_groups and open_groups[-1] == f"\\begin{name_in_braces}":
                    open_groups.pop()
                else:
                    return (
                        f"\\end{name_in_braces} has no matching \\begin{name_in_braces}"
                    )
            elif name == "left":
                open_groups.append("\\left")
            elif name == "right":
                if not open_groups or open_groups[-1] != "\\left":
                    return "\\right has no matching \\left"
                open_groups.pop()
            continue
        if char == "{":
            open_groups.append("{")
        elif char == "}":
            if not open_groups or open_groups[-1] != "{":
                return "a closing } has no matching {"
            open_groups.pop()
        elif char == "$":
            return "the formula contains an unescaped $"
        i += 1
    if open_groups:
        unclosed = open_groups[-1]
        if unclosed == "{":
            return "a { is never closed"
        if unclosed == "\\left":
            return "\\left has no matching \\right"
        return f"{unclosed} has no matching \\end"
    return None


def verify_formulas(
    client: Any, model: str, image_url: str, text: str
) -> tuple[str, list[str]]:
    """Check every formula in an OCR reply against its image.

    Returns the text, with corrected formulas and any that could not be verified
    marked with UNVERIFIED_NOTE, and warnings in plain words. Never raises for a
    failed check: the transcription is always kept.
    """
    formulas, unclosed = _scan(text)
    notes: list[str] = []
    if unclosed:
        notes.append(
            f"Found {unclosed} $$ without a closing $$; the math after it was left "
            "as written and not checked."
        )
    if not formulas:
        return text, notes
    if len(formulas) > _MAX_FORMULAS:
        notes.append(
            f"Found {len(formulas)} formulas, more than the {_MAX_FORMULAS} checked "
            "per image, so they were not checked."
        )
        return text, notes

    pending = formulas
    redraw = True
    failure = None
    for _round in range(MAX_REPAIR_ROUNDS + 1):
        sheet, drawn = None, set()
        if redraw:
            try:
                sheet, drawn = _draw_sheet(pending)
            except ImportError:
                redraw = False
                notes.append(
                    "Formulas were checked from their LaTeX without being redrawn: "
                    "install markitdown-ocr[math] (matplotlib) for the redraw check."
                )
            except Exception as exc:  # a broken drawing setup must not cost the text
                redraw = False
                notes.append(
                    f"Formulas could not be redrawn ({exc}) and were checked from "
                    "their LaTeX."
                )
        prompt = _check_prompt(text, pending, drawn)
        try:
            images = [image_url] + ([sheet] if sheet else [])
            verdicts = _parse_verdicts(_ask(client, model, prompt, images))
        except Exception as exc:  # keep the transcription if a check call fails
            failure = exc
            break
        on_page = {_squash(formula.latex) for formula in formulas}
        mismatched = []
        for number, formula in enumerate(pending, 1):
            correction = verdicts.get(number, "")
            if correction and _squash(correction) == _squash(formula.latex):
                correction = None  # the "correct" LaTeX is what it already is
            if correction is None and not formula.error:
                continue  # matches the image
            mismatched.append(formula)
            if _usable(correction, formula.latex, on_page):
                formula.latex = correction
                formula.changed = True
        pending = mismatched
        if not pending:
            break

    for formula in pending:
        formula.unverified = True
    if pending and failure is not None:
        notes.append(
            f"The formula check failed ({failure}); {len(pending)} formula(s) are "
            f"marked {UNVERIFIED_NOTE}."
        )
    elif pending:
        notes.append(
            f"{len(pending)} formula(s) still did not match the image after "
            f"{MAX_REPAIR_ROUNDS} repair rounds and are marked {UNVERIFIED_NOTE}."
        )
    return _rebuild(text, formulas), notes


def _check_prompt(text: str, formulas: list[_Formula], drawn: set[int]) -> str:
    lines = []
    for number, formula in enumerate(formulas, 1):
        error = formula.error
        if error:
            status = f"  (LaTeX error: {error}; it needs a FIX)"
        elif number in drawn:
            status = ""
        else:
            status = "  (could not be drawn: check this LaTeX)"
        before = " ".join(text[max(0, formula.start - 60) : formula.start].split())
        after = " ".join(text[formula.end : formula.end + 60].split())
        lines.append(
            f"[{number}] {' '.join(formula.latex.split())}{status}\n"
            f'    in: "...{before} [{number}] {after}..."'
        )
    return _CHECK_PROMPT.format(
        count=len(formulas),
        drawn=_DRAWN if drawn else "",
        formulas="\n".join(lines),
    )


def _ask(client: Any, model: str, prompt: str, image_urls: list[str]) -> str:
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    content.extend(
        {"type": "image_url", "image_url": {"url": url}} for url in image_urls
    )
    response = client.chat.completions.create(
        model=model, messages=[{"role": "user", "content": content}]
    )
    reply = response.choices[0].message.content
    return reply if isinstance(reply, str) else ""


def _parse_verdicts(reply: str) -> dict[int, str | None]:
    """Map each formula number to None (it matches) or its correction."""
    verdicts: dict[int, str | None] = {}
    for match in _VERDICT.finditer(reply):
        number = int(match.group(1))
        if number not in verdicts:
            matches = match.group(2).upper() == "MATCH"
            verdicts[number] = None if matches else _clean(match.group(3))
    return verdicts


def _clean(correction: str) -> str:
    """The LaTeX in a FIX, without quoting such as `...`, **...** or $...$."""
    correction = correction.strip()
    quoted = re.search(r"`([^`]+)`", correction)
    if quoted:
        correction = quoted.group(1).strip()
    if (
        len(correction) > 4
        and correction.startswith("**")
        and correction.endswith("**")
    ):
        correction = correction[2:-2].strip()
    for opener, closer in (("$$", "$$"), ("$", "$"), ("\\(", "\\)"), ("\\[", "\\]")):
        if correction.startswith(opener):
            end = correction.find(closer, len(opener))
            if end > len(opener):
                correction = correction[len(opener) : end]
            break
    return " ".join(correction.split())


def _usable(correction: str | None, latex: str, on_page: set[str]) -> bool:
    """Whether a correction may replace a formula's LaTeX.

    It must have valid syntax. OCR slips are local (a digit, a sign, a missing
    factor), so a correction that copies another formula, or shares little with
    this one, most likely belongs to a different formula, and is not used: the
    formula keeps its LaTeX and is marked if it never matches.
    """
    if not correction or latex_error(correction) or _squash(correction) in on_page:
        return False
    similarity = SequenceMatcher(
        None, _squash(correction), _squash(latex), autojunk=False
    ).ratio()
    return similarity >= _MIN_SIMILARITY


def _squash(latex: str) -> str:
    """LaTeX with whitespace removed, to compare two spellings of a formula."""
    return "".join(latex.split())


def _rebuild(text: str, formulas: list[_Formula]) -> str:
    parts = []
    position = 0
    for formula in formulas:
        parts.append(text[position : formula.start])
        if not formula.changed:
            parts.append(text[formula.start : formula.end])
        elif formula.display:
            original = text[formula.start + 2 : formula.end - 2]
            # Keep the line breaks that surrounded the original display formula.
            lead = original[: len(original) - len(original.lstrip())]
            trail = original[len(original.rstrip()) :]
            parts.append(f"$${lead}{formula.latex}{trail}$$")
        else:
            parts.append(f"${formula.latex}$")
        if formula.unverified:
            parts.append(f" {UNVERIFIED_NOTE}")
        position = formula.end
    parts.append(text[position:])
    return "".join(parts)


def _for_drawing(latex: str) -> str:
    def replace(match: re.Match) -> str:
        name = match.group(1)
        if name in _DRAWING_IGNORED:
            return ""
        return _DRAWING_ALIASES.get(name, match.group(0))

    return " ".join(_CONTROL_WORD.sub(replace, latex).split())


def _draw_formula(latex: str) -> Image.Image | None:
    """Draw a formula with matplotlib's mathtext, or None if it cannot be drawn.

    Raises ImportError when matplotlib is not installed.
    """
    from matplotlib.font_manager import FontProperties
    from matplotlib.mathtext import math_to_image

    if len(latex) > _MAX_DRAWN_LENGTH:
        return None
    output = io.BytesIO()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            math_to_image(
                f"${_for_drawing(latex)}$",
                output,
                prop=FontProperties(size=_FONT_SIZE),
                dpi=_DPI,
                format="png",
            )
    except Exception:  # mathtext does not support this formula
        return None
    output.seek(0)
    with Image.open(output) as drawing:
        rgba = drawing.convert("RGBA")
    image = Image.new("RGB", rgba.size, "white")
    image.paste(rgba, mask=rgba)
    if image.width > _MAX_ROW_WIDTH:
        height = round(image.height * _MAX_ROW_WIDTH / image.width)
        if height < _MIN_ROW_HEIGHT:
            return None  # too small to read once shrunk to fit
        image = image.resize((_MAX_ROW_WIDTH, height))
    return image


def _draw_sheet(formulas: list[_Formula]) -> tuple[str | None, set[int]]:
    """Draw the formulas into one image, labelled [1], [2], ... in list order.

    Formulas with a syntax error are left out. Returns the image as a PNG data
    URI (None if nothing could be drawn) and the numbers of the formulas it
    shows. Raises ImportError without matplotlib.
    """
    font = ImageFont.load_default(size=_LABEL_SIZE)
    label_width = round(font.getlength(f"[{len(formulas)}]")) + 2 * _PADDING
    rows: list[tuple[int, Image.Image, int]] = []
    height = 0
    for number, formula in enumerate(formulas, 1):
        image = None if formula.error else _draw_formula(formula.latex)
        if image is None:
            continue
        row_height = max(image.height, _LABEL_SIZE) + 2 * _PADDING
        if height + row_height > _MAX_SHEET_HEIGHT:
            break
        rows.append((number, image, row_height))
        height += row_height
    if not rows:
        return None, set()

    width = label_width + max(image.width for _, image, _ in rows) + _PADDING
    sheet = Image.new("RGB", (width, height), "white")
    pen = ImageDraw.Draw(sheet)
    top = 0
    for number, image, row_height in rows:
        label_top = top + (row_height - _LABEL_SIZE) // 2
        pen.text((_PADDING, label_top), f"[{number}]", fill="black", font=font)
        sheet.paste(image, (label_width, top + (row_height - image.height) // 2))
        top += row_height
        pen.line([(0, top - 1), (width, top - 1)], fill=(190, 190, 190))
    output = io.BytesIO()
    sheet.save(output, format="PNG")
    data = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/png;base64,{data}", {number for number, _, _ in rows}
