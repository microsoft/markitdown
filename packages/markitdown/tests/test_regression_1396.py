"""Regression test for preserving DOCX paragraph alignment."""

import io
import zipfile

from bs4 import BeautifulSoup

from markitdown import MarkItDown, StreamInfo


def test_docx_conversion_preserves_paragraph_alignment() -> None:
    stream = io.BytesIO()
    paragraphs = [
        ("left", "Left line"),
        ("center", "Middle line"),
        ("right", "Right line"),
    ]
    body = "".join(
        f'''    <w:p>
      <w:pPr><w:jc w:val="{alignment}"/></w:pPr>
      <w:r><w:t>{text}</w:t></w:r>
    </w:p>'''
        for alignment, text in paragraphs
    )
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""",
        )
        archive.writestr(
            "_rels/.rels",
            """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rIdDocument" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>""",
        )
        archive.writestr(
            "word/document.xml",
            f"""<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
{body}
  </w:body>
</w:document>""",
        )
    stream.seek(0)

    markdown = MarkItDown().convert(
        stream, stream_info=StreamInfo(extension=".docx")
    ).markdown

    spans = BeautifulSoup(markdown, "html.parser").find_all("span")
    assert [(span.get_text(), span.get("style")) for span in spans] == [
        (text, f"text-align: {alignment}; display: block")
        for alignment, text in paragraphs
    ]
