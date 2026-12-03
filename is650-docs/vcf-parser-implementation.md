# Implementing VCF parsing in MarkItDown

## Existing patterns in `packages/`

- A format converter subclasses `DocumentConverter`, implements `accepts()` and `convert()`, and returns a `DocumentConverterResult` containing Markdown (`packages/markitdown/src/markitdown/_base_converter.py`).
- Built-in converters are imported/exported from `converters/__init__.py` and registered in `MarkItDown` in `_markitdown.py`. Specific converters should be registered so they are tried before generic text conversion.
- `CsvConverter` is a useful starting point for extension/MIME detection, decoding from `StreamInfo`, and table output. VCF is tab-delimited with format-specific headers and fields, so it needs its own parser rather than the CSV converter.
- The sample RTF plugin shows an alternative when the parser should be distributed separately (`packages/markitdown-sample-plugin/`).

## Implementation steps

1. **Choose scope and output.** Start with plain-text `.vcf` files, with no new dependency. Decide whether `.vcf.gz` is in scope; compressed input needs explicit decompression support and should not be treated as ordinary text. Preserve VCF values as text—do not infer clinical or biological meaning.
2. **Add a converter.** Create `packages/markitdown/src/markitdown/converters/_vcf_converter.py` with a `VcfConverter`. Have `accepts()` recognize `.vcf` and any VCF MIME types the project chooses to support, using case-insensitive checks against `StreamInfo`. Do not inspect or consume the stream in `accepts()`.
3. **Decode and parse records.** In `convert()`, decode using `stream_info.charset` when available, otherwise follow the project's text-decoding pattern. Parse by tabs, preserving empty fields; VCF is not CSV. Read `##` metadata lines, then locate the `#CHROM` header. The first eight columns are `CHROM`, `POS`, `ID`, `REF`, `ALT`, `QUAL`, `FILTER`, and `INFO`; `FORMAT` and sample columns may follow. Keep metadata and field values intact, including `.` for missing values, comma-separated alternate alleles, INFO flags/key-value entries, and sample genotype strings.
4. **Validate structure and report errors.** Check that a `#CHROM` header exists, that its fixed columns are in the expected order, and that each variant row has the expected number of tab-separated fields. Include a line number in malformed-input errors. Do not silently drop malformed rows or turn missing values into the string `None`; MarkItDown reports converter failures through its conversion error handling.
5. **Render Markdown.** Return a `DocumentConverterResult`. A practical initial representation is a metadata section followed by a table whose columns match the VCF header, including any sample columns. Escape Markdown table delimiters and normalize embedded line breaks so values cannot corrupt the table. Preserve metadata definitions that help interpret INFO/FORMAT fields. Since VCFs can be large and sample tables can be very wide, avoid building an intermediate list of all parsed records; note that MarkItDown's result API still returns the complete Markdown string.
6. **Register the converter.** Import and export `VcfConverter` in `converters/__init__.py`, import it in `_markitdown.py`, and register it alongside the other built-in format-specific converters. If implementation is instead kept outside the core package, follow the sample plugin's registration and entry-point pattern.
7. **Add focused tests.** Add `packages/markitdown/tests/test_vcf.py` following `test_csv.py` conventions. Cover extension/MIME detection, metadata and header parsing, variants with and without sample columns, missing and empty fields, multiple ALT values, INFO and genotype text preservation, tabs/newlines and Markdown escaping, empty or header-only files, and malformed headers/row widths. Include conversion through `MarkItDown.convert_stream()` with `.vcf` `StreamInfo` to verify converter registration and end-to-end output.

## Completion criteria

- Valid VCF input converts to readable Markdown without losing the association between header columns and values.
- Invalid VCF structure produces a clear conversion failure rather than a misleading partial result.
- The converter has no new required dependency and does not change behavior for other file types.
