"""Right-to-left text (Hebrew, Arabic) in PDFs."""

import io
import random
import time
import unicodedata

import pytest

from markitdown import MarkItDown, StreamInfo
from markitdown.converter_utils._rtl import (
    Glyph,
    LineReader,
    arrange,
    has_rtl,
)


def _pdf(*pages, box="0 0 600 800"):
    """Build a PDF. A page is a list of (x, y, text) or (x, y, text, options).

    Each character is a glyph 6 points wide and is drawn in the given order, so
    Hebrew is passed reversed to draw it as most producers do. Options: "step" is
    the distance to the next glyph, and "matrix" the a b c d of the text matrix.
    """
    chars = sorted({char for page in pages for item in page for char in item[2]})
    to_unicode = (
        "/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        "/CMapName /Test def /CMapType 2 def\n"
        "1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        + "".join(
            f"1 beginbfchar <{ord(char):04X}> <{ord(char):04X}> endbfchar\n"
            for char in chars
        )
        + "endcmap end end"
    ).encode()
    kids = " ".join(f"{6 + 2 * i} 0 R" for i in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type0 /BaseFont /Test /Encoding /Identity-H "
        b"/DescendantFonts [4 0 R] /ToUnicode 5 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Test /DW 600 "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/FontDescriptor << /Type /FontDescriptor /FontName /Test /Flags 4 "
        b"/FontBBox [0 -200 600 800] /Ascent 800 /Descent -200 /ItalicAngle 0 "
        b"/CapHeight 700 /StemV 80 >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(to_unicode), to_unicode),
    ]
    for i, page in enumerate(pages):
        content = ["BT /F1 10 Tf"]
        for x, y, text, *options in page:
            option = options[0] if options else {}
            matrix = option.get("matrix", "1 0 0 1")
            for char in text:
                content.append(f"{matrix} {x} {y} Tm <{ord(char):04X}> Tj")
                x += option.get("step", 6)
        stream = "\n".join(content + ["ET"]).encode()
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [" + box.encode() + b"] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (7 + 2 * i)
        )
        objects.append(
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
        )

    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output += b"%d 0 obj\n%s\nendobj\n" % (number, obj)
    start = len(output)
    output += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        output += b"%010d 00000 n \n" % offset
    output += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    output += b"startxref\n%d\n%%%%EOF\n" % start
    return bytes(output)


def _convert(*pages):
    return (
        MarkItDown()
        .convert_stream(
            io.BytesIO(_pdf(*pages)), stream_info=StreamInfo(extension=".pdf")
        )
        .markdown
    )


def _right(x1, y, text):
    """A line that ends at x1, given as it looks on the page from left to right."""
    return (x1 - 6 * len(text), y, text)


def _read(visual, rtl=True):
    """Reading order of one line given as it looks, drawn in random order."""
    glyphs = [Glyph(char, 6 * i, 6 * i + 6) for i, char in enumerate(visual)]
    random.Random(visual).shuffle(glyphs)
    return LineReader([glyphs], lambda a, b: b.x0 - a.x1 > 3).read(glyphs, rtl)


TABLE = [
    [(540, "רואית"), (340, "תומכ"), (240, "ריחמ"), (140, "םוכס")],
    [(540, "ץועיי תועש"), (340, "6"), (240, "577.38"), (140, "3,464.28")],
    [(540, "ןנע תרש"), (340, "2"), (240, "149.90"), (140, "299.80")],
]


def _table(top=700):
    return [
        _right(x1, top - 20 * i, text)
        for i, row in enumerate(TABLE)
        for x1, text in row
    ]


def _rows(markdown):
    return [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in markdown.splitlines()
        if line.startswith("|") and "---" not in line
    ]


