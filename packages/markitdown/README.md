# MarkItDown

> [!TIP]
> MarkItDown is a Python package and command-line utility for converting various files to Markdown (e.g., for indexing, text analysis, etc).
>
> For more information, and full documentation, see the project [README.md](https://github.com/microsoft/markitdown) on GitHub.

> [!IMPORTANT]
> MarkItDown performs I/O with the privileges of the current process. Like open() or requests.get(), it will access resources that the process itself can access. Sanitize your inputs in untrusted environments, and call the narrowest `convert_*` function needed for your use case (e.g., `convert_stream()`, or `convert_local()`). See the [Security Considerations](https://github.com/microsoft/markitdown#security-considerations) section of the documentation for more information.

## Installation

From PyPI:

```bash
pip install 'markitdown[all]'
```

From source:

```bash
git clone git@github.com:microsoft/markitdown.git
cd markitdown
pip install -e 'packages/markitdown[all]'
```

For optional token-count estimates, install the `tokens` extra:

```bash
pip install 'markitdown[tokens]'
```

## Usage

### Command-Line

```bash
markitdown path-to-file.pdf > document.md
```

To convert a directory recursively:

```bash
markitdown --input-dir path/to/files --output-dir path/to/markdown
```

This preserves the input directory layout under the output directory and changes
each file suffix to `.md` (for example, `reports/annual.pdf` becomes
`markdown/reports/annual.md`). Batch conversion uses up to 4 worker threads by
default; override it with `--workers N`. Unsupported or unreadable input files
are recorded as failures rather than stopping later files.

Use `--estimate-tokens` to estimate tokens in the converted Markdown:

```bash
markitdown --estimate-tokens path-to-file.pdf > document.md
markitdown --input-dir path/to/files --output-dir path/to/markdown --estimate-tokens
```

The estimate uses the `cl100k_base` tiktoken encoding. Single-file and stdin
counts are reported to stderr, leaving Markdown output unchanged; batch mode
adds per-file counts and an aggregate to the JSON manifest and reports the
aggregate on stderr. When estimation is disabled, token-count fields are
omitted from the manifest. This is an encoding-based text estimate, not a
model-specific billing count: it excludes chat-message framing and other
request overhead, and may differ from the tokens used by a particular model.

The JSON manifest is written to `path/to/markdown/manifest.json` by default.
Use `--manifest path/to/manifest.json` to choose another location. The manifest
contains a success or failure record for every discovered input. A batch exits
with status 0 only if every file and the manifest are written successfully;
partial failures exit nonzero. Existing output subtrees and the manifest itself
are excluded when they are inside the input directory.

### Python API

```python
from markitdown import MarkItDown

md = MarkItDown()
result = md.convert("test.xlsx")
print(result.markdown)
```

`DocumentConverterResult.estimated_token_count` defaults to `None`; the CLI
populates it only when `--estimate-tokens` is requested.

### More Information

For more information, and full documentation, see the project [README.md](https://github.com/microsoft/markitdown) on GitHub.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/en-us/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.
