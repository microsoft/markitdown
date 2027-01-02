"""Charset detection for plain text and CSV files."""

import io
import time

import pytest

from markitdown import MarkItDown, StreamInfo
from markitdown.converter_utils._charset import _is_hebrew, detect_charset

HEBREW_CSV = (
    "תיאור,כמות,מחיר,סכום\r\n"
    "שעות ייעוץ,6,577.38,3464.28\r\n"
    "שרת ענן,2,149.90,299.80\r\n"
    'סה"כ לתשלום,,,3764.08\r\n'
)


@pytest.mark.parametrize("charset", ["cp1255", "iso8859_8"])
@pytest.mark.parametrize("extension", [".csv", ".txt"])
def test_hebrew_windows_text(charset, extension):
    """Excel and Notepad save this on Hebrew systems. It came out as Cyrillic."""
    result = MarkItDown().convert_stream(
        io.BytesIO(HEBREW_CSV.encode(charset)),
        stream_info=StreamInfo(extension=extension),
    )
    for word in ("תיאור", "שעות ייעוץ", "שרת ענן", 'סה"כ לתשלום'):
        assert word in result.markdown


def test_hebrew_with_vowel_points():
    text = "בְּרֵאשִׁית בָּרָא אֱלֹהִים אֵת הַשָּׁמַיִם וְאֵת הָאָרֶץ"
    assert detect_charset(text.encode("cp1255")) == "cp1255"


@pytest.mark.parametrize(
    "charset, text",
    [
        ("cp1251", "описание,количество,цена,сумма\nчасы консультаций,6,577,3464\n"),
        ("cp1251", "Наименование товара и его краткое описание для покупателя"),
        ("cp1251", "дата,адрес,вес,срок\r\n01.02.2024,5,5,10\r\n"),
        ("cp1251", "год;телефон;остаток\r\n2023;5551234;17\r\n"),
        ("cp1251", "/* счетчик */ int a; /* адрес */ int b; /* срок */ int c;"),
        ("cp1251", "район,адрес,телефон\r\n1,2,3\r\n"),
        ("cp1251", "район,дата,возраст,срок\r\n5,01.02.2024,30,10\r\n"),
        ("cp1251", "адрес;район;телефон;срок\r\n1;2;3;4\r\n"),
        ("cp1251", "договір\tрайон\tадреса\tтермін\r\n1\t2\t3\t4\r\n"),
        ("koi8_r", "НАИМЕНОВАНИЕ ТОВАРА И ЕГО КРАТКОЕ ОПИСАНИЕ ДЛЯ ПОКУПАТЕЛЯ"),
        ("cp866", "наименование товара и его краткое описание для покупателя"),
        ("cp1253", "περιγραφή,ποσότητα,τιμή,σύνολο\nώρες συμβουλών,6,577,3464\n"),
        ("cp1256", "الوصف,الكمية,السعر,المجموع\nساعات استشارة,6,577,3464\n"),
        ("cp1252", "Désignation;Quantité;Prix\nÉtude préliminaire;6;577,38 €\n"),
        ("cp1254", "açıklama,miktar,fiyat,toplam\ndanışmanlık ücreti,6,577\n"),
        ("gbk", "说明,数量,价格,总计\n咨询时间,6,577,3464\n"),
        ("shift_jis", "説明,数量,価格,合計\nコンサルティング,6,577,3464\n"),
    ],
)
def test_other_charsets_are_not_taken_for_hebrew(charset, text):
    assert detect_charset(text.encode(charset)) != "cp1255"


@pytest.mark.parametrize(
    "text",
    [
        "\u200fשם: ישראל ישראלי\n\u200fכתובת: הרצל 5 ירושלים\n\u200fטלפון: 02\n",
        "מוצר,מחיר\r\nחולצה,50\r\nנעלי ספורט,300\r\nחגורה,40\r\n",
        "פריט,כמות,מחיר\r\nעט,5,10\r\nמחברת,3,12\r\nמחק,2,4\r\n",
        "אין־סוף, בית־ספר.",
        "מנכ”ל,דו”ח,סכום,מע”מ\nיו”ר,ת”ז,תשלום,ש”ח,חשבונית\n",
    ],
)
def test_short_hebrew_text(text):
    assert detect_charset(text.encode("cp1255")) == "cp1255"


def test_declared_charset_is_kept():
    text = '<?xml version="1.0" encoding="windows-1251"?><a>вид: чай, срок, край</a>'
    assert detect_charset(text.encode("cp1251")) != "cp1255"


def test_byte_order_mark_is_removed():
    """The extension and the detected type differ, so the charset is not given."""
    data = '\ufeff{"a": 1, "b": [1,2,3], "name": "x"}'.encode("utf-8")
    result = MarkItDown().convert_stream(
        io.BytesIO(data), stream_info=StreamInfo(extension=".json")
    )
    assert result.markdown == '{"a": 1, "b": [1,2,3], "name": "x"}'


def test_long_runs_of_letters_take_linear_time():
    data = "שלום, זה יין טוב\n".encode("cp1255") + b"ACGT" * 250_000
    start = time.perf_counter()
    _is_hebrew(data)
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize("charset", ["utf-8", "utf-8-sig", "utf-16"])
def test_unicode_is_left_alone(charset):
    detected = detect_charset(HEBREW_CSV.encode(charset))
    assert detected is not None and HEBREW_CSV in HEBREW_CSV.encode(charset).decode(
        detected
    )


def test_ascii_and_empty():
    assert detect_charset(b"plain text, nothing else") == "ascii"
    assert detect_charset(b"") in (None, "ascii", "utf_8")
