"""Resolve images stored in the attachments of a Jupyter Markdown cell."""

from base64 import b64encode
import re
from urllib.parse import unquote

from mistune import InlineParser, Markdown, import_plugin
from mistune.helpers import parse_link_href

# A title expanded at its use site may appear inside a Markdown table.
_TITLE_ESCAPES = str.maketrans(
    {"\\": "\\\\", '"': "&quot;", "|": "&#124;", "\n": "&#10;", "\r": "&#13;"}
)

_ENV = r"\\begin\{(?P<block_kind>[a-z]+\*?)\}[\s\S]*?\\end\{(?P=block_kind)\}"
_DISPLAY = r"(?<!\\)\$\$[\s\S]*?(?<!\\)\$\$|(?<!\\)\\\\\[[\s\S]*?(?<!\\)\\\\\]"
_INLINE = r"(?<![$\\])\$(?!\$)[\s\S]+?(?<![$\\])\$|(?<!\\)\\\\\([\s\S]*?(?<!\\)\\\\\)"


def _protect_math(markdown):
    """Treat notebook math as literal content when looking for images."""

    def block(parser, match, state):
        state.add_paragraph(match.group())
        return match.end()

    def inline(parser, match, state):
        state.append_token({"type": "text", "raw": match.group()})
        return match.end()

    markdown.block.register(
        "opaque_notebook_formula",
        _DISPLAY + "|" + _ENV,
        block,
        before=markdown.block.rules[0],
    )
    markdown.inline.register(
        "opaque_notebook_formula",
        _DISPLAY + "|" + _ENV + "|" + _INLINE,
        inline,
        before=markdown.inline.rules[0],
    )


def _attachment_uri(attachments: dict, name: str) -> str | None:
    bundle = attachments.get(name, attachments.get(unquote(name), {}))
    if not isinstance(bundle, dict):
        return None
    # Prefer a raster alternative that Markdown viewers can display inline.
    for mime in ("image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml"):
        if mime in bundle:
            value = bundle[mime]
            if isinstance(value, str):
                data = value
            elif isinstance(value, list) and all(
                isinstance(line, str) for line in value
            ):
                data = "".join(value)
            else:
                continue
            if mime == "image/svg+xml" and data.lstrip("\ufeff \t\r\n").startswith("<"):
                data = b64encode(data.encode()).decode("ascii")
            else:
                data = "".join(data.split())
            return f"data:{mime};base64,{data}"
    return None


class _ImageParser(InlineParser):
    def __init__(self):
        super().__init__()
        # Observe closing brackets separately, including adjacent nested labels.
        self.specification["link_close"] = r"\]"
        self.spans = []

    def parse_link_close(self, match, state):
        opener = state.brackets[-1] if state.brackets else None
        end = super().parse_link_close(match, state)
        if opener and opener.image and len(state.tokens) == opener.token_index + 1:
            token = state.tokens[-1]
            if token["type"] == "image" and token["attrs"]["url"].startswith(
                "attachment:"
            ):
                self.spans.append(
                    (state.src, opener.start - 2, match.start(), end, token)
                )
        return end


def _block_texts(md, source):
    state = md.block.state_cls()
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    state.process(source if source.endswith("\n") else source + "\n")
    for hook in md.before_parse_hooks:
        hook(md, state)
    md.block.parse(state)
    for hook in md.before_render_hooks:
        hook(md, state)

    def walk(tokens):
        for token in tokens:
            if "children" in token:
                yield from walk(token["children"])
            elif "text" in token:
                yield token["text"].strip(" \r\n\t\f")

    return list(walk(state.tokens)), state.env


def _after_occurrences(source: str, physical: int, count: int, char: str) -> int | None:
    # Block indentation can change columns, but not delimiters within an image.
    for _ in range(count):
        match = source.find(char, physical)
        if match == -1:
            return None
        physical = match + 1
    return physical


def resolve_notebook_images(source: str, attachments: dict) -> str:
    """Embed cell-local image attachments while retaining the original Markdown."""
    if (
        not isinstance(attachments, dict)
        or not attachments
        or "attachment:" not in source
        or "![" not in source
    ):
        return source
    inline = _ImageParser()
    plugins = [_protect_math] + [
        import_plugin(n)
        for n in ("strikethrough", "table", "url", "task_lists", "def_list")
    ]
    md = Markdown(inline=inline, plugins=plugins)
    # Container prefixes (for example '> ') are removed by the block parser.
    # Mark the image openers on a disposable block parse to recover their offsets.
    marker = "mdimageorigin"
    while marker in source:
        marker += "x"
    marked = re.sub(r"!\[", lambda m: f"![{marker}{m.start()}x", source)
    origin = re.compile(r"(?<=!\[)" + re.escape(marker) + r"(\d+)x")
    blocks, env = _block_texts(md, source)
    tagged, _ = _block_texts(md, marked)
    if len(blocks) != len(tagged):
        return source
    edits = []
    cache: dict[str, str | None] = {}
    for text, tagged_text in zip(blocks, tagged):
        if marker not in tagged_text or origin.sub("", tagged_text) != text:
            continue
        physical = {}
        removed = 0
        for match in origin.finditer(tagged_text):
            physical[match.start() - removed - 2] = int(match[1])
            removed += match.end() - match.start()
        inline.spans.clear()
        inline(text, env)
        for parsed, opener, close, end, token in inline.spans:
            if parsed != text or opener not in physical:
                continue
            url = token["attrs"]["url"]
            if url not in cache:
                cache[url] = _attachment_uri(
                    attachments, url.removeprefix("attachment:")
                )
            uri = cache[url]
            if not uri:
                continue
            suffix = _after_occurrences(
                source,
                physical[opener] + 2,
                text.count("]", opener + 2, close + 1),
                "]",
            )
            if suffix is None:
                continue
            stop = suffix
            if end > close + 1:
                delimiter = text[end - 1]
                stop = _after_occurrences(
                    source, suffix, text.count(delimiter, close + 1, end), delimiter
                )
                if stop is None:
                    continue
            # For inline images, replace only the URL. Keep the title, delimiters,
            # and physical quote/indentation prefixes exactly as written.
            if "ref" not in token:
                href, _ = parse_link_href(text, close + 2)
                if href:
                    pos = source.find(href, suffix, stop)
                    if pos >= 0:
                        edits.append((pos, pos + len(href), uri))
                        continue
            # The reference definition can also serve an ordinary link.
            # Expand this image at its use site without changing the definition.
            title = token["attrs"].get("title")
            if title:
                uri += f' "{title.translate(_TITLE_ESCAPES)}"'
            edits.append((suffix, stop, f"({uri})"))
    parts = []
    last = 0
    for start, end, replacement in sorted(edits):
        if start < last:
            continue
        parts.extend((source[last:start], replacement))
        last = end
    parts.append(source[last:])
    return "".join(parts)
