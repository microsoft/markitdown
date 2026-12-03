# MarkItDown Class Project: Final Summary

## 1. Original Project & Upstream Repository

This class project extends **Microsoft MarkItDown**, an open-source Python
utility for converting files into Markdown:
[microsoft/markitdown](https://github.com/microsoft/markitdown).

- **Upstream repository:** https://github.com/microsoft/markitdown
- **Project fork:** https://github.com/a-mateer/markitdown
- **Related branch or pull request links:** https://github.com/a-mateer/markitdown/tree/feature/vcfparser, https://github.com/a-mateer/markitdown/tree/feat/batchparser, https://github.com/a-mateer/markitdown/tree/feat/tokencount

The additions documented here are project-specific enhancements; consult the
fork links above for their branch and review history.

## 2. Original Functionality & Architecture

MarkItDown converts diverse document formats and web content into structured
Markdown suitable for reading, indexing, and LLM ingestion. Its command-line
entry point is `packages/markitdown/src/markitdown/__main__.py`. The
`MarkItDown` orchestrator in `_markitdown.py` selects a converter based on the
input stream and its metadata. Format-specific `DocumentConverter` subclasses
live in `converters/`; each returns a `DocumentConverterResult` containing the
Markdown and optional metadata such as a title.

## 3. Summary of Implemented Improvements

### A. Plain-Text Bioinformatics `.vcf` Converter

`VcfConverter` adds support for plain-text Variant Call Format files without a
new required dependency. It recognizes `.vcf` extensions and supported VCF MIME
types, reads the VCF metadata and `#CHROM` header, and renders metadata and
variant records as a Markdown table. The first eight fixed columns are checked
for their expected order; sample columns are supported when a `FORMAT` column
is present. Rows must have the same number of tab-separated fields as the
header. Empty fields and VCF values are preserved as text, while Markdown table
pipes and embedded line breaks are escaped or normalized. Malformed structures
raise an error with line context rather than silently dropping data. The
converter does not interpret biological or clinical meaning.

**Files created:** `converters/_vcf_converter.py`, `tests/test_vcf.py`.

**Files modified:** `converters/__init__.py`, `_markitdown.py` (converter
exports and registration).

### B. Multi-File Batch Directory CLI Mode

Directory mode recursively attempts each regular input file, preserves its
relative directory layout, and changes its suffix to `.md` (for example,
`reports/calls.vcf` becomes `reports/calls.md`). The CLI options are:

- `--input-dir INPUT_DIR` and required `--output-dir OUTPUT_DIR`
- `--workers N` for the maximum concurrent conversions; the default is `4` and
  the value must be positive
- `--manifest PATH` to override the default `OUTPUT_DIR/manifest.json`

Each worker has its own `MarkItDown` instance. Unsupported or unreadable files
are recorded as failures while the rest of the batch continues. The CLI
preflights output-name collisions, avoids following symlinks, and excludes an
output subtree and manifest when they are inside the input tree. Existing
single-file and stdin usage remains separate from directory mode.

The UTF-8 JSON manifest has `schema: "markitdown-batch"`, `version: 1`, a UTC
`timestamp`, `input_root` and `output_root`, `totals` (`total`, `success`, and
`failed`), and a `files` array sorted by source-relative path. Each file record
contains `source`, `status`, `output` (relative output path on success, otherwise
`null`), and `error` (`null` on success, otherwise an object with `type` and
`message`). The manifest is written through a temporary file and atomically
replaced. The command exits nonzero if any conversion or manifest write fails;
batch status is reported on stderr.

**Files created:** None.

**Files modified:** `packages/markitdown/README.md`,
`packages/markitdown/src/markitdown/__main__.py`, and
`packages/markitdown/tests/test_cli_misc.py`.

### C. Optional LLM Token-Count Estimation

`--estimate-tokens` opts into estimating tokens in the exact converted Markdown
using `tiktoken`'s `cl100k_base` encoding. The estimator imports `tiktoken`
lazily, so conversion without the flag does not require the optional package.
Install the extra with `pip install -e 'packages/markitdown[tokens]'` (or
`pip install 'markitdown[tokens]'` for an installed distribution). If the extra
is missing or estimation fails, the CLI reports the error rather than omitting a
requested estimate.

The resulting `DocumentConverterResult.estimated_token_count` is optional and
defaults to `None`. For single-file and stdin conversions, the estimate is
reported on stderr so Markdown output is unchanged. With batch mode and
estimation enabled, each successful manifest record gets an
`estimated_token_count`; failed records get `null`, and
`totals.estimated_token_count` sums successful conversions only. These token
fields are omitted when estimation is disabled. The batch stderr summary
includes the aggregate only when the flag is enabled.

**Files created:** `packages/markitdown/src/markitdown/_token_estimator.py`,
`packages/markitdown/tests/test_token_estimation.py`.

**Files modified:** `packages/markitdown/README.md`,
`packages/markitdown/pyproject.toml` (the `tokens` optional extra),
`packages/markitdown/src/markitdown/__main__.py`,
`packages/markitdown/src/markitdown/_base_converter.py`, and
`packages/markitdown/tests/test_cli_misc.py`.

## 4. Installation & Run Instructions

From a terminal, clone the project fork, create and activate a virtual
environment, then install the package with token estimation support:

```bash
git clone https://github.com/a-mateer/markitdown
cd markitdown
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e 'packages/markitdown[tokens]'
```

Convert one plain-text VCF file to Markdown:

```bash
markitdown data/sample.vcf > sample.md
```

Recursively convert a directory, choosing a worker limit and manifest path if
desired:

```bash
markitdown \
  --input-dir data \
  --output-dir converted \
  --workers 4 \
  --manifest converted/manifest.json
```

Estimate tokens for a single conversion (the count goes to stderr; Markdown
remains on stdout):

```bash
markitdown --estimate-tokens data/sample.vcf > sample.md
```

Token estimation is also available for batch runs:

```bash
markitdown --input-dir data --output-dir converted --estimate-tokens
```

## 5. Testing Performed & Known Limitations

The recorded focused test runs were:

| Area | Command | Result |
| --- | --- | --- |
| VCF converter | `pytest packages/markitdown/tests/test_vcf.py` | 16 passed |
| Batch CLI | `PYTHONPATH=packages/markitdown/src pytest packages/markitdown/tests/test_cli_misc.py -k "not cu_file_types"` | 28 passed, 9 deselected |
| Token estimation and CLI | `PYTHONPATH=packages/markitdown/src pytest packages/markitdown/tests/test_cli_misc.py -k "not cu_file_types" packages/markitdown/tests/test_token_estimation.py` | 32 passed, 9 deselected |

The CLI tests exercise the command's `main()` entry point for single-file and
stdin output, token-estimation reporting, recursive batch output, worker
limits, deterministic manifest ordering, per-file failures, collisions, and
manifest write errors. The VCF tests also verify converter registration through
`MarkItDown.convert_stream()`.

Known limitations:

- Compressed `.vcf.gz` input is out of scope; the converter supports plain-text
  `.vcf` files.
- `cl100k_base` counts are text-only estimates. They exclude chat-message
  framing and other request overhead and can differ from a model's tokenizer or
  actual API usage.
- Some optional format and Azure integration tests need their corresponding
  optional dependencies and services. The recorded CLI runs deselected tests
  named `cu_file_types`; they do not represent a full optional-dependency or
  Azure-service integration run.
- Batch mode attempts discovered regular files, including unsupported formats;
  unsupported or unreadable files therefore appear as failed manifest entries
  and cause a nonzero exit status.

## 6. Generative AI & GitHub Copilot Usage

Gemini was used during initial repository exploration and architectural
planning to understand MarkItDown's converter, orchestrator, and CLI patterns
and to outline implementation approaches. 

The `copilot-generator` script then used the GitHub Copilot SDK iteratively: prompts
created feature outlines, consulted structured JSON instruction specifications,
and requested implementation, focused tests, and feature documentation for the
VCF converter, directory batch mode, and token estimation.

Generated suggestions were treated as a starting point. The project work
included human review against existing repository conventions, debugging and
adjustments as features were integrated, and verification through the focused
pytest suites and CLI-level tests described above.
