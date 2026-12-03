# LLM Token-Count Estimation

## Existing implementation in `packages/`

- `packages/markitdown/src/markitdown/_base_converter.py` defines `DocumentConverterResult` with `markdown` and optional `title`. All converters return this shared result type.
- `packages/markitdown/src/markitdown/__init__.py` already exports `DocumentConverterResult` as part of the public API.
- `packages/markitdown/src/markitdown/__main__.py` owns the CLI. Single-file and stdin conversions write Markdown to stdout (or `-o`); they do not currently print a summary. Directory mode runs conversions in a thread pool, prints a completion summary to stderr, and writes per-file records plus totals to a JSON manifest.
- `packages/markitdown/pyproject.toml` keeps core dependencies in `dependencies` and feature-specific dependencies in optional extras. No package currently imports `tiktoken` or provides token-count estimation.
- `packages/markitdown/tests/test_cli_misc.py` covers CLI behavior and batch manifests. Result-model behavior should be tested alongside the existing converter/result tests or in a focused new test module.
- OCR and MCP are separate packages, but the result model, CLI, and batch manifest are core-package responsibilities; their converters can inherit the new optional result metadata without needing to estimate tokens themselves.

## Proposed behavior

Add `--estimate-tokens` as an opt-in CLI flag. When enabled, count tokens in the converted Markdown, attach the integer estimate to that conversion's `DocumentConverterResult`, include the count in CLI status output and each successful batch manifest record, and include an aggregate batch token total. Do not alter the Markdown content or write status text to stdout.

Use an explicitly chosen `tiktoken` encoding (recommend `cl100k_base` as a stable default unless the feature is meant to target a specific model). The count is an estimate for that encoding, not a guarantee of prompt or API billing tokens; it excludes chat-message framing and other request overhead. Keep the default path unchanged when the flag is absent.

## Implementation steps

1. **Add result metadata.** Extend `DocumentConverterResult` with an optional integer field such as `estimated_token_count`, defaulting to `None` and accepted as a keyword-only constructor argument. Preserve `markdown`, `title`, the text-content alias, and all existing converter call sites. Document that the field is populated only when estimation is requested.
2. **Add a shared estimator and optional dependency.** Add a small core helper that lazily imports `tiktoken`, resolves the chosen encoding, and returns the number of encoded Markdown tokens. Put `tiktoken` in a `tokens` optional extra in `packages/markitdown/pyproject.toml`, rather than making it a required dependency. When the flag is used without the extra installed, fail clearly with installation guidance; do not silently omit counts. Avoid loading the dependency when estimation is off.
3. **Expose the CLI flag and validate mode combinations.** Add `--estimate-tokens` to the parser in `packages/markitdown/src/markitdown/__main__.py`. Make it valid for single-file, stdin, and directory conversions. Keep the existing markdown-only stdout behavior: for single-file/stdin, print the count as a concise status line to stderr; for batch mode, append aggregate estimated tokens to the existing stderr completion summary.
4. **Populate the result consistently.** After a successful single-file or stdin conversion, when requested, estimate `result.markdown` and assign the count to the result field before output handling. In batch mode, perform the same calculation on each successful converted result before writing its record. Reuse the shared helper so all input modes count the exact Markdown returned by conversion. Keep failures in the existing per-file failure flow, with no count for failed records.
5. **Extend the batch manifest schema.** Add the per-file `estimated_token_count` to successful records (use `null` for failed records or when estimation is disabled). Add an aggregate estimated token count to the manifest totals when the flag is enabled; document the disabled representation (`null` or omitted) and keep existing schema/version compatibility intentional. The batch completion line should include total estimated tokens only when enabled.
6. **Test metadata, opt-in behavior, and error handling.** Add focused tests for the default `None` result metadata and constructor behavior; test encoding known text produces the expected count and uses the selected encoding. In `test_cli_misc.py`, cover single-file and stdin counts appearing on stderr while stdout/output files remain unchanged, batch per-file and aggregate counts, no token fields/counts when disabled, failures not counted as successes, and a clear error if `tiktoken` is unavailable. Stub the tokenizer where practical to keep CLI tests deterministic and independent of model/network services.
7. **Document usage and limits.** Update core CLI/package documentation with the optional installation extra, flag examples for one-file and batch use, the encoding/model caveat, where summaries appear, and the distinction between text-token estimates and full LLM request usage.

## Completion criteria

- Without `--estimate-tokens`, results retain `estimated_token_count=None`, existing stdout/stderr behavior and batch manifest totals remain unchanged, and importing/using core MarkItDown does not require `tiktoken`.
- With the flag, single-file, stdin, and batch conversions estimate tokens from the converted Markdown and expose the value through `DocumentConverterResult`.
- Markdown output remains uncontaminated; CLI summaries go to stderr, and batch manifests report per-file counts plus a defined aggregate.
- Missing optional dependencies and tokenizer errors are surfaced explicitly rather than producing success-shaped records without counts.
