The batch CLI recursively converts a directory with preserved layout, bounded parallel workers, and an atomically written JSON manifest. Unsupported or unreadable files do not stop later conversions; the command exits 0 only when all conversions and manifest writes succeed.

**Validation:** `PYTHONPATH=packages/markitdown/src pytest packages/markitdown/tests/test_cli_misc.py -k "not cu_file_types"` — 28 passed, 9 deselected.

**Files modified:** `packages/markitdown/README.md`, `packages/markitdown/src/markitdown/__main__.py`, `packages/markitdown/tests/test_cli_misc.py`.