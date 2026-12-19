"""Render Tensorust public research snapshots without requesting linked pages."""

import html
import json
import re
from typing import Any, BinaryIO
from urllib.parse import quote, urlsplit

from .._base_converter import DocumentConverter, DocumentConverterResult
from .._stream_info import StreamInfo

_FEEDS = {
    "linkedin-jobs": ("Job", "title", "employer", "location", "salary"),
    "instagram-posts": ("Post", "profile", "likes", "comments"),
}


def _cell(value: Any) -> str:
    if value is None or value == "":
        return "—"
    text = html.escape(" ".join(str(value).split()), quote=False)
    return re.sub(r"([\\|*_\x60\[\]~])", r"\\\1", text)


def _link(label: str, url: Any, host: str) -> str:
    if not isinstance(url, str):
        return label
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in (host, "www." + host):
        return label
    return f"[{label}]({quote(url, safe=':/?&=%#+')})"


class TensorustFeedConverter(DocumentConverter):
    """Convert a bounded public jobs or post sample to a coverage-aware table."""

    def accepts(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> bool:
        url = stream_info.url or ""
        if not url.startswith("https://tools.tensorust.com/research-feeds/"):
            return False
        return stream_info.mimetype == "application/json" and urlsplit(url).path in {
            f"/research-feeds/{key}" for key in _FEEDS
        }

    def convert(
        self, file_stream: BinaryIO, stream_info: StreamInfo, **kwargs: Any
    ) -> DocumentConverterResult:
        snapshot = json.load(file_stream)
        status = snapshot["sample_status"]
        product = status["product"]
        items = snapshot["items"]
        if (
            product not in _FEEDS
            or urlsplit(stream_info.url or "").path != f"/research-feeds/{product}"
            or not isinstance(items, list)
            or len(items) != status["item_count"]
            or not isinstance(status["cap_reached"], bool)
            or any(item["sample_id"] != status["id"] for item in items)
        ):
            raise ValueError("Inconsistent research snapshot")

        title = _cell(snapshot["title"])
        lines = [
            f"# {title}",
            "",
            f"Observed: {_cell(status['observed_at'])} · Sample size: {len(items)}",
        ]
        if status["cap_reached"]:
            lines.append("- Sample limit reached.")
        for warning in status.get("warnings", []):
            lines.append(f"- {_cell(warning)}")
        if items:
            label, *fields = _FEEDS[product]
            host = "linkedin.com" if product == "linkedin-jobs" else "instagram.com"
            headers = [label, *(field.capitalize() for field in fields), "Published"]
            lines += [
                "",
                "| " + " | ".join(headers) + " |",
                "| " + " | ".join("---" for _ in headers) + " |",
            ]
            for item in items:
                cells = [_link(_cell(item["id"]), item.get("url"), host)]
                cells.extend(_cell(item.get(field)) for field in fields)
                cells.append(_cell(item.get("published_at")))
                lines.append("| " + " | ".join(cells) + " |")
        if status.get("review_url"):
            lines.extend(
                [
                    "",
                    _link("Review sample", status["review_url"], "tools.tensorust.com"),
                ]
            )
        return DocumentConverterResult(title=title, markdown="\n".join(lines))
