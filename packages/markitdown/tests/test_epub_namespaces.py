"""EPUB XML prefix independence."""

import io
import zipfile

import pytest

from markitdown import StreamInfo
from markitdown.converters import EpubConverter


@pytest.mark.parametrize(
    ("container_prefix", "package_prefix", "metadata_prefix"),
    [("", "", "dc"), ("ocf", "", "dc"), ("", "", "dct")],
)
def test_epub_resolves_elements_by_namespace(
    container_prefix, package_prefix, metadata_prefix
):
    ocf = f"{container_prefix}:" if container_prefix else ""
    opf = f"{package_prefix}:" if package_prefix else ""
    ocf_ns = f"xmlns:{container_prefix}" if container_prefix else "xmlns"
    opf_ns = f"xmlns:{package_prefix}" if package_prefix else "xmlns"
    dc = f"{metadata_prefix}:"
    container = f"""<{ocf}container version="1.0"
      {ocf_ns}="urn:oasis:names:tc:opendocument:xmlns:container">
      <{ocf}rootfiles>
        <{ocf}rootfile full-path="EPUB/book.opf" media-type="application/oebps-package+xml"/>
      </{ocf}rootfiles>
    </{ocf}container>"""
    package = f"""<{opf}package version="3.0" unique-identifier="id"
      {opf_ns}="http://www.idpf.org/2007/opf" xmlns:{metadata_prefix}="http://purl.org/dc/elements/1.1/">
      <{opf}metadata>
        <{dc}identifier id="id">urn:example:book</{dc}identifier>
        <{dc}title>Namespace test book</{dc}title>
        <{dc}language>en</{dc}language>
        <{opf}meta property="dcterms:modified">2026-01-01T00:00:00Z</{opf}meta>
      </{opf}metadata>
      <{opf}manifest>
        <{opf}item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
        <{opf}item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
      </{opf}manifest>
      <{opf}spine><{opf}itemref idref="chapter"/></{opf}spine>
    </{opf}package>"""
    chapter = (
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        "<head><title>Chapter</title></head><body><p>Chapter body.</p></body></html>"
    )
    nav = (
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Contents</title></head><body><nav epub:type="toc">'
        '<ol><li><a href="chapter.xhtml">Chapter</a></li></ol></nav></body></html>'
    )
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("EPUB/book.opf", package)
        archive.writestr("EPUB/chapter.xhtml", chapter)
        archive.writestr("EPUB/nav.xhtml", nav)
    stream.seek(0)

    result = EpubConverter().convert(stream, StreamInfo(extension=".epub"))

    assert result.title == "Namespace test book"
    assert "Chapter body." in result.markdown
