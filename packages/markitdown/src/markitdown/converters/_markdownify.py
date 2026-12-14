import re
from collections.abc import Iterable, Iterator
from typing import Any, Optional
from urllib.parse import quote, urlparse, urlunparse

import markdownify
from bs4 import Comment, Doctype, NavigableString, Tag

_PERCENT_ENCODED_OCTET = re.compile(r"%[0-9A-Fa-f]{2}")
_ORDERED_LIST_SEPARATOR = "\n\n<!-- -->\n\n"
_MAX_MARKDOWN_LIST_NUMBER = 999_999_999


def _quote_path_preserving_percent_encoded_octets(path: str) -> str:
    """Quote a URL path while preserving existing %HH byte encodings."""
    parts: list[str] = []
    last_end = 0

    for match in _PERCENT_ENCODED_OCTET.finditer(path):
        parts.append(quote(path[last_end : match.start()]))
        parts.append(match.group(0))
        last_end = match.end()

    parts.append(quote(path[last_end:]))
    return "".join(parts)


def _content_siblings(
    siblings: Iterable[Tag | NavigableString],
) -> Iterator[Tag | NavigableString]:
    for sibling in siblings:
        if isinstance(sibling, Tag) or (
            not isinstance(sibling, (Comment, Doctype)) and sibling.strip()
        ):
            yield sibling


def _previous_ordered_list(el: Tag) -> Optional[Tag]:
    # These containers add no visible Markdown around their children.
    containers = ("article", "div", "section")
    while True:
        for sibling in _content_siblings(el.previous_siblings):
            while isinstance(sibling, Tag) and sibling.name in containers:
                sibling = next(_content_siblings(reversed(sibling.contents)), None)
            if sibling is None:
                continue
            if not isinstance(sibling, Tag) or sibling.name != "ol":
                return None
            if sibling.find("li", recursive=False) is not None:
                return sibling
        parent = el.parent
        if parent is None or parent.name not in containers:
            return None
        el = parent


def _ordered_list_item_value(el: Tag) -> Optional[int]:
    value = el.get("value")
    if isinstance(value, str):
        # CommonMark ordered-list markers use up to nine unsigned digits.
        match = re.fullmatch(r"\+?0*([0-9]{1,9})", value.strip())
        if match is not None:
            return int(match[1])
    return None


