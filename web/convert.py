"""Browser glue for MarkItDown Web (runs inside Pyodide, loaded by worker.js).

Three of MarkItDown's dependencies can't run in the browser, so they are
replaced here before markitdown is imported:

* magika (file-type sniffing, needs onnxruntime): the user picks the format,
  and the file extension tells MarkItDown which converter to use instead.
* pypdfium2 (PDF page rendering, native code): pdfplumber imports it, but
  MarkItDown only extracts text, so it is never called.
* cryptography (used by pdfminer only to decrypt encrypted PDFs): its Rust
  extension aborts under Pyodide. Encrypted PDFs raise a clear error instead.
"""

import importlib.abc
import importlib.machinery
import io
import sys
import types


# --- magika: report "no guess" so MarkItDown relies on the file extension ---
class _NoGuess:
    status = "unavailable"


class _Magika:
    def identify_stream(self, stream):
        return _NoGuess()

    def identify_bytes(self, data):
        return _NoGuess()


_magika = types.ModuleType("magika")
_magika.Magika = _Magika
sys.modules.setdefault("magika", _magika)

# --- pypdfium2: empty placeholder module ---
sys.modules.setdefault("pypdfium2", types.ModuleType("pypdfium2"))


# --- cryptography: any import succeeds, any use raises a readable error ---
class _Unavailable:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("Encrypted or password-protected PDFs are not supported in the browser version.")


class _CryptographyStub(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path, target=None):
        if name == "cryptography" or name.startswith("cryptography."):
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
        return None

    def create_module(self, spec):
        module = types.ModuleType(spec.name)
        module.__path__ = []
        module.__getattr__ = lambda attr: type(attr, (_Unavailable,), {})
        return module

    def exec_module(self, module):
        pass


sys.meta_path.insert(0, _CryptographyStub())


_md = None


def reload():
    """Forget the loaded MarkItDown so it is re-imported on the next convert.

    MarkItDown's converters check for their optional packages when they are
    imported. The worker installs packages per format on demand, so after it
    installs new ones, MarkItDown must be imported again to notice them.
    """
    global _md
    _md = None
    for name in [n for n in sys.modules if n == "markitdown" or n.startswith("markitdown.")]:
        del sys.modules[name]


def convert(data, filename: str, extension: str) -> str:
    """Convert uploaded bytes (a JS Uint8Array) to Markdown."""
    global _md
    from markitdown import MarkItDown, StreamInfo

    if _md is None:
        _md = MarkItDown(enable_plugins=False)
    raw = bytes(data.to_py()) if hasattr(data, "to_py") else bytes(data)
    result = _md.convert_stream(
        io.BytesIO(raw),
        stream_info=StreamInfo(extension=extension or None, filename=filename),
    )
    return result.markdown
