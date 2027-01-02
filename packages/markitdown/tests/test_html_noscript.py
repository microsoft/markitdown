import io

from markitdown import MarkItDown


def _convert_html(html: str) -> str:
    result = MarkItDown().convert_stream(
        io.BytesIO(html.encode("utf-8")),
        file_extension=".html",
    )
    return result.markdown


def test_noscript_inline_fallback_does_not_concatenate() -> None:
    html = '<p>Seats: <span class="live">47</span><noscript>47</noscript></p>'
    markdown = _convert_html(html)
    assert "4747" not in markdown
    assert "Seats:" in markdown
    assert "47" in markdown


def test_noscript_standalone_fallback_preserved() -> None:
    html = "<html><body><noscript>Booking is offline</noscript></body></html>"
    markdown = _convert_html(html)
    assert "Booking is offline" in markdown


def test_noscript_head_style_ignored() -> None:
    html = (
        "<html><head><noscript><style>.live { display: none; }</style></noscript></head>"
        "<body><p>Hello world</p></body></html>"
    )
    markdown = _convert_html(html)
    assert "display: none" not in markdown
    assert "Hello world" in markdown
