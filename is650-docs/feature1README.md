The plain-text VCF converter decodes input, validates the required header and tab-separated record structure, and renders metadata plus variant data as Markdown. It preserves empty fields, escapes table pipes and line breaks, and is registered for `.vcf` extensions and VCF MIME types.

**Validation:** `pytest packages/markitdown/tests/test_vcf.py` — 16 passed.

**Files modified:** `packages/markitdown/src/markitdown/_markitdown.py`, `packages/markitdown/src/markitdown/converters/__init__.py`.

**Files created:** `packages/markitdown/src/markitdown/converters/_vcf_converter.py`, `packages/markitdown/tests/test_vcf.py`.