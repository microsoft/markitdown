import requests
from markitdown import MarkItDown
from markitdown.__about__ import __version__


def test_default_session_sets_markitdown_user_agent():
    md = MarkItDown()
    ua = md._requests_session.headers.get("User-Agent", "")
    assert ua.startswith(f"MarkItDown/{__version__}"), ua


def test_custom_session_preserves_caller_user_agent():
    session = requests.Session()
    session.headers["User-Agent"] = "CustomAgent/1.0"
    md = MarkItDown(requests_session=session)
    assert md._requests_session.headers["User-Agent"] == "CustomAgent/1.0"
