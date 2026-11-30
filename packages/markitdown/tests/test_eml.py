"""Tests for the .eml (RFC 822 email) converter."""

import io
from email.message import EmailMessage

from markitdown import MarkItDown, StreamInfo
from markitdown.converters._eml_converter import EmlConverter


def _convert(raw: bytes):
    return EmlConverter().convert(io.BytesIO(raw), StreamInfo(extension=".eml"))


def _plain_email() -> bytes:
    return (
        b"From: Priya Sharma <priya@example.com>\r\n"
        b"To: team@example.com\r\n"
        b"Subject: Weekly report\r\n"
        b"Date: Mon, 30 Nov 2026 09:00:00 +0530\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"Hello team,\r\n\r\n"
        b"The deployment finished at 09:00 IST.\r\n"
    )


def test_accepts_eml_extension_and_mimetype():
    converter = EmlConverter()
    assert converter.accepts(io.BytesIO(b""), StreamInfo(extension=".eml"))
    assert converter.accepts(io.BytesIO(b""), StreamInfo(mimetype="message/rfc822"))
    assert not converter.accepts(io.BytesIO(b""), StreamInfo(extension=".msg"))
    assert not converter.accepts(io.BytesIO(b""), StreamInfo(extension=".txt"))


def test_headers_and_plain_body():
    result = _convert(_plain_email())
    assert result.title == "Weekly report"
    assert "**From:** Priya Sharma <priya@example.com>" in result.markdown
    assert "**To:** team@example.com" in result.markdown
    assert "**Date:** Mon, 30 Nov 2026 09:00:00 +0530" in result.markdown
    assert "The deployment finished at 09:00 IST." in result.markdown


def test_html_only_body_is_converted_to_markdown():
    msg = EmailMessage()
    msg["From"] = "a@example.com"
    msg["Subject"] = "HTML body"
    msg.set_content("<p>This is <b>bold</b> and <i>italic</i>.</p>", subtype="html")
    result = _convert(msg.as_bytes())
    assert "**bold**" in result.markdown
    assert "<p>" not in result.markdown


def test_multipart_prefers_plain_text_over_html():
    msg = EmailMessage()
    msg["Subject"] = "Both parts"
    msg.set_content("plain version")
    msg.add_alternative("<p>html version</p>", subtype="html")
    result = _convert(msg.as_bytes())
    assert "plain version" in result.markdown
    assert "html version" not in result.markdown


def test_non_ascii_subject_is_decoded():
    msg = EmailMessage()
    msg["Subject"] = "\u092c\u0948\u0920\u0915 \u0915\u093e \u0935\u093f\u0935\u0930\u0923"
    msg["From"] = "hindi@example.com"
    msg.set_content("\u0915\u0932 \u0915\u0940 \u092c\u0948\u0920\u0915")
    result = _convert(msg.as_bytes())
    assert "\u092c\u0948\u0920\u0915 \u0915\u093e \u0935\u093f\u0935\u0930\u0923" in result.markdown
    assert "\u0915\u0932 \u0915\u0940 \u092c\u0948\u0920\u0915" in result.markdown


def test_attachments_are_listed():
    msg = EmailMessage()
    msg["Subject"] = "With attachment"
    msg.set_content("see attached")
    msg.add_attachment(
        b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="report.pdf"
    )
    result = _convert(msg.as_bytes())
    assert "## Attachments" in result.markdown
    assert "- report.pdf" in result.markdown


def test_message_without_text_body_does_not_crash():
    raw = (
        b"From: a@example.com\r\n"
        b"Subject: Empty\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
        b"\r\n"
    )
    result = _convert(raw)
    assert "## Content" in result.markdown


def test_end_to_end_through_markitdown():
    md = MarkItDown()
    result = md.convert_stream(
        io.BytesIO(_plain_email()), stream_info=StreamInfo(extension=".eml")
    )
    assert result.title == "Weekly report"
    assert "The deployment finished at 09:00 IST." in result.markdown


def test_unknown_charset_falls_back_without_error():
    raw = (
        b"From: a@example.com\r\n"
        b"Subject: Odd charset\r\n"
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: text/plain; charset=x-unknown-charset\r\n"
        b"\r\n"
        b"body text\r\n"
    )
    result = _convert(raw)
    assert "body text" in result.markdown
