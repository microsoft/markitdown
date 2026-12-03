# Multi-File Batch Directory CLI Mode

## Existing implementation in `packages/`

- The `markitdown` command is registered as `markitdown.__main__:main` in `packages/markitdown/pyproject.toml`.
- `packages/markitdown/src/markitdown/__main__.py` uses `argparse`, accepts one optional positional filename (or stdin), constructs a `MarkItDown` instance, calls `convert()` or `convert_stream()`, and sends one result to stdout or `-o`.
- `MarkItDown.convert()` accepts local paths as well as URLs, response objects, and streams. `convert_local()` opens a single path and returns a `DocumentConverterResult`; conversion failures raise exceptions such as `FileConversionException` and `UnsupportedFormatException`.
- `packages/markitdown/tests/test_cli_misc.py` covers CLI arguments and error cases; `test_cli_vectors.py` exercises single-file conversions to stdout and output files.
- The other packages provide converters, plugins, and MCP integration, but directory traversal and CLI output belong in the core `markitdown` CLI rather than those packages.

## Proposed CLI behavior

Add a directory mode without changing the existing single-file and stdin paths. One explicit interface would be:

```text
markitdown --input-dir INPUT_DIR --output-dir OUTPUT_DIR
            [--workers N] [--manifest MANIFEST_PATH]
```

- `--input-dir` enables recursive batch conversion; `--output-dir` is required in this mode.
- `--workers` sets the maximum number of concurrent conversions. Require a positive integer and use a conservative bounded default (for example, 4), since some converters use substantial CPU or remote services with rate limits.
- `--manifest` chooses the JSON manifest path; default to `OUTPUT_DIR/manifest.json`.
- Continue supporting all existing single-file and stdin invocations unchanged. Reject ambiguous combinations such as a positional filename, stdin-only options, or `-o/--output` alongside directory mode with a clear argparse error.

For each supported input file, preserve its path relative to the input root and change the suffix to `.md`. For example, `INPUT_DIR/reports/annual.pdf` becomes `OUTPUT_DIR/reports/annual.md`. Create parent directories as needed. Detect output-path collisions before starting work (for example, `annual.pdf` and `annual.docx` both map to `annual.md`) and report the conflicting inputs instead of silently overwriting one result.

## Implementation steps

1. **Separate argument parsing from execution.** In `__main__.py`, add the directory, output-directory, worker-count, and manifest options. Validate mode-specific combinations before constructing converters. Keep the existing single-file/stdin branch and `_handle_output()` behavior intact.
2. **Discover and plan inputs.** Add a helper that validates the input directory, recursively enumerates regular files in deterministic relative-path order, and builds source-to-output mappings. Do not follow directory symlinks. Exclude the manifest and any existing output subtree if it is inside the input tree, or reject unsafe overlapping paths; ensure outputs cannot overwrite their source files. Decide and document whether hidden files and unsupported formats are attempted or skipped. Prefer attempting files and recording unsupported formats as failures so the manifest accounts for every discovered input.
3. **Run bounded parallel conversions.** Use `concurrent.futures.ThreadPoolExecutor` with the requested worker limit; each task converts one local path via `MarkItDown.convert()` and writes the returned Markdown to its mapped output file. Do not share open streams or output handles across tasks. Since the API does not document a shared `MarkItDown` instance as thread-safe and instances own converters and a requests session, use a `MarkItDown` instance confined to each worker (for example, thread-local initialization), preserving the same plugin and remote-service configuration as the single-file path. Bound concurrency to avoid unbounded memory use and remote-service throttling.
4. **Record each outcome independently.** Catch conversion and output-write exceptions inside each task so one failed file does not cancel the batch. Return a structured result with the input-relative path, status, output-relative path on success, and a concise error type/message on failure. Never mark a file successful until its output has been fully written. Continue processing the remaining inputs.
5. **Write a stable manifest.** After all tasks finish, have the main thread assemble records and write UTF-8 JSON to the selected manifest path. Sort file records by input-relative path rather than completion order. Include a schema/version marker, input and output roots (preferably relative or user-provided paths), a batch timestamp, totals, and per-file `success`/`failed` status, source, output (null on failure), and error details (null on success). Write to a temporary file in the manifest directory and atomically replace the final manifest to avoid leaving truncated JSON. Surface manifest-write errors explicitly.
6. **Report batch status.** Print a concise completion summary to stderr so stdout remains usable for the existing Markdown-output mode. Return exit status 0 only when all discovered files converted and outputs plus manifest were written successfully; return nonzero if any file failed, input validation failed, or the manifest could not be written. Preserve per-file errors in the manifest and do not stop at the first conversion failure.
7. **Add CLI and helper tests.** Extend `test_cli_misc.py` or add `test_cli_batch.py`. Use temporary nested directories and stub conversions where possible to cover recursive discovery, relative output layout and suffixes, configured worker cap, out-of-order task completion with deterministic manifest ordering, per-file failures while later files still convert, unsupported inputs, empty directories, invalid/missing paths, path collisions, output-tree exclusion/overlap, manifest override and atomic output, and nonzero batch exit status. Keep existing single-file, stdin, `-o`, and `--help` tests passing.
8. **Document usage.** Add examples to the relevant CLI documentation/README once the flag names and collision/skip policy are finalized, including where the manifest is written and how partial failures affect the process exit code.

## Completion criteria

- Directory mode recursively converts each selected file concurrently, with concurrency bounded by `--workers`.
- Output Markdown mirrors the input subfolder structure, has a deterministic and collision-safe filename mapping, and does not overwrite inputs.
- `manifest.json` is valid, deterministic in record ordering, and reports success or failure for each discovered input.
- A failed file does not block the rest of the batch, but the command exits nonzero if any file or the manifest fails.
- Existing one-file, stdin, and stdout/output-file CLI behavior remains unchanged.
