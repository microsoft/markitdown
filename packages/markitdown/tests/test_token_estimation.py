"""Tests for optional token-estimation metadata and encoding."""

import sys
from types import ModuleType

import pytest

from markitdown import DocumentConverterResult
from markitdown import _token_estimator


def test_result_token_estimation_metadata_is_optional():
    result = DocumentConverterResult("converted", title="Example")

    assert result.markdown == "converted"
    assert result.title == "Example"
    assert result.estimated_token_count is None
    assert result.text_content == "converted"


def test_result_token_estimation_metadata_is_keyword_only():
    result = DocumentConverterResult("converted", estimated_token_count=4)

    assert result.estimated_token_count == 4
    with pytest.raises(TypeError):
        DocumentConverterResult("converted", None, 4)


def test_estimator_uses_requested_encoding(monkeypatch):
    calls = []

    class Encoding:
        def encode(self, text):
            assert text == "known text"
            return [1, 2, 3]

    tiktoken = ModuleType("tiktoken")

    def get_encoding(name):
        calls.append(name)
        return Encoding()

    tiktoken.get_encoding = get_encoding
    monkeypatch.setitem(sys.modules, "tiktoken", tiktoken)

    assert _token_estimator.estimate_token_count("known text", "test_encoding") == 3
    assert calls == ["test_encoding"]


def test_missing_tiktoken_has_installation_guidance(monkeypatch):
    def missing_module(name):
        assert name == "tiktoken"
        raise ModuleNotFoundError("No module named 'tiktoken'")

    monkeypatch.setattr(_token_estimator, "import_module", missing_module)

    with pytest.raises(ImportError, match=r"pip install 'markitdown\[tokens\]'"):
        _token_estimator.estimate_token_count("text")
