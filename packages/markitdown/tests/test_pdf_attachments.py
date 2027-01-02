import io

import pypdfium2 as pdfium

from markitdown import MarkItDown, StreamInfo


def make_pdf(*names: str) -> io.BytesIO:
    pdf = pdfium.PdfDocument.new()
    pdf.new_page(200, 200)
    for name in names:
        pdf.new_attachment(name).set_data(b"data")
    output = io.BytesIO()
    pdf.save(output)
    pdf.close()
    output.seek(0)
    return output


def convert(stream: io.BytesIO, **kwargs) -> str:
    info = StreamInfo(extension=".pdf")
    return MarkItDown().convert_stream(stream, stream_info=info, **kwargs).markdown


def test_lists_attachments_when_enabled():
    result = convert(make_pdf("a.txt", "b.xml"), extract_pdf_attachments=True)
    assert "## Embedded Attachments" in result
    assert "- a.txt" in result
    assert "- b.xml" in result


def test_attachments_are_off_by_default():
    assert "Embedded Attachments" not in convert(make_pdf("a.txt"))


def test_pdf_without_attachments():
    result = convert(make_pdf(), extract_pdf_attachments=True)
    assert "Embedded Attachments" not in result


def test_folder_paths_are_removed_from_names():
    result = convert(make_pdf("..\\..\\evil.csv"), extract_pdf_attachments=True)
    assert "- evil.csv" in result
    assert ".." not in result