def test_hebrew_paragraph():
    markdown = _convert(
        [
            _right(540, 700, ".םידליל רפס תיב לש הזוח והז"),
            _right(540, 686, ".(Windows 11) 12/03/2026 ךיראתב םתחנ אוה"),
        ]
    )
    assert "זהו חוזה של בית ספר לילדים." in markdown
    assert "הוא נחתם בתאריך 12/03/2026 (Windows 11)." in markdown


def test_drawing_order_does_not_matter():
    """Some producers draw Hebrew from right to left, in reading order."""
    visual = "םלוע םולש"
    logical = visual[::-1]
    right_to_left = (540 - 6, 700, logical, {"step": -6})
    assert _convert([right_to_left]).strip() == "שלום עולם"
    assert _convert([_right(540, 700, visual)]).strip() == "שלום עולם"


def test_arabic_presentation_forms_and_ligatures():
    # Shaped letters, as most producers map them, from left to right.
    visual = "\ufee2\ufedf\ufe8e\ufecc\ufedf\u0627 \u0645\ufefc\ufeb4\ufedf\u0627"
    assert _convert([_right(540, 700, visual)]).strip() == "السلام العالم"


def test_arabic_vowel_signs_with_their_own_glyph():
    # Shadda with fatha is one glyph, and its plain form starts with a space.
    visual = ["\u062f", "\ufc60", "\ufee4", "\ufea4", "\ufee3"]
    page = []
    x = 300
    for char in visual:
        page.append((x, 700, char))
        x += 0 if char == "\ufc60" else 6
    assert _convert(page).strip() == "مح\u0645\u064e\u0651د"


def test_arabic_letters_mapped_to_persian_twins():
    assert _read("\ufe94\ufedf\u06be\ufbfe") == "يهلة"
    # A page with other Persian letters keeps them.
    assert _read("\u06af\ufbfe") == "یگ"
    assert _read("\ufbad\u0627\ufeb7") == "شاه"
    assert _read("ةنسلا هذھ") == "هذه السنة"
    # In Urdu it is a letter of its own.
    assert _read("تراھب") == "بھارت"
    # Persian digits that look the same as Arabic ones.
    assert _read("\u06f5/\u0661\u06f4\u0660\u06f4 \u06a9") == "ک ۵/۱۴۰۴"


def test_hebrew_table_starts_with_the_right_column():
    assert _rows(_convert(_table())) == [
        ["תיאור", "כמות", "מחיר", "סכום"],
        ["שעות ייעוץ", "6", "577.38", "3,464.28"],
        ["שרת ענן", "2", "149.90", "299.80"],
    ]


def test_left_to_right_table_with_hebrew_cells():
    """The layout of the page decides the order of columns, not its words."""
    table = [
        ("ID", "Name", "City", "E-mail"),
        ("101", "יול העונ", "ביבא לת", "noa@example.com"),
        ("102", "ןהכ ןד", "הפיח", "dan@example.com"),
        ("103", "ץכ לעי", "עבש ראב", "yael@example.com"),
    ]
    page = [
        (x, 700 - 20 * i, text)
        for i, row in enumerate(table)
        for x, text in zip((60, 140, 260, 380), row)
    ]
    assert _rows(_convert(page)) == [
        ["ID", "Name", "City", "E-mail"],
        ["101", "נועה לוי", "תל אביב", "noa@example.com"],
        ["102", "דן כהן", "חיפה", "dan@example.com"],
        ["103", "יעל כץ", "באר שבע", "yael@example.com"],
    ]


def test_text_page_in_a_document_with_tables():
    markdown = _convert(_table(), [_right(540, 700, ":םוכיס 50% החנה")])
    assert "הנחה 50% סיכום:" in markdown


def test_two_columns_are_read_from_the_right():
    right = ["תינמיה הדומעב ןושאר", "תינמיה הדומעב ינש", "תינמיה הדומעב ישילש"]
    left = ["תילאמשה הדומעב ןושאר", "תילאמשה הדומעב ינש", "תילאמשה הדומעב ישילש"]
    page = [_right(560, 700 - 12 * i, line) for i, line in enumerate(right)]
    page += [_right(260, 700 - 12 * i, line) for i, line in enumerate(left)]
    words = _convert(page).split()
    assert words.index("הימנית") < words.index("השמאלית")
    last_right = len(words) - 1 - words[::-1].index("הימנית")
    assert last_right < words.index("השמאלית")