class _CustomMarkdownify(markdownify.MarkdownConverter):
    """
    A custom version of markdownify's MarkdownConverter. Changes include:

    - Altering the default heading style to use '#', '##', etc.
    - Removing javascript hyperlinks.
    - Truncating images with large data:uri sources.
    - Ensuring URIs are properly escaped, and do not conflict with Markdown syntax
    """

    def __init__(self, **options: Any):
        options["heading_style"] = options.get("heading_style", markdownify.ATX)
        options["keep_data_uris"] = options.get("keep_data_uris", False)
        # Explicitly cast options to the expected type if necessary
        super().__init__(**options)

    def convert_hn(
        self,
        n: int,
        el: Any,
        text: str,
        convert_as_inline: Optional[bool] = False,
        **kwargs,
    ) -> str:
        """Same as usual, but be sure to start with a new line"""
        if not convert_as_inline:
            if not re.search(r"^\n", text):
                return "\n" + super().convert_hn(n, el, text, convert_as_inline)  # type: ignore

        return super().convert_hn(n, el, text, convert_as_inline)  # type: ignore

    def convert_a(
        self,
        el: Any,
        text: str,
        convert_as_inline: Optional[bool] = False,
        **kwargs,
    ):
        """Same as usual converter, but removes JavaScript links and escapes URIs."""
        prefix, suffix, text = markdownify.chomp(text)  # type: ignore
        if not text:
            return ""

        if el.find_parent("pre") is not None:
            return text

        href = el.get("href")
        title = el.get("title")

        # Escape URIs and skip non-http or file schemes
        if href:
            try:
                parsed_url = urlparse(href)  # type: ignore
                if parsed_url.scheme and parsed_url.scheme.lower() not in ["http", "https", "file"]:  # type: ignore
                    return "%s%s%s" % (prefix, text, suffix)
                href = urlunparse(
                    parsed_url._replace(
                        path=_quote_path_preserving_percent_encoded_octets(
                            parsed_url.path
                        )
                    )
                )  # type: ignore
            except ValueError:  # It's not clear if this ever gets thrown
                return "%s%s%s" % (prefix, text, suffix)

        # For the replacement see #29: text nodes underscores are escaped
        if (
            self.options["autolinks"]
            and text.replace(r"\_", "_") == href
            and not title
            and not self.options["default_title"]
        ):
            # Shortcut syntax
            return "<%s>" % href
        if self.options["default_title"] and not title:
            title = href
        title_part = ' "%s"' % title.replace('"', r"\"") if title else ""
        return (
            "%s[%s](%s%s)%s" % (prefix, text, href, title_part, suffix)
            if href
            else text
        )

    def convert_img(
        self,
        el: Any,
        text: str,
        convert_as_inline: Optional[bool] = False,
        **kwargs,
    ) -> str:
        """Same as usual converter, but removes data URIs"""

        alt = el.attrs.get("alt", None) or ""
        src = el.attrs.get("src", None) or ""
        data_src = el.attrs.get("data-src", None) or ""
        # Lazy-loading libraries commonly leave a tiny placeholder data URI in
        # src and put the real image in data-src. Prefer data-src when src
        # isn't a usable URL, so the placeholder doesn't win over actual
        # content. When keep_data_uris is set the caller explicitly wants the
        # embedded bytes, so a data URI in src is left alone.
        if data_src and (
            not src
            or (src[:5].lower() == "data:" and not self.options["keep_data_uris"])
        ):
            src = data_src
        title = el.attrs.get("title", None) or ""
        title_part = ' "%s"' % title.replace('"', r"\"") if title else ""
        # Remove all line breaks from alt
        alt = alt.replace("\n", " ")
        if (
            convert_as_inline
            and el.parent.name not in self.options["keep_inline_images_in"]
        ):
            return alt

        # Remove dataURIs
        if src[:5].lower() == "data:" and not self.options["keep_data_uris"]:
            src = src.split(",")[0] + "..."

        return "![%s](%s%s)" % (alt, src, title_part)

    def convert_input(
        self,
        el: Any,
        text: str,
        convert_as_inline: Optional[bool] = False,
        **kwargs,
    ) -> str:
        """Convert checkboxes to Markdown [x]/[ ] syntax."""

        if el.get("type") == "checkbox":
            return "[x] " if el.has_attr("checked") else "[ ] "
        return ""

    def convert_li(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
        parent = el.parent
        if parent is None or parent.name != "ol":
            return super().convert_li(el, text, *args, **kwargs)

        preceding_items = 0
        for sibling in el.previous_siblings:
            if isinstance(sibling, Tag) and sibling.name == "li":
                preceding_items += 1
                preceding_value = _ordered_list_item_value(sibling)
                if preceding_value is not None:
                    next_number = preceding_value + preceding_items
                    break
        else:
            start = str(parent.get("start", ""))
            first = int(start) if start.isdecimal() else 1
            next_number = first + preceding_items

        value = _ordered_list_item_value(el)
        number = next_number if value is None else value
        separator = ""
        if preceding_items and value is not None and value != next_number:
            # CommonMark only reads the starting number of each list.
            separator = _ORDERED_LIST_SEPARATOR
        elif preceding_items and number > _MAX_MARKDOWN_LIST_NUMBER:
            # Use a valid marker while the renderer continues the numbering.
            number = 1

        marker = f"{number}."
        content = (text or "").strip()
        if not content:
            return f"{separator}{marker}\n"

        lines = content.split("\n")
        indent = " " * (len(marker) + 1)
        lines[0] = f"{marker} {lines[0]}"
        lines[1:] = [indent + line if line else "" for line in lines[1:]]
        return separator + "\n".join(lines) + "\n"

    def convert_ol(self, el: Any, text: str, *args: Any, **kwargs: Any) -> str:
        rendered = super().convert_ol(el, text, *args, **kwargs)
        if not text.strip():
            return rendered

        if rendered.startswith("\n") and not rendered.startswith("\n\n"):
            # An empty first item or a start other than 1 needs a preceding
            # blank line to keep the list separate from its parent's text.
            if not rendered.startswith("\n1. "):
                rendered = "\n" + rendered
            following = next(_content_siblings(el.next_siblings), None)
            if following is not None and following.name not in ("ol", "ul"):
                # Following text belongs to the parent list item.
                rendered += "\n\n"

        if _previous_ordered_list(el) is not None:
            # Blank lines alone cannot separate consecutive ordered lists.
            return _ORDERED_LIST_SEPARATOR + rendered.lstrip("\n")
        return rendered

    def convert_u(
        self,
        el: Any,
        text: str,
        convert_as_inline: Optional[bool] = False,
        **kwargs,
    ) -> str:
        if not text.strip():
            return text

        prefix, suffix, text = markdownify.chomp(text)  # type: ignore
        if not text:
            return ""
        return f"{prefix}<u>{text}</u>{suffix}"

    def convert_strike(self, el: Any, text: str, *args, **kwargs) -> str:
        """Obsolete <strike> is still in the wild; treat it like <s>/<del>."""
        return self.convert_s(el, text, *args, **kwargs)  # type: ignore

    def convert_soup(self, soup: Any) -> str:
        return super().convert_soup(soup)  # type: ignore
