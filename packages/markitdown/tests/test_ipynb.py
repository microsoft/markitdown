import importlib.util
import io
import json
import sys
import types
import unittest


def _load_ipynb_converter():
    base = "packages/markitdown/src/markitdown"
    for pkg_name, pkg_path in [
        ("markitdown", base),
        ("markitdown.converters", f"{base}/converters"),
    ]:
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [pkg_path]
            sys.modules[pkg_name] = pkg

    for mod_name, mod_path in [
        ("markitdown._stream_info", f"{base}/_stream_info.py"),
        ("markitdown._exceptions", f"{base}/_exceptions.py"),
        ("markitdown._base_converter", f"{base}/_base_converter.py"),
        (
            "markitdown.converters._ipynb_converter",
            f"{base}/converters/_ipynb_converter.py",
        ),
    ]:
        if mod_name not in sys.modules:
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)

    return (
        sys.modules["markitdown._stream_info"].StreamInfo,
        sys.modules["markitdown.converters._ipynb_converter"].IpynbConverter,
    )


StreamInfo, IpynbConverter = _load_ipynb_converter()


class TestIpynbConverterAccepts(unittest.TestCase):
    def test_rejects_ordinary_json_with_nbformat_markers(self) -> None:
        converter = IpynbConverter()
        payload = json.dumps(
            {
                "description": "Mentions nbformat and nbformat_minor",
                "config": {"nbformat": "not-a-notebook", "nbformat_minor": "text"},
            }
        ).encode("utf-8")
        stream = io.BytesIO(payload)
        info = StreamInfo(extension=".json", mimetype="application/json")

        self.assertFalse(converter.accepts(stream, info))
        self.assertEqual(stream.tell(), 0)

    def test_accepts_valid_notebook_with_utf8_bom(self) -> None:
        converter = IpynbConverter()
        notebook = json.dumps(
            {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {},
                "cells": [{"cell_type": "markdown", "metadata": {}, "source": ["# Hi"]}],
            }
        ).encode("utf-8")
        stream = io.BytesIO(b"\xef\xbb\xbf" + notebook)
        info = StreamInfo(extension=".ipynb", mimetype="application/json")

        self.assertTrue(converter.accepts(stream, info))
        self.assertEqual(stream.tell(), 0)

    def test_handles_malformed_and_deeply_nested_json(self) -> None:
        converter = IpynbConverter()
        info = StreamInfo(extension=".json", mimetype="application/json")

        malformed = io.BytesIO(b'{"nbformat": 4, "nbformat_minor": ')
        self.assertFalse(converter.accepts(malformed, info))
        self.assertEqual(malformed.tell(), 0)

        nested = io.BytesIO((b'{"a":' * 2000) + b"1" + (b"}" * 2000))
        self.assertFalse(converter.accepts(nested, info))
        self.assertEqual(nested.tell(), 0)


if __name__ == "__main__":
    unittest.main()
