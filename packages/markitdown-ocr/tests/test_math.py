"""Math formulas in OCR replies: LaTeX prompt, syntax check, redraw, match, repair.

Every test uses a scripted stand-in for the OpenAI client, so the suite runs
offline with no key. Drawing is replaced by a stub, except in the tests marked
as needing matplotlib (the markitdown-ocr[math] extra).
"""

import base64
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from markitdown import MarkItDown, StreamInfo
from markitdown_ocr import LLMVisionOCRService, PdfConverterWithOCR
from markitdown_ocr import _math, _ocr_service
from markitdown_ocr._math import UNVERIFIED_NOTE, find_formulas, latex_error
from markitdown_ocr._plugin import register_converters

from ._ocr_helpers import _png

MODEL = "vision-model"
QUADRATIC = r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}"
TEST_DATA_DIR = Path(__file__).parent / "ocr_test_data"


class ScriptedClient:
    """Answers chat.completions.create calls from a script and records them."""

    def __init__(self, *replies: str | Exception) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **request: Any) -> Any:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        message = SimpleNamespace(content=reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _prompt(request: dict[str, Any]) -> str:
    return request["messages"][0]["content"][0]["text"]


def _images(request: dict[str, Any]) -> list[str]:
    return [part["image_url"]["url"] for part in request["messages"][0]["content"][1:]]


def _ocr(client: ScriptedClient, **options: Any) -> Any:
    service = LLMVisionOCRService(client, MODEL, **options)
    return service.extract_text(io.BytesIO(_png()))


@pytest.fixture
def drawn(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace matplotlib drawing with a stub that records what was drawn."""
    seen: list[str] = []

    def draw(latex: str) -> Image.Image:
        seen.append(latex)
        return Image.new("RGB", (60, 20), "white")

    monkeypatch.setattr(_math, "_draw_formula", draw)
    return seen


# The prompt


def test_default_prompt_asks_for_latex_formulas(drawn: list[str]) -> None:
    client = ScriptedClient("Plain text.")
    _ocr(client)
    prompt = _prompt(client.requests[0])
    assert "LaTeX" in prompt
    assert "$...$" in prompt and "$$...$$" in prompt


@pytest.mark.parametrize("where", ["service", "call", "plugin"])
def test_custom_prompt_is_sent_unchanged(where: str, drawn: list[str]) -> None:
    custom = "Extract all text from this image, preserving table structure."
    client = ScriptedClient("Plain text.")
    if where == "service":
        service = LLMVisionOCRService(client, MODEL, default_prompt=custom)
        service.extract_text(io.BytesIO(_png()))
    elif where == "call":
        service = LLMVisionOCRService(client, MODEL)
        service.extract_text(io.BytesIO(_png()), prompt=custom)
    else:
        md = MarkItDown(enable_builtins=False)
        register_converters(md, llm_client=client, llm_model=MODEL, llm_prompt=custom)
        md._converters[0].converter.ocr_service.extract_text(io.BytesIO(_png()))
    assert _prompt(client.requests[0]) == custom


# Replies without math, and the checks switched off


@pytest.mark.parametrize(
    "text",
    [
        "Plain text with no formulas.",
        "Total: $5 and $10, due by 1 May.",
        "Escaped \\$3 and a range of $5-$10.",
        "Shell: `echo $HOME$PATH` stays code.",
    ],
)
def test_text_without_math_is_unchanged_and_costs_one_call(
    text: str, drawn: list[str]
) -> None:
    client = ScriptedClient(text)
    result = _ocr(client)
    assert result.text == text
    assert result.warnings == []
    assert len(client.requests) == 1
    assert drawn == []


def test_checks_switched_off_make_one_call(drawn: list[str]) -> None:
    client = ScriptedClient("Energy: $E = mc^3$.")
    result = _ocr(client, verify_math=False)
    assert result.text == "Energy: $E = mc^3$."
    assert len(client.requests) == 1
    assert drawn == []


def test_plugin_option_switches_the_checks_off() -> None:
    for options, expected in (({}, True), ({"ocr_verify_math": False}, False)):
        md = MarkItDown(enable_builtins=False)
        register_converters(md, llm_client=ScriptedClient(), llm_model=MODEL, **options)
        services = [item.converter.ocr_service for item in md._converters]
        assert [service.verify_math for service in services] == [expected] * 4


# Redraw and match


def test_check_sends_original_image_and_drawings_to_the_same_model(
    drawn: list[str],
) -> None:
    reply = f"Roots:\n$${QUADRATIC}$$\nand $E = mc^2$."
    client = ScriptedClient(reply, "1: MATCH\n2: MATCH")
    result = _ocr(client)

    assert result.text == reply
    assert result.warnings == []
    assert len(client.requests) == 2
    check = client.requests[1]
    assert check["model"] == MODEL
    assert "max_tokens" not in check
    page, sheet = _images(check)
    assert page == _images(client.requests[0])[0]
    with Image.open(io.BytesIO(base64.b64decode(sheet.split(",", 1)[1]))) as image:
        assert image.format == "PNG"
    assert drawn == [QUADRATIC, "E = mc^2"]
    # Each formula is listed with its number, its LaTeX and the text around it.
    prompt = _prompt(check)
    assert "numbered [1] to [2]" in prompt and "drawn back" in prompt
    assert f'[1] {QUADRATIC}\n    in: "...Roots: [1] and $E = mc^2$...."' in prompt
    assert f'[2] E = mc^2\n    in: "...Roots: $${QUADRATIC}$$ and [2] ...."' in prompt


def test_formula_that_cannot_be_drawn_is_checked_from_its_latex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_math, "_draw_formula", lambda latex: None)
    client = ScriptedClient(
        r"Matrix $\begin{pmatrix} a \\ b \end{pmatrix}$.", "1: MATCH"
    )
    result = _ocr(client)
    assert result.text == r"Matrix $\begin{pmatrix} a \\ b \end{pmatrix}$."
    check = client.requests[1]
    assert len(_images(check)) == 1
    assert "drawn back" not in _prompt(check)
    assert (
        r"[1] \begin{pmatrix} a \\ b \end{pmatrix}  (could not be drawn: check this "
        "LaTeX)" in _prompt(check)
    )


def test_without_matplotlib_formulas_are_checked_from_their_latex(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(latex: str) -> None:
        raise ImportError("No module named 'matplotlib'")

    monkeypatch.setattr(_math, "_draw_formula", missing)
    client = ScriptedClient("Energy: $E = mc^2$.", "1: MATCH")
    with pytest.warns(RuntimeWarning, match=r"markitdown-ocr\[math\]"):
        result = _ocr(client)
    assert result.text == "Energy: $E = mc^2$."
    assert len(result.warnings) == 1
    check = client.requests[1]
    assert len(_images(check)) == 1
    assert "[1] E = mc^2  (could not be drawn: check this LaTeX)" in _prompt(check)


# Repair


def test_mismatch_is_repaired_and_checked_again(drawn: list[str]) -> None:
    client = ScriptedClient(
        "Energy: $E = mc^3$, and $a + b$.",
        "1: FIX: E = mc^2\n2: MATCH",
        "1: MATCH",
    )
    result = _ocr(client)
    assert result.text == "Energy: $E = mc^2$, and $a + b$."
    assert result.warnings == []
    assert len(client.requests) == 3
    # Only the corrected formula is drawn and checked again.
    assert drawn == ["E = mc^3", "a + b", "E = mc^2"]
    second_check = _prompt(client.requests[2])
    assert "[1] E = mc^2\n" in second_check and "[2]" not in second_check


def test_repaired_display_formula_keeps_its_lines(drawn: list[str]) -> None:
    misread = QUADRATIC.replace("4ac", "4c")
    client = ScriptedClient(
        f"Roots:\n$$\n{misread}\n$$\nDone.", f"1: FIX: {QUADRATIC}", "1: MATCH"
    )
    assert _ocr(client).text == f"Roots:\n$$\n{QUADRATIC}\n$$\nDone."


def test_syntax_error_is_repaired_without_drawing_the_broken_formula(
    drawn: list[str],
) -> None:
    client = ScriptedClient(
        r"Ratio $\frac{a}{b$ here.", r"1: FIX: \frac{a}{b}", "1: MATCH"
    )
    result = _ocr(client)
    assert result.text == r"Ratio $\frac{a}{b}$ here."
    first_check = client.requests[1]
    assert (
        r"[1] \frac{a}{b  (LaTeX error: a { is never closed; it needs a FIX)"
        in _prompt(first_check)
    )
    assert len(_images(first_check)) == 1  # nothing drawn, only the page
    assert drawn == [r"\frac{a}{b}"]


@pytest.mark.parametrize(
    "text",
    ["Pythagoras:\n$$ a^2 + b^2 = c^2\nDone.", "Roots:\n$$\nx = -b/2a\nDone."],
)
def test_unclosed_display_math_is_left_as_written_with_a_warning(
    text: str, drawn: list[str]
) -> None:
    # Repairing it could replace the text after it, so it is only reported.
    client = ScriptedClient(text)
    with pytest.warns(RuntimeWarning, match=r"without a closing \$\$"):
        result = _ocr(client)
    assert result.text == text
    assert len(client.requests) == 1
    assert drawn == []


@pytest.mark.parametrize(
    "text",
    ["Price: $$\nCuisine: Italian", "Cheap ($$) and fine ($$$$) dining. Make $$$!"],
)
def test_dollar_signs_without_math_stay_text(text: str, drawn: list[str]) -> None:
    client = ScriptedClient(text)
    result = _ocr(client)
    assert result.text == text
    assert result.warnings == []
    assert len(client.requests) == 1


def test_correction_keeps_a_leading_minus(drawn: list[str]) -> None:
    client = ScriptedClient(
        r"Slope $\frac{1}{2}$.", r"1: FIX: -\frac{1}{2}", "1: MATCH"
    )
    assert _ocr(client).text == r"Slope $-\frac{1}{2}$."


@pytest.mark.parametrize("bad_fix", ["E = mc^{2", r"\text{E} = $mc^2"])
def test_correction_with_a_syntax_error_is_never_used(
    bad_fix: str, drawn: list[str]
) -> None:
    client = ScriptedClient(
        "Energy: $E = mc^3$.", f"1: FIX: {bad_fix}", "1: FIX: E = mc^2", "1: MATCH"
    )
    result = _ocr(client)
    assert result.text == "Energy: $E = mc^2$."
    assert len(client.requests) == 4


def test_fix_that_repeats_the_formula_counts_as_a_match(drawn: list[str]) -> None:
    client = ScriptedClient("Energy: $E = mc^2$.", "1: FIX: E=mc^2")
    result = _ocr(client)
    assert result.text == "Energy: $E = mc^2$."
    assert result.warnings == []
    assert len(client.requests) == 2


def test_correction_copying_another_formula_is_not_used(drawn: list[str]) -> None:
    # A reply shifted by one: each "correction" is the next formula's LaTeX.
    ocr = r"For each $n$, $$\sum_{k=1}^{n} k$$ and $e^{i\pi} + 1 = 0$."
    shifted = "1: FIX: \\sum_{k=1}^{n} k\n2: FIX: e^{i\\pi} + 1 = 0\n3: MATCH"
    client = ScriptedClient(ocr, shifted, "1: MATCH\n2: MATCH")
    result = _ocr(client)
    assert result.text == ocr
    assert result.warnings == []
    assert len(client.requests) == 3
    sum_k = r"\sum_{k=1}^{n} k"
    assert drawn == ["n", sum_k, r"e^{i\pi} + 1 = 0", "n", sum_k]


def test_correction_copying_a_similar_formula_is_not_used(drawn: list[str]) -> None:
    # The "fix" for formula 2 is close to it, but it is formula 1 copied.
    ocr = "Since $x^2 > 0$, we have $x^3 > 0$."
    client = ScriptedClient(ocr, "1: MATCH\n2: FIX: x^2 > 0", "1: MATCH")
    result = _ocr(client)
    assert result.text == ocr
    assert result.warnings == []
    assert len(client.requests) == 3


def test_correction_unlike_the_formula_is_not_used(drawn: list[str]) -> None:
    # A correction that replaces rather than edits a formula, or copies one
    # already confirmed, is not used; the original is kept and marked.
    ocr = r"For each integer $n$, the sum $$\sum_{k=1}^{n} k^2$$."
    client = ScriptedClient(
        ocr,
        "1: FIX: k=1\n2: MATCH",
        "1: FIX: \\sum_{k=1}^{n} k^2",
        "1: FIX: m",
    )
    with pytest.warns(RuntimeWarning, match="2 repair rounds"):
        result = _ocr(client)
    assert result.text == ocr.replace("$n$", f"$n$ {UNVERIFIED_NOTE}")
    assert len(client.requests) == 4
    assert drawn == ["n", r"\sum_{k=1}^{n} k^2", "n", "n"]


@pytest.mark.parametrize(
    "ocr, checks, final",
    [
        # The model's last correction is kept, marked, as its best attempt.
        (
            "Energy: $E = mc^3$.",
            ["1: FIX: E = mc^4", "1: FIX: E = mc^5", "1: FIX: E = mc^6"],
            "Energy: $E = mc^6$",
        ),
        # ... unless its syntax is invalid.
        (
            "Energy: $E = mc^3$.",
            ["1: FIX: E = mc^4", "1: FIX: E = mc^5", "1: FIX: E = mc^{6"],
            "Energy: $E = mc^5$",
        ),
        # A formula with a syntax error is never accepted without a fix.
        (r"Ratio $\frac{a}{b$.", ["1: MATCH"] * 3, r"Ratio $\frac{a}{b$"),
        # Replies that answer nothing usable count as not matching.
        ("Energy: $E = mc^3$.", ["I cannot tell."] * 3, "Energy: $E = mc^3$"),
    ],
    ids=["keeps-mismatching", "invalid-last-fix", "syntax-error", "no-verdict"],
)
def test_formula_that_never_matches_is_marked_after_two_repair_rounds(
    ocr: str, checks: list[str], final: str, drawn: list[str]
) -> None:
    client = ScriptedClient(ocr, *checks)
    with pytest.warns(RuntimeWarning, match="2 repair rounds"):
        result = _ocr(client)
    assert result.text == f"{final} {UNVERIFIED_NOTE}."
    assert len(result.warnings) == 1
    assert len(client.requests) == 4  # the OCR call and three checks, no more
    assert client.replies == []


def test_failed_check_keeps_the_transcription(drawn: list[str]) -> None:
    client = ScriptedClient("Energy: $E = mc^2$.", RuntimeError("service unavailable"))
    with pytest.warns(RuntimeWarning, match="service unavailable"):
        result = _ocr(client)
    assert result.error is None
    assert result.text == f"Energy: $E = mc^2$ {UNVERIFIED_NOTE}."
    assert len(client.requests) == 2


def test_check_reply_without_text_keeps_the_transcription(drawn: list[str]) -> None:
    client = ScriptedClient("Energy: $E = mc^2$.", [{"type": "text"}], None, None)
    with pytest.warns(RuntimeWarning, match="2 repair rounds"):
        result = _ocr(client)
    assert result.error is None
    assert result.text == f"Energy: $E = mc^2$ {UNVERIFIED_NOTE}."


def test_unexpected_check_error_keeps_the_transcription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any) -> None:
        raise ValueError("unexpected")

    monkeypatch.setattr(_ocr_service, "verify_formulas", broken)
    client = ScriptedClient("Energy: $E = mc^2$.")
    with pytest.warns(RuntimeWarning, match="unexpected"):
        result = _ocr(client)
    assert result.error is None
    assert result.text == "Energy: $E = mc^2$."


def test_too_many_formulas_are_left_unchecked(drawn: list[str]) -> None:
    text = " ".join(f"$x_{{{i}}}$" for i in range(101))
    client = ScriptedClient(text)
    with pytest.warns(RuntimeWarning, match="not checked"):
        result = _ocr(client)
    assert result.text == text
    assert len(client.requests) == 1


# The scanned math page


def test_scanned_math_pdf(drawn: list[str]) -> None:
    transcription = (
        "# Worked examples\n\n"
        "1. The roots of $ax^2 + bx + c = 0$ are\n\n"
        f"$${QUADRATIC}$$\n\n"
        "2. The Gaussian integral evaluates to\n\n"
        r"$$\int_{-\infty}^{\infty} e^{-x^2}\,dx = \sqrt{\pi}$$" + "\n\n"
        "3. For every positive integer $n$,\n\n"
        r"$$\sum_{k=1}^{n} k^2 = \frac{n(n+1)(2n+1)}{6}$$" + "\n\n"
        r"4. Euler's identity $e^{i\pi} + 1 = 0$ links five constants."
    )
    client = ScriptedClient(
        transcription, "\n".join(f"{n}: MATCH" for n in range(1, 7))
    )
    md = MarkItDown(enable_builtins=False)
    register_converters(md, llm_client=client, llm_model=MODEL)
    result = md.convert(TEST_DATA_DIR / "pdf_scanned_math.pdf")

    assert transcription in result.markdown
    assert len(client.requests) == 2
    page, sheet = _images(client.requests[1])
    assert page == _images(client.requests[0])[0]
    assert len(drawn) == 6


def test_scanned_math_pdf_with_checks_off_makes_one_call_per_page() -> None:
    client = ScriptedClient("Euler: $e^{i\\pi} + 1 = 0$.")
    md = MarkItDown(enable_builtins=False)
    register_converters(md, llm_client=client, llm_model=MODEL, ocr_verify_math=False)
    result = md.convert(TEST_DATA_DIR / "pdf_scanned_math.pdf")
    assert "Euler: $e^{i\\pi} + 1 = 0$." in result.markdown
    assert len(client.requests) == 1


# Finding formulas and checking their syntax


@pytest.mark.parametrize(
    "text, expected",
    [
        ("$x$", [("$x$", False)]),
        ("a $x^2$ and $y$.", [("$x^2$", False), ("$y$", False)]),
        ("$$x$$", [("$$x$$", True)]),
        ("$$\nx\n$$ after", [("$$\nx\n$$", True)]),
        ("$x\ny$", [("$x\ny$", False)]),
        ("$a \\$ b$", [("$a \\$ b$", False)]),
        ("$x$²", [("$x$", False)]),
        (r"$a \text{ if $x>0$}$", [(r"$a \text{ if $x>0$}$", False)]),
        ("costs $5 and $10", []),
        ("$ x$", []),
        ("$x $", []),
        ("$x$5", []),
        ("\\$x$", []),
        ("`$x$`", []),
        ("$5 `$HOME` and more", []),
        ("```\n$x$\n```", []),
        ("$x\n\ny$", []),
        ("$x\r\n\r\ny$", []),
        ("$$x\n\ny$$", []),
        ("$$ x + y\nnext line", []),
        ("$$$$ and $$ $$", []),
        ("$a$$b$", []),
        ("US$5.", []),
    ],
)
def test_find_formulas(text: str, expected: list[tuple[str, bool]]) -> None:
    found = [
        (text[formula.start : formula.end], formula.display)
        for formula in find_formulas(text)
    ]
    assert found == expected


@pytest.mark.parametrize(
    "latex",
    [
        r"\frac{a}{b}",
        r"\left( \frac{a}{b} \right)^2",
        r"\left. \frac{df}{dx} \right|_{x=0}",
        r"\left\{ x \right\}",
        r"\{ x \}",
        r"a \\ b",
        r"\begin{pmatrix} a & b \\ c & d \end{pmatrix}",
        r"\text{costs } \$5",
        r"f(x) = 1 \text{ if $x > 0$}",
    ],
)
def test_valid_latex(latex: str) -> None:
    assert latex_error(latex) is None


@pytest.mark.parametrize(
    "latex, error",
    [
        (" ", "the formula is empty"),
        (r"\frac{a}{b", "a { is never closed"),
        ("a}", "a closing } has no matching {"),
        (r"\left( x", r"\left has no matching \right"),
        (r"x \right)", r"\right has no matching \left"),
        (r"{\left( }\right)", "a closing } has no matching {"),
        (r"\begin{a} x \end{b}", r"\end{b} has no matching \begin{b}"),
        (r"\begin{cases} x", r"\begin{cases} has no matching \end"),
        (r"\begin x", r"\begin has no environment name"),
        ("a $ b", "the formula contains an unescaped $"),
        ("x \\", "the formula ends with a lone backslash"),
    ],
)
def test_latex_errors(latex: str, error: str) -> None:
    assert latex_error(latex) == error


def test_verdicts_tolerate_common_reply_styles() -> None:
    reply = (
        "**1:** MATCH\n"
        "2. FIX: `\\frac{a}{b}`.\n"
        "Formula 3: fix: $x^2$, not $x^3$\n"
        "[4] match\n"
        "5: FIX:\n"
        "Formula [6]: MATCHES\n"
        "Formula #7: FIX: -x^2\n"
        "8: FIX — **y^2**\n"
        "1: FIX: ignored repeat"
    )
    assert _math._parse_verdicts(reply) == {
        1: None,
        2: r"\frac{a}{b}",
        3: "x^2",
        4: None,
        5: "",
        6: None,
        7: "-x^2",
        8: "y^2",
    }


# Drawing with matplotlib (the markitdown-ocr[math] extra)


def test_formulas_are_drawn_with_matplotlib() -> None:
    pytest.importorskip("matplotlib")
    image = _math._draw_formula(r"\int_0^1 x^2 \, dx = \frac{1}{3}")
    assert image is not None and image.width > image.height > 0
    # Common spellings that mathtext lacks are drawn through an equivalent.
    assert _math._draw_formula(r"a \le b \ge c, \tfrac{1}{2}, \big( x \big)")
    assert _math._draw_formula(r"\begin{pmatrix} a \\ b \end{pmatrix}") is None
    # A formula too long to read once shrunk to the row width is not drawn.
    assert _math._draw_formula(" + ".join(f"x_{{{i}}}" for i in range(80))) is None

    formulas = find_formulas(r"$x^2$, $\begin{cases} a \end{cases}$, $\frac{1}{b$, $y$")
    sheet, drawn = _math._draw_sheet(formulas)
    assert drawn == {1, 4}
    assert sheet is not None
    with Image.open(io.BytesIO(base64.b64decode(sheet.split(",", 1)[1]))) as image:
        assert image.format == "PNG"
        assert image.height > image.width / 10
