# MarkItDown Web

A static web page that converts uploaded files to Markdown with MarkItDown.
Conversion runs entirely in the visitor's browser through
[Pyodide](https://pyodide.org), so the site needs no server and files are
never uploaded anywhere. It is hosted on GitHub Pages.

## How it works

| File | Role |
| --- | --- |
| `index.html`, `style.css`, `app.js` | The page: choose a format, upload a file, preview the result, download `.md` |
| `worker.js` | Loads Pyodide in a Web Worker and installs only the packages the chosen format needs |
| `convert.py` | Python glue: replaces the three dependencies that can't run in a browser, then calls `MarkItDown.convert_stream` |
| `markitdown.zip` | Not committed. `.github/workflows/pages.yml` builds it from `packages/markitdown/src` on every deploy, so the site always uses this repo's MarkItDown code |

## Supported formats

PDF, Word (.docx), PowerPoint (.pptx), Excel (.xlsx, .xls), CSV, HTML, text/JSON/Markdown,
XML/RSS/Atom, EPUB, Jupyter notebooks, Outlook .msg, and ZIP archives of these.

Not supported in the browser: images and audio (they need exiftool/ffmpeg),
encrypted PDFs, and the Azure / LLM-based converters.

## Deploying

1. In the repository on GitHub, open **Settings → Pages** and set **Source** to **GitHub Actions**.
2. Push to `main`. The **Deploy web converter to GitHub Pages** workflow publishes the site to
   `https://<user>.github.io/<repo>/`. You can also run the workflow manually from the **Actions** tab.

## Running it locally

Any static file server works, once `markitdown.zip` is built next to `index.html`:

```sh
mkdir -p _site && cp -r web/. _site/
(cd packages/markitdown/src && zip -qr ../../../_site/markitdown.zip markitdown -x '*__pycache__*')
npx http-server _site -p 8000   # or: python -m http.server -d _site 8000
```

Then open http://localhost:8000. Don't open `index.html` directly from disk: Web Workers need http.
