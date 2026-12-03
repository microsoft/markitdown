Implemented optional `cl100k_base` token estimation with lazy `tiktoken` loading, result metadata, stderr reporting, and batch manifest counts. Disabled mode preserves the existing manifest and output behavior; estimation failures are surfaced.

**Validation:** `PYTHONPATH=packages/markitdown/src pytest packages/markitdown/tests/test_cli_misc.py -k "not cu_file_types" packages/markitdown/tests/test_token_estimation.py` — 32 passed, 9 deselected.

**Files modified:** `packages/markitdown/README.md`, `packages/markitdown/pyproject.toml`, `packages/markitdown/src/markitdown/__main__.py`, `packages/markitdown/src/markitdown/_base_converter.py`, `packages/markitdown/tests/test_cli_misc.py`. 

**Files created:** `packages/markitdown/src/markitdown/_token_estimator.py`, `packages/markitdown/tests/test_token_estimation.py`. Existing edits in the CLI and CLI tests were preserved.