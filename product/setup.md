# Local setup (Windows)

These notes get this clone to a state where the four packages can be installed and tested on Windows. Pytest, Black, and pre-commit use a repo-local virtual environment. Global Python is left unchanged.

Upstream install and test commands remain in the root `README.md`. This page is the Windows path for `fplaras/markitdown`.

## Prerequisites

- Python 3.10 through 3.14 on PATH (`python --version`)
- Git
- PowerShell

Optional native tools:

- [ExifTool](https://exiftool.org/) on PATH. Image metadata tests that need it skip when it is missing.
- [FFmpeg](https://ffmpeg.org/) (`ffmpeg` and `ffprobe`) on PATH. Local speech tests do not skip when FFmpeg is missing; mp3/m4a decoding can fail instead. Install FFmpeg if those tests should be able to pass on this machine.

## Virtual environment

From the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

If PowerShell blocks activation, allow local scripts for the current user once:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

Use this environment for every command below. Confirm you are inside it:

```powershell
python -c "import sys; print(sys.executable)"
```

The printed path should end with `.venv\Scripts\python.exe`.

`.venv` is gitignored. Recreate it from these steps if it is deleted. Do not `pip install` into the global interpreter for this clone.

## Install packages

Still from the repository root, with the venv active:

```powershell
python -m pip install -e "packages/markitdown[all]"
python -m pip install -e packages/markitdown-ocr
python -m pip install -e packages/markitdown-mcp
python -m pip install -e packages/markitdown-sample-plugin
python -m pip install pytest hatch black pre-commit
```

Install the core package first. The other three depend on it. Hatch, Black, and pre-commit belong in the same venv so they do not land on PATH globally.

## Run tests

Run pytest from each package folder:

```powershell
cd packages/markitdown
python -m pytest
cd ../markitdown-ocr
python -m pytest
cd ../markitdown-mcp
python -m pytest
cd ../markitdown-sample-plugin
python -m pytest
cd ../..
```

Core also documents Hatch. From `packages/markitdown`:

```powershell
hatch test
```

Hatch creates its own test environment under `%LOCALAPPDATA%\hatch\env`. That environment is separate from `.venv` and from global Python. The pytest commands above use `.venv`.

Existing skip conditions still apply: CI/remote gates, credentials, platform, and missing optional extras. Missing ExifTool skips the image metadata tests that require it. Missing FFmpeg is not a skip for local speech transcription.

## Checks before a pull request

From the repository root, with the venv active:

```powershell
pre-commit run --all-files
```

Black is the configured hook (see `.pre-commit-config.yaml`).