def test_hebrew_word_in_an_english_page():
    markdown = _convert(
        [
            (60, 700, "The Hebrew word (םולש) means peace."),
            (60, 686, "Another line of plain English text."),
        ]
    )
    assert "The Hebrew word (שלום) means peace." in markdown
    assert "Another line of plain English text." in markdown


def test_slanted_text():
    """Producers slant a font that has no italics, which widens the glyph boxes."""
    slanted = {"matrix": "1 0 0.33 1"}
    page = [(300, 700, "םלוע םולש", slanted), (354, 700, " :תרתוכ")]
    assert _convert(page).strip() == "כותרת: שלום עולם"


def test_mirrored_text_layer():
    """Text layers of scanned Hebrew pages can have a mirrored text matrix."""
    page = [(540, 700, "שלום עולם", {"matrix": "-1 0 0 1", "step": -6})]
    assert _convert(page).strip() == "שלום עולם"


def test_space_on_top_of_a_letter():
    """Left behind for a tab. It does not split the word."""
    page = [_right(540, 700, "הז ןקת"), (523, 700, " ")]
    assert _convert(page).strip() == "תקן זה"


def test_vowel_points_follow_their_letter():
    # Drawn from left to right, so the points come before their letter.
    drawn = ["ם", "\u05b9", "ו", "ל", "\u05b8", "\u05c1", "ש"]
    page = []
    x = 300
    for char in drawn:
        page.append((x, 700, char))
        x += 0 if unicodedata.combining(char) else 6
    expected = unicodedata.normalize("NFC", "ש\u05c1\u05b8לו\u05b9ם")
    assert _convert(page).strip() == expected


