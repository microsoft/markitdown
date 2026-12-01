"""Converts RFC 822 email (.eml) files to markdown.

Uses only the standard library: ``email`` parses the message, including
RFC 2047 encoded headers and multipart bodies, so no extra dependency is
needed for this format.
"""

import email
from email import policy
from email.message import Message
from typing import Any, BinaryIO, Iterator, List, Optional

from .._stream_info import StreamInfo
from .._base_converter import DocumentConverter, DocumentConverterResult
from ._html_converter import HtmlConverter

ACCEPTED_FILE_EXTENSIONS = [".eml"]

# Prefixes, not exact values: mail clients emit parameterised types such as
# "message/rfc822; format=fixed", which an equality check would reject.
ACCEPTED_MIME_TYPE_PREFIXES = [
    "message/rfc822",
    "application/rfc822",
    "message/global",  # RFC 6532 internationalized email
]

# Headers worth showing, in the order they are printed
DISPLAY_HEADERS = ["From", "To", "Cc", "Bcc", "Date", "Subject"]


class EmlConverter(DocumentConverter):
    """Converts .eml email files to markdown.

    Extracts the headers a reader needs, the message body (preferring plain
    text and falling back to the HTML part converted to markdown), and the
    names of any attachments. Attachment contents are not inlined.
    """

    def accepts(
        self,
        file_stream: BinaryIO,
        stream_info: StreamInfo,
        **kwargs: Any,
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
        **kwargs: Any,
    ) -> DocumentConverterResult:
        raw = file_stream.read()
        if isinstance(raw, str):
            raw = raw.encode("utf-8", errors="replace")

        # policy.default decodes RFC 2047 encoded headers (including non-ASCII
        # subjects) and handles multipart structure without manual splitting.
        message: Message = email.message_from_bytes(raw, policy=policy.default)

        subject = self._header(message, "Subject")

        markdown = "# Email Message\n\n"
        for name in DISPLAY_HEADERS:
            value = self._header(message, name)
            if value:
                markdown += f"**{name}:** {value}\n"

        body = self._body_markdown(message)
        markdown += "\n## Content\n\n"
        markdown += body if body else "*(no text content)*"

        attachments = self._attachment_names(message)
        if attachments:
            markdown += "\n\n## Attachments\n\n"
            for name in attachments:
                markdown += f"- {name}\n"

        return DocumentConverterResult(
            markdown=markdown.strip(),
            title=subject,
        )

    def _header(self, message: Message, name: str) -> Optional[str]:
        """Returns a decoded header value, or None when it is absent."""
        value = message.get(name)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _body_markdown(self, message: Message) -> str:
        """Returns the readable body as markdown, concatenating every text part.

        A message can carry several body parts that all belong to the readable
        text: a plain part followed by appended quoted chunks, or a digest of
        several messages. Returning at the first non-empty part would drop the
        rest, so every body part is collected in document order.
        """
        chunks: List[str] = []
        for part in self._iter_body_parts(message):
            content = self._part_text(part)
            if not content:
                continue
            if part.get_content_subtype() == "html":
                content = self._html_to_markdown(content)
            content = content.strip()
            if content:
                chunks.append(content)
        return "\n\n".join(chunks)

    def _iter_body_parts(self, part: Message) -> Iterator[Message]:
        """Yields the text parts that make up the readable body, in order.

        Skips attachments, and inside a ``multipart/alternative`` yields only
        the selected alternative so the same content is not printed twice.
        """
        if part.is_multipart():
            if part.get_content_subtype() == "alternative":
                selected = self._select_alternative(part)
                if selected is not None:
                    yield from self._iter_body_parts(selected)
                return
            for child in part.get_payload():
                if isinstance(child, Message):
                    yield from self._iter_body_parts(child)
            return

        if part.get_content_maintype() != "text":
            return
        if part.get_filename():
            return
        yield part

    def _select_alternative(self, part: Message) -> Optional[Message]:
        """Picks one child of a multipart/alternative, preferring plain text."""
        children = [c for c in part.get_payload() if isinstance(c, Message)]
        for subtype in ("plain", "html"):
            for child in children:
                if child.get_content_subtype() == subtype and not child.get_filename():
                    return child
        return children[0] if children else None

    def _part_text(self, part: Message) -> str:
        """Decodes one MIME part to text, tolerating unknown charsets."""
        try:
            content = part.get_content()
        except (LookupError, UnicodeDecodeError):
            payload = part.get_payload(decode=True) or b""
            content = payload.decode("utf-8", errors="replace")
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        return str(content).strip()

    def _html_to_markdown(self, html: str) -> str:
        """Reuses the HTML converter so nested markup matches other formats."""
        try:
            result = HtmlConverter().convert_string(html)
            return result.markdown.strip()
        except Exception:
            # The HTML part is malformed; the raw text is still better than nothing
            return html.strip()

    def _attachment_names(self, message: Message) -> List[str]:
        """Returns attachment filenames, ignoring inline images without one."""
        names: List[str] = []
        try:
            parts = list(message.iter_attachments())
        except (AttributeError, KeyError):
            return names
        for part in parts:
            # A part without a filename is still content the reader is losing,
            # so fall back to its content type rather than dropping it.
            names.append(part.get_filename() or part.get_content_type())
        return names
