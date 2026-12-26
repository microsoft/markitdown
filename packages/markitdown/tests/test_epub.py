"""EPUB conversion, archive paths, metadata, and embedded images."""

import io
import zipfile

import pytest

from markitdown import ArchiveLimitExceeded, ArchiveLimits, MarkItDown, StreamInfo
from markitdown._archive import archive_context
from markitdown.converters import EpubConverter

if __name__ == "__main__":
    from _archive_helpers import (
        _UNSUPPORTED_METHODS,
        _limits,
        _understated_member_archive,
        _zip,
    )
else:
    from ._archive_helpers import (
        _UNSUPPORTED_METHODS,
        _limits,
        _understated_member_archive,
        _zip,
    )

# Archive href resolution

CONTAINER_XML = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

CHAPTER_XHTML = """<html xmlns="http://www.w3.org/1999/xhtml">
  <body><h1>{title}</h1><p>{body}</p></body>
</html>
"""


def _build_epub(
    manifest_items,
    spine_ids,
    documents,
    *,
    unique_identifier="id",
    extra_metadata="",
    collections="",
) -> io.BytesIO:
    """Assemble a minimal EPUB from manifest entries and ZIP member names."""
    manifest = "\n".join(
        f'<item id="{item_id}" href="{href}" media-type="application/xhtml+xml"/>'
        for item_id, href in manifest_items
    )
    spine = "\n".join(f'<itemref idref="{item_id}"/>' for item_id in spine_ids)
    opf = f"""<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="{unique_identifier}">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>Encoded Hrefs</dc:title>
    {extra_metadata}
  </metadata>
  <manifest>{manifest}</manifest>
  <spine>{spine}</spine>
  {collections}
</package>
"""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER_XML)
        z.writestr("OEBPS/content.opf", opf)
        for name, (title, body) in documents.items():
            z.writestr(name, CHAPTER_XHTML.format(title=title, body=body))
    buffer.seek(0)
    return buffer


def _convert(stream: io.BytesIO) -> str:
    result = EpubConverter().convert(
        stream, StreamInfo(mimetype="application/epub+zip", extension=".epub")
    )
    # markdownify escapes underscores, so compare against unescaped text
    return result.markdown.replace("\\", "")


def test_percent_encoded_href_resolves_to_zip_entry() -> None:
    """A space in a filename arrives percent-encoded in the manifest href."""
    stream = _build_epub(
        manifest_items=[("c1", "chapter%201.xhtml"), ("c2", "plain.xhtml")],
        spine_ids=["c1", "c2"],
        documents={
            "OEBPS/chapter 1.xhtml": ("First", "SPACED_BODY"),
            "OEBPS/plain.xhtml": ("Second", "PLAIN_BODY"),
        },
    )

    markdown = _convert(stream)

    assert "SPACED_BODY" in markdown, "percent-encoded href must resolve to its entry"
    assert "PLAIN_BODY" in markdown, "unencoded hrefs must keep working"
    assert markdown.index("SPACED_BODY") < markdown.index(
        "PLAIN_BODY"
    ), "spine order is preserved"


def test_non_ascii_percent_encoded_href_resolves() -> None:
    """Non-ASCII filenames are percent-encoded UTF-8 in the manifest href."""
    stream = _build_epub(
        manifest_items=[("c1", "cap%C3%ADtulo.xhtml")],
        spine_ids=["c1"],
        documents={"OEBPS/capítulo.xhtml": ("Capítulo", "ACCENTED_BODY")},
    )

    assert "ACCENTED_BODY" in _convert(stream)


def test_literally_encoded_zip_entry_still_resolves() -> None:
    """An archive storing the encoded name verbatim keeps working."""
    stream = _build_epub(
        manifest_items=[("c1", "chapter%201.xhtml")],
        spine_ids=["c1"],
        documents={"OEBPS/chapter%201.xhtml": ("Literal", "LITERAL_BODY")},
    )

    assert "LITERAL_BODY" in _convert(stream)


def test_parent_relative_href_resolves() -> None:
    """Hrefs may point outside the OPF's own directory."""
    stream = _build_epub(
        manifest_items=[("c1", "../shared/chapter.xhtml")],
        spine_ids=["c1"],
        documents={"shared/chapter.xhtml": ("Shared", "SHARED_BODY")},
    )

    assert "SHARED_BODY" in _convert(stream)


# Conversion regressions


@pytest.mark.parametrize(
    ("unique_identifier", "additional_identifier", "expected"),
    [
        ("id", '<dc:identifier id="id">urn:example:primary</dc:identifier>', "primary"),
        (
            " &#x9;id&#xA;",
            '<dc:identifier id="&#xD;id ">urn:example:primary</dc:identifier>',
            "primary",
        ),
        (
            "id",
            '<bib:identifier xmlns:bib="http://purl.org/dc/elements/1.1/" '
            'id="id">urn:example:primary</bib:identifier>',
            "primary",
        ),
        (
            "id",
            '<dc:identifier id="other">urn:example:other</dc:identifier>',
            "secondary",
        ),
        ("id", '<dc:identifier id="id"> </dc:identifier>', "secondary"),
        (" ", "<dc:identifier>urn:example:other</dc:identifier>", "secondary"),
        (
            "id",
            '<dc:identifier id="id&#xA0;">urn:example:other</dc:identifier>',
            "secondary",
        ),
    ],
    ids=[
        "primary-listed-second",
        "xml-whitespace",
        "other-prefix",
        "missing-reference",
        "empty-value",
        "blank-reference",
        "non-xml-whitespace",
    ],
)
def test_epub_publication_identifier(
    unique_identifier: str, additional_identifier: str, expected: str
) -> None:
    stream = _build_epub(
        manifest_items=[("c1", "chapter.xhtml")],
        spine_ids=["c1"],
        documents={"OEBPS/chapter.xhtml": ("Chapter", "Chapter text.")},
        unique_identifier=unique_identifier,
        extra_metadata=(
            '<dc:identifier id="secondary">urn:example:secondary</dc:identifier>'
            + additional_identifier
        ),
    )

    result = MarkItDown().convert_stream(
        stream, stream_info=StreamInfo(extension=".epub")
    )

    identifiers = [
        line
        for line in result.markdown.splitlines()
        if line.startswith("**Identifier:**")
    ]
    assert identifiers == [f"**Identifier:** urn:example:{expected}"]


@pytest.mark.parametrize(
    ("publication_metadata", "expected"),
    [
        (
            '<dc:identifier id="book">urn:example:publication</dc:identifier>',
            "publication",
        ),
        (
            '<bib:identifier xmlns:bib="http://purl.org/dc/elements/1.1/">'
            "urn:example:publication</bib:identifier>",
            "publication",
        ),
        (
            "<dc:identifier> </dc:identifier>"
            '<bib:identifier xmlns:bib="http://purl.org/dc/elements/1.1/">'
            "urn:example:first</bib:identifier>"
            "<dc:identifier>urn:example:last</dc:identifier>",
            "first",
        ),
        ("", None),
        (
            '<dc:identifier xmlns:dc="urn:other">urn:example:foreign</dc:identifier>',
            None,
        ),
    ],
    ids=[
        "publication",
        "other-prefix",
        "first-nonempty",
        "collection-only",
        "foreign-namespace",
    ],
)
def test_epub_ignores_identifier_from_collection_metadata(
    publication_metadata: str, expected: str | None
) -> None:
    stream = _build_epub(
        manifest_items=[("c1", "chapter.xhtml")],
        spine_ids=["c1"],
        documents={"OEBPS/chapter.xhtml": ("Chapter", "Chapter text.")},
        extra_metadata=publication_metadata,
        collections=(
            '<collection role="index">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="id">urn:example:index</dc:identifier>'
            '</metadata><link href="chapter.xhtml"/></collection>'
        ),
    )

    result = MarkItDown().convert_stream(
        stream, stream_info=StreamInfo(extension=".epub")
    )

    assert "urn:example:index" not in result.markdown
    if expected is None:
        assert "**Identifier:**" not in result.markdown
    else:
        assert f"**Identifier:** urn:example:{expected}" in result.markdown


def test_epub_metadata_nodevalue():
    from defusedxml.minidom import parseString
    from markitdown.converters._epub_converter import EpubConverter

    xml_data = (
        '<package xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title><span>Structured</span> Title</dc:title>"
        "<dc:creator><name>Author 1</name></dc:creator>"
        "<dc:creator>Author 2</dc:creator>"
        "<dc:publisher></dc:publisher>"
        "<dc:description/>"
        "</package>"
    )
    dom = parseString(xml_data)
    converter = EpubConverter()

    title = converter._get_text_from_node(dom, "dc:title")
    assert title == "Structured Title"

    creators = converter._get_all_texts_from_nodes(dom, "dc:creator")
    assert creators == ["Author 1", "Author 2"]

    publisher = converter._get_text_from_node(dom, "dc:publisher")
    assert publisher is None

    missing = converter._get_text_from_node(dom, "dc:date")
    assert missing is None


_EPUB_CONTAINER = (
    '<?xml version="1.0"?>'
    '<container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
    '<rootfiles><rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)

_EPUB_OPF = (
    '<?xml version="1.0"?>'
    '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" '
    'unique-identifier="id">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
    "<dc:title>Example book</dc:title></metadata>"
    '<manifest><item id="c1" href="ch1.xhtml" '
    'media-type="application/xhtml+xml"/></manifest>'
    '<spine><itemref idref="c1"/></spine></package>'
)

_EPUB_CHAPTER = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
    "<p>Chapter text.</p>"
    '<img alt="diagram" src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="/>'
    "</body></html>"
)


def _build_epub_with_data_uri() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", _EPUB_CONTAINER)
        zf.writestr("OEBPS/content.opf", _EPUB_OPF)
        zf.writestr("OEBPS/ch1.xhtml", _EPUB_CHAPTER)
    return buf.getvalue()


def test_epub_honors_keep_data_uris() -> None:
    """EPUB chapters must be converted with the options the caller passed."""
    result = MarkItDown().convert_stream(
        io.BytesIO(_build_epub_with_data_uri()),
        stream_info=StreamInfo(extension=".epub"),
        keep_data_uris=True,
    )

    assert (
        "![diagram](data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==)" in result.markdown
    )


def test_epub_truncates_data_uris_by_default() -> None:
    """Without the option, the default truncation must still apply."""
    result = MarkItDown().convert_stream(
        io.BytesIO(_build_epub_with_data_uri()),
        stream_info=StreamInfo(extension=".epub"),
    )

    assert "![diagram](data:image/png;base64...)" in result.markdown
    assert "iVBORw0KGgo" not in result.markdown


def test_epub_metadata_and_text_are_unchanged() -> None:
    """The rest of the conversion must not move."""
    result = MarkItDown().convert_stream(
        io.BytesIO(_build_epub_with_data_uri()),
        stream_info=StreamInfo(extension=".epub"),
    )

    assert result.title == "Example book"
    assert "**Title:** Example book" in result.markdown
    assert "Chapter text." in result.markdown


# Archive limits


@pytest.fixture(scope="module")
def converter():
    return MarkItDown()


def _epub(large_part):
    parts = {
        "META-INF/container.xml": b'<container><rootfile full-path="book.opf"/></container>',
        "book.opf": b'<package><manifest><item id="c" href="chapter.xhtml"/></manifest><spine><itemref idref="c"/></spine></package>',
        "chapter.xhtml": b"<html><body>chapter</body></html>",
    }
    parts[large_part] += b" " * 512
    return _zip(parts.items())


@pytest.mark.parametrize(
    "part", ["META-INF/container.xml", "book.opf", "chapter.xhtml"]
)
@pytest.mark.parametrize("nested", [False, True])
def test_all_epub_reads_are_bounded(converter, part, nested):
    epub = _epub(part)
    limits = _limits(max_compression_ratio=2, ratio_grace_bytes=256)
    with pytest.raises(ArchiveLimitExceeded, match="compression ratio"):
        if nested:
            converter.convert_stream(
                _zip([("book.epub", epub.getvalue())], zipfile.ZIP_STORED),
                stream_info=StreamInfo(extension=".zip"),
                archive_limits=limits,
            )
        else:
            EpubConverter().convert(
                epub, StreamInfo(extension=".epub"), archive_limits=limits
            )


@pytest.mark.parametrize("compression", _UNSUPPORTED_METHODS)
def test_epub_rejects_unsupported_members(compression):
    stream = _understated_member_archive(compression, name="META-INF/container.xml")
    limits = ArchiveLimits(max_member_bytes=16, max_total_bytes=16)
    with pytest.raises(ArchiveLimitExceeded, match="Unsupported ZIP compression"):
        with archive_context(limits):
            EpubConverter().convert(stream, StreamInfo(extension=".epub"))


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