@pytest.mark.parametrize(
    "visual, expected",
    [
        ("1,250.50 :ריחמ", "מחיר: 1,250.50"),
        ("50% החנה", "הנחה 50%"),
        ("03-1234567 :ןופלט", "טלפון: 03-1234567"),
        ("14:30-16:00 תועש", "שעות 14:30-16:00"),
        ('מ"עב הרבחה', 'החברה בע"מ'),
        ("(ףיעס) הזוח", "חוזה (סעיף)"),
        ("Claude Code יונמ", "מנוי Claude Code"),
        ("Windows 11 לע ןקתומ", "מותקן על Windows 11"),
        ("(React) (GitHub) הזוח", "חוזה (GitHub) (React)"),
        # The brackets are mapped to the typed character, not to the drawn shape.
        (")ףיעס( הזוח", "חוזה (סעיף)"),
        ("Plain English", "Plain English"),
        ("6.3.9.1", "6.3.9.1"),
        (".6.3.9.1", "6.3.9.1."),
        ("(3,251)", "(3,251)"),
        ("-5", "-5"),
        ("-5 הרוטרפמט", "טמפרטורה -5"),
        ("תוריהמב טשפתה COVID-19 ףיגנ", "נגיף COVID-19 התפשט במהירות"),
        (
            "רתאב https://example.com/item?id=12 ואר",
            "ראו https://example.com/item?id=12 באתר",
        ),
        ("רמאמב (Smith, 2020) האר", "ראה (Smith, 2020) במאמר"),
        ("תקהבומ (p < 0.05) האצות", "תוצאה (p < 0.05) מובהקת"),
        ('קפסת Acme Ltd. ("Acme") תרבח', 'חברת Acme Ltd. ("Acme") תספק'),
        (
            "רואל אצי Learning Python (Edition 5) רפסה",
            "הספר Learning Python (Edition 5) יצא לאור",
        ),
        ("Office 365-לו Windows 11-ל רבע", "עבר ל-Windows 11 ול-Office 365"),
        ("עידוה Microsoft 2024-ב", "ב-2024 Microsoft הודיע"),
        ("foo@bar.com ,03-1234567", "03-1234567, foo@bar.com"),
        # A list number, a negative amount, an age and a phone number.
        ("אל -2", "2- לא"),
        ('ח"ש -1,250.50 לש הרתי', 'יתרה של -1,250.50 ש"ח'),
        ("דבלב +18 ליג", "גיל 18+ בלבד"),
        ("+1 (212) 555-0100 :ןופלט", "טלפון: +1 (212) 555-0100"),
        ("17:00 - 09:00", "09:00 - 17:00"),
        # Numbers and brackets that belong to the Latin word before them.
        ("f(2) תא ובשח", "חשבו את f(2)"),
        ("רשיה לע A(2, 3) הדוקנה", "הנקודה A(2, 3) על הישר"),
        (".רבסה arr[0] ךרעמה", "המערך arr[0] הסבר."),
        ("ןעט Smith (2018) יפל", "לפי Smith (2018) טען"),
        ("םג Cohen et al. (2018) לצא", "אצל Cohen et al. (2018) גם"),
        ("ליחתמ Google (1)", "(1) Google מתחיל"),
        ("Docker ..... 5 תנקתה", "התקנת Docker ..... 5"),
        ("6 ..... HIV אשנ", "נשא HIV ..... 6"),
        # Signs typed after a Latin word, alone in a right-to-left cell.
        ("++C", "C++"),
        ("#C", "C#"),
        # Lines without Hebrew: the punctuation tells how they were typed.
        ("Python .1", "1. Python"),
        (".Word", "Word."),
        ("This is English.", "This is English."),
        ("Name: ןהכ ןד", "Name: דן כהן"),
        ("5- הרוטרפמט", "טמפרטורה -5"),
    ],
)
def test_right_to_left_line(visual, expected):
    assert _read(visual) == expected


@pytest.mark.parametrize(
    "visual, expected",
    [
        ("Name: ילארשי לארשי", "Name: ישראל ישראלי"),
        ("1. ביבא לת", "1. תל אביב"),
        (
            'The title "לארשי תנידמ לש םיקוחה רפס" appears here.',
            'The title "ספר החוקים של מדינת ישראל" appears here.',
        ),
        ("(1 קלח) תרתוכ. Journal of X, 5(2).", "כותרת (חלק 1). Journal of X, 5(2)."),
        (".Microsoft Office תא וניקתה םידבועה", "העובדים התקינו את Microsoft Office."),
    ],
)
def test_line_on_a_left_to_right_page(visual, expected):
    assert _read(visual, rtl=False) == expected


def test_arabic_number_rules():
    """After Arabic letters a hyphen separates numbers, a slash does not."""
    assert _read("1434-14 \u062e\u064a\u0631\u0627\u062a") == "تاريخ 14-1434"
    assert _read("14/1434 \u062e\u064a\u0631\u0627\u062a") == "تاريخ 14/1434"


def test_brackets_that_span_lines_follow_the_page():
    def line(visual):
        return [Glyph(char, 6 * i, 6 * i + 6) for i, char in enumerate(visual)]

    # The second line alone does not tell how this page maps its brackets.
    lines = [line(")ףיעס( הזוח"), line("(")]
    reader = LineReader(lines, lambda a, b: b.x0 - a.x1 > 3)
    assert reader.read(lines[1]) == "("


def test_covered_spaces():
    glyphs = [
        Glyph("a", 0, 10, 100),
        Glyph(" ", 2, 5, 100),  # inside the letter
        Glyph(" ", 9, 13, 100),  # touches it
        Glyph(" ", 2, 5, 80),  # another line
    ]
    assert arrange(glyphs) == [[glyphs[0], glyphs[2]], [glyphs[3]]]


