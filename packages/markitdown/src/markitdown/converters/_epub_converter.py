import os
import io
import posixpath
from urllib.parse import unquote
from defusedxml import minidom
from xml.dom.minidom import Document, Element

from typing import BinaryIO, Any, Dict, List, Set

from ._html_converter import HtmlConverter
from .._base_converter import DocumentConverterResult
from .._stream_info import StreamInfo
from .._archive import open_archive

ACCEPTED_MIME_TYPE_PREFIXES = [
    "application/epub",
    "application/epub+zip",
    "application/x-epub+zip",
]

ACCEPTED_FILE_EXTENSIONS = [".epub"]

DUBLIN_CORE_NAMESPACE = "http://purl.org/dc/elements/1.1/"
XML_WHITESPACE = " \t\r\n"

MIME_TYPE_MAPPING = {
    ".html": "text/html",
    ".xhtml": "application/xhtml+xml",
}


class EpubConverter(HtmlConverter):
    """
    Converts EPUB files to Markdown. Style information (e.g., headings) and tables are preserved where possible.
    """

    def __init__(self):
        super().__init__()
        self._html_converter = HtmlConverter()

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> bool:
        mimetype = (stream_info.mimetype or "").lower()
        extension = (stream_info.extension or "").lower()

        if extension in ACCEPTED_FILE_EXTENSIONS:
            return True

        for prefix in ACCEPTED_MIME_TYPE_PREFIXES:
            if mimetype.startswith(prefix):
                return True

        return False

    def convert(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,  # Options to pass to the converter
    ) -> DocumentConverterResult:
        with open_archive(file_stream, limits=kwargs.pop("archive_limits", None)) as z:
            # Extracts metadata (title, authors, language, publisher, date, description, cover) from an EPUB file.

            # Locate content.opf
            container_dom = minidom.parseString(z.read_bytes("META-INF/container.xml"))
            opf_path = container_dom.getElementsByTagName("rootfile")[0].getAttribute(
                "full-path"
            )

            # Parse content.opf
            opf_dom = minidom.parseString(z.read_bytes(opf_path))
            metadata: Dict[str, Any] = {
                "title": self._get_text_from_node(opf_dom, "dc:title"),
                "authors": self._get_all_texts_from_nodes(opf_dom, "dc:creator"),
                "language": self._get_text_from_node(opf_dom, "dc:language"),
                "publisher": self._get_text_from_node(opf_dom, "dc:publisher"),
                "date": self._get_text_from_node(opf_dom, "dc:date"),
                "description": self._get_text_from_node(opf_dom, "dc:description"),
                "identifier": self._get_publication_identifier(opf_dom),
            }

            # Extract manifest items (ID → href mapping)
            manifest = {
                item.getAttribute("id"): item.getAttribute("href")
                for item in opf_dom.getElementsByTagName("item")
            }

            # Extract spine order (ID refs)
            spine_items = opf_dom.getElementsByTagName("itemref")
            spine_order = [item.getAttribute("idref") for item in spine_items]

            # Convert spine order to actual file paths
            base_path = "/".join(
                opf_path.split("/")[:-1]
            )  # Get base directory of content.opf
            zip_names = set(z.namelist())
            spine = [
                self._resolve_manifest_href(manifest[item_id], base_path, zip_names)
                for item_id in spine_order
                if item_id in manifest
            ]

            # Extract and convert the content
            markdown_content: List[str] = []
            for file in spine:
                if file in z.namelist():
                    with io.BytesIO(z.read_bytes(file)) as f:
                        filename = os.path.basename(file)
                        extension = os.path.splitext(filename)[1].lower()
                        mimetype = MIME_TYPE_MAPPING.get(extension)
                        converted_content = self._html_converter.convert(
                            f,
                            StreamInfo(
                                mimetype=mimetype,
                                extension=extension,
                                filename=filename,
                            ),
                            **kwargs,
                        )
                        markdown_content.append(converted_content.markdown.strip())

            # Format and add the metadata
            metadata_markdown = []
            for key, value in metadata.items():
                if isinstance(value, list):
                    value = ", ".join(value)
                if value:
                    metadata_markdown.append(f"**{key.capitalize()}:** {value}")

            markdown_content.insert(0, "\n".join(metadata_markdown))

            return DocumentConverterResult(
                markdown="\n\n".join(markdown_content), title=metadata["title"]
            )

    def _resolve_manifest_href(
        self, href: str, base_path: str, zip_names: Set[str]
    ) -> str:
        """Resolve a manifest href to the matching ZIP entry name.

        Manifest hrefs are URI references relative to the OPF, so reserved
        characters such as spaces arrive percent-encoded, while ZIP entry names
        are not encoded. Prefer the decoded form, but fall back to the raw href
        so archives that store a literally-encoded name still resolve.
        """
        candidates: List[str] = []
        for candidate in (unquote(href), href):
            resolved = posixpath.join(base_path, candidate) if base_path else candidate
            resolved = posixpath.normpath(resolved)
            if resolved not in candidates:
                candidates.append(resolved)

        for candidate in candidates:
            if candidate in zip_names:
                return candidate

        return candidates[0]

    def _get_publication_identifier(self, dom: Document) -> str | None:
        """Prefer the identifier named by the package's unique-identifier attribute."""
        package = dom.documentElement
        assert package is not None
        primary_id = package.getAttribute("unique-identifier").strip(XML_WHITESPACE)
        fallback = None
        for node in dom.getElementsByTagNameNS(DUBLIN_CORE_NAMESPACE, "identifier"):
            metadata = node.parentNode
            if not (
                isinstance(metadata, Element)
                and metadata.parentNode is package
                and metadata.localName == "metadata"
                and metadata.namespaceURI == package.namespaceURI
            ):
                continue
            value = self._get_node_text(node)
            if not value:
                continue
            if (
                not primary_id
                or node.getAttribute("id").strip(XML_WHITESPACE) == primary_id
            ):
                return value
            if fallback is None:
                fallback = value
        return fallback

    def _get_text_from_node(self, dom: Document, tag_name: str) -> str | None:
        """Convenience function to extract a single occurrence of a tag (e.g., title)."""
        texts = self._get_all_texts_from_nodes(dom, tag_name)
        if len(texts) > 0:
            return texts[0]
        else:
            return None

    def _get_all_texts_from_nodes(self, dom: Document, tag_name: str) -> List[str]:
        """Helper function to extract all occurrences of a tag (e.g., multiple authors)."""
        texts: List[str] = []
        for node in dom.getElementsByTagName(tag_name):
            text_val = self._get_node_text(node)
            if text_val:
                texts.append(text_val)
        return texts

    def _get_node_text(self, node: Element) -> str:
        text_parts: List[str] = []
        self._collect_node_text(node, text_parts)
        return "".join(text_parts).strip()

    def _collect_node_text(self, node: Any, text_parts: List[str]) -> None:
        """Recursively collect text node values from a DOM node."""
        for child in node.childNodes:
            if child.nodeType in (child.TEXT_NODE, child.CDATA_SECTION_NODE):
                if child.nodeValue:
                    text_parts.append(child.nodeValue)
            elif child.hasChildNodes():
                self._collect_node_text(child, text_parts)
