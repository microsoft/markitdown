"""Offline conversion of explicitly requested public research feeds."""

import io
import json
from unittest.mock import Mock

import pytest
import requests

from markitdown import MarkItDown, StreamInfo
from markitdown.converters import TensorustFeedConverter

BASE = "https://tools.tensorust.com/research-feeds/"


def convert(product, items, capped=True):
    fields = (
        "keywords=engineer&location=London"
        if product == "linkedin-jobs"
        else "target=example"
    )
    url = BASE + product + "?format=json&channel=markitdown&" + fields
    payload = {
        "title": "Public sample",
        "sample_status": {
            "id": "snapshot",
            "observed_at": "2026-01-10T08:00:00Z",
            "product": product,
            "item_count": len(items),
            "cap_reached": capped,
            "warnings": ["<cached>"],
            "review_url": "https://tools.tensorust.com/" + product,
        },
        "items": [{"sample_id": "snapshot", **item} for item in items],
    }
    response = requests.Response()
    response.url = url
    response.status_code = 200
    response.headers["content-type"] = "application/json; charset=utf-8"
    response.raw = io.BytesIO(json.dumps(payload).encode())
    session = Mock(spec=requests.Session)
    session.get.return_value = response
    result = MarkItDown(requests_session=session).convert_uri(url)
    session.get.assert_called_once_with(url, stream=True)
    return result.markdown


def test_job_feed_escapes_table_and_preserves_coverage():
    job = {
        "id": "linkedin:42",
        "title": "Data | Developer\nRemote",
        "employer": "[Example](https://example.org)",
        "salary": None,
        "url": "https://www.linkedin.com/jobs/view/42/",
    }
    md = convert("linkedin-jobs", [job])
    assert "[linkedin:42](https://www.linkedin.com/jobs/view/42/)" in md
    assert r"Data \| Developer Remote" in md
    assert r"\[Example\]" in md
    assert "Sample limit reached" in md
    assert "2026-01-10T08:00:00Z" in md
    assert "&lt;cached&gt;" in md
    assert "[Review sample](https://tools.tensorust.com/linkedin-jobs)" in md


def test_unknown_counts_remain_distinct_from_zero():
    post = {
        "id": "instagram:id",
        "profile": "example",
        "likes": 0,
        "comments": None,
        "url": "https://example.org/fake",
    }
    md = convert("instagram-posts", [post], capped=False)
    assert "| instagram:id | example | 0 | — | — |" in md
    assert "example.org" not in md
    assert "Sample limit reached" not in md


def test_empty_sample_keeps_metadata():
    md = convert("linkedin-jobs", [], capped=False)
    assert "Sample size: 0" in md
    assert "| Job |" not in md


@pytest.mark.parametrize(
    "url, mime",
    [
        (None, "application/json"),
        (BASE + "linkedin-jobs", "application/rss+xml"),
        (BASE + "other", "application/json"),
        (
            "https://tools.tensorust.com.example.org/research-feeds/linkedin-jobs",
            "application/json",
        ),
    ],
)
def test_leaves_unrelated_formats_alone(url, mime):
    assert not TensorustFeedConverter().accepts(
        io.BytesIO(), StreamInfo(url=url, mimetype=mime)
    )