def test_equal_characters_in_two_sizes_are_kept():
    """(60, 600) at size 10 and (72, 720) at size 12 are equal relative to the size."""
    glyphs = [Glyph("1", 72, 78, 720, 12), Glyph("1", 60, 66, 600, 10)]
    assert len(arrange(glyphs)) == 2


def test_space_across_two_touching_letters():
    """A space left behind by the producer separates nothing."""
    letters = [
        Glyph(char, 100 + 6 * i, 106 + 6 * i, 700) for i, char in enumerate("םוי")
    ]
    (line,) = arrange([*letters, Glyph(" ", 104.5, 107.5, 700)])
    assert "".join(glyph.text for glyph in line) == "םוי"


def test_columns_are_read_one_by_one():
    """Each part of a row has its own direction, and Arabic letters change the
    order of a number with hyphens only within their own part."""
    row = [(440, 700, "فتاهلا مقر"), (100, 700, "06-555-1234")]
    lines = [[glyph] for glyph in _glyphs_of(row)]
    reader = LineReader(lines, lambda a, b: b.x0 - a.x1 > 3)
    assert reader.read(_glyphs_of(row)) == "رقم الهاتف 06-555-1234"
    row = [(440, 700, "ןהכ ןד :חוקלה"), (100, 700, "Supplier: Acme Inc.")]
    assert reader.read(_glyphs_of(row)) == "הלקוח: דן כהן Supplier: Acme Inc."


def _glyphs_of(items):
    return [
        Glyph(char, x + 6 * i, x + 6 * i + 6, y)
        for x, y, text in items
        for i, char in enumerate(text)
    ]


def test_glossary_on_a_left_to_right_page():
    """Lines at the left margin start there, even if most words are Hebrew."""
    items = [
        (60, 740, "Glossary of common terms for new employees"),
        (60, 720, "Income tax – הסנכה סמ"),
        (60, 700, "VAT – ףסומ ךרע סמ"),
        (60, 680, "Form 106 – רכשה לש יתנש זוכיר ספוט"),
    ]
    lines = [_glyphs_of([item]) for item in items]
    reader = LineReader(lines, lambda a, b: b.x0 - a.x1 > 3)
    assert not reader.rtl
    assert [reader.read(line) for line in lines[1:]] == [
        "Income tax – מס הכנסה",
        "VAT – מס ערך מוסף",
        "Form 106 – טופס ריכוז שנתי של השכר",
    ]


def test_hebrew_table_with_mostly_latin_cells():
    """The margins show that the page is laid out from right to left."""
    table = [
        ("תומכ", "ןרצי", "םגד"),
        ("14", "Dell", "Latitude 5440 Laptop"),
        ("5", "Apple", "MacBook Air"),
        ("8", "Lenovo", "ThinkPad Carbon"),
        ("3", "Samsung", "Galaxy Tab Ultra"),
    ]
    page = [
        _right(x, 700 - 20 * i, text)
        for i, row in enumerate(table)
        for x, text in zip((120, 300, 540), row)
    ]
    assert _rows(_convert(page)) == [
        ["דגם", "יצרן", "כמות"],
        ["Latitude 5440 Laptop", "Dell", "14"],
        ["MacBook Air", "Apple", "5"],
        ["ThinkPad Carbon", "Lenovo", "8"],
        ["Galaxy Tab Ultra", "Samsung", "3"],
    ]


@pytest.mark.parametrize("word", ["כָּתְבָה", "קִטָּה", "قَلَمٌ"])
def test_points_drawn_in_reading_order(word):
    word = unicodedata.normalize("NFC", word)
    glyphs = []
    x = 300.0
    for char in word:
        if unicodedata.combining(char):
            glyphs.append(Glyph(char, x + 3, x + 3, 700))
        else:
            x -= 6
            glyphs.append(Glyph(char, x, x + 6, 700))
    (line,) = arrange(glyphs)
    reader = LineReader([line], lambda a, b: b.x0 - a.x1 > 3)
    assert reader.read(line) == word


def test_unknown_glyphs_are_not_latin_words():
    texts = ["(cid:74)"] * 8 + list("םולש")
    line = [Glyph(text, 6 * i, 6 * i + 6) for i, text in enumerate(texts)]
    reader = LineReader([line], lambda a, b: b.x0 - a.x1 > 3)
    assert reader.read(line) == "שלום" + "(cid:74)" * 8


@pytest.mark.parametrize("box", ["0 0 600 800", "20 -30 620 770", "-36 0 564 800"])
def test_slanted_word_on_a_page_with_another_origin(box):
    """Slanted glyphs take their position from the text matrix."""
    table = [
        (x, 500 - 20 * i, text)
        for i in range(4)
        for x, text in ((60, f"{i}7"), (200, "הפיח"), (340, "ןולקשא"), (480, "הירבט"))
    ]
    slanted = (330, 700, "בוט", {"matrix": "1 0 .3 1"})
    page = [(300, 700, "דואמ "), slanted, (348, 700, " רפס"), *table]
    data = _pdf(page, box=box)
    result = MarkItDown().convert_stream(
        io.BytesIO(data), stream_info=StreamInfo(extension=".pdf")
    )
    assert "ספר טוב מאוד" in result.markdown
    assert ["טבריה", "אשקלון", "חיפה", "07"] in _rows(result.markdown)


def test_slightly_tilted_line():
    """The text layer of a scan that is not quite straight."""
    visual = "םידליל רפס תיב"
    page = [
        (100 + 6 * i, 700 + 0.12 * i, char, {"matrix": "1 .02 -.02 1"})
        for i, char in enumerate(visual)
    ]
    assert _convert(page).strip() == "בית ספר לילדים"


def test_ligatures_on_a_page_with_a_table():
    """pdfplumber writes them as letters, with or without Hebrew on the page."""
    page = [
        (x, 700 - 20 * i, text)
        for i in range(4)
        for x, text in ((60, "O\ufb03ce"), (200, "\ufb01le"), (340, "הפיח"))
    ]
    assert ["Office", "file", "חיפה"] in _rows(_convert(page))


def test_text_drawn_twice_for_bold():
    visual = "הבשח 2024"
    page = [_right(540, 700, visual), _right(540.3, 700, visual)]
    assert _convert(page).strip() == "2024 חשבה"


def test_superscript_stays_in_its_line():
    def glyphs(text, x, baseline, height):
        return [
            Glyph(char, x + 6 * i, x + 6 * i + 6, baseline, height)
            for i, char in enumerate(text)
        ]

    line = glyphs("דבלב ", 100, 700, 12) + glyphs("מ 85", 136, 700, 12)
    raised = glyphs("2", 130, 705, 8)
    far = glyphs("7", 300, 705, 8)
    rows = arrange(line + raised + far)
    assert ["".join(glyph.text for glyph in row) for row in rows] == [
        "7",
        "דבלב 2מ 85",
    ]


def test_marks_of_other_scripts_are_kept():
    page = [_right(540, 700, "םולש"), (60, 660, "Cafe"), (84, 660, "\u0301")]
    assert "Cafe\u0301" in unicodedata.normalize("NFD", _convert(page))


def test_has_rtl():
    assert has_rtl("abc א")
    assert has_rtl("\u0645")
    assert not has_rtl("English, Ελληνικά, 中文, 12 ₪")


@pytest.mark.parametrize(
    "pattern", ["a" + " 1" * 9999, "(a) ", "1-", "א 1 ", "a (", "-", "א("]
)
def test_long_lines_take_linear_time(pattern):
    visual = pattern * (20000 // len(pattern)) + "א"
    start = time.perf_counter()
    _read(visual)
    assert time.perf_counter() - start < 5
