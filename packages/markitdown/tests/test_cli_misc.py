"""CLI behavior outside the shared file-vector matrix."""

import io
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import json
from pathlib import Path

from markitdown import __version__
from markitdown.__main__ import main
from markitdown.converters._cu_converter import ContentUnderstandingFileType

# CLI behavior

# This file contains CLI tests that are not directly tested by the FileTestVectors.
# This includes things like help messages, version numbers, and invalid flags.


def test_version() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "markitdown", "--version"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, f"CLI exited with error: {result.stderr}"
    assert __version__ in result.stdout, f"Version not found in output: {result.stdout}"


def test_docintel_help_lists_features_and_charges() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "markitdown", "--help"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, f"CLI exited with error: {result.stderr}"
    help_text = " ".join(result.stdout.split())
    assert (
        "barcodes, formulas, keyValuePairs, languages, ocrHighResolution, and styleFont"
        in help_text
    )
    assert "incur additional charges" in help_text
    assert "No add-ons are enabled by default" in help_text
    assert "billable Document Intelligence queryFields add-on" in help_text


def test_invalid_flag() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "markitdown", "--foobar"],
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0, f"CLI exited with error: {result.stderr}"
    assert (
        "unrecognized arguments" in result.stderr
    ), "Expected 'unrecognized arguments' to appear in STDERR"
    assert "SYNTAX" in result.stderr, "Expected 'SYNTAX' to appear in STDERR"


def test_windows_pipe_input_is_buffered_before_conversion(monkeypatch, capsys) -> None:
    class WindowsPipe(io.BytesIO):
        def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
            if whence == io.SEEK_END:
                return super().seek(offset, whence)
            return 0

    stdin = SimpleNamespace(
        buffer=WindowsPipe(b"<html><body><h1>Test HTML</h1></body></html>")
    )
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["markitdown", "-x", "html"])

    main()

    captured = capsys.readouterr()
    assert captured.out.strip() == "# Test HTML"


# Service flags and endpoints

# ---------------------------------------------------------------------------
# CLI argument tests
# ---------------------------------------------------------------------------


class TestCLIArgs:
    """Test CLI argument parsing for CU flags."""

    def test_use_cu_without_endpoint_exits(self):
        """--use-cu without --cu-endpoint should exit with error."""
        import subprocess

        result = subprocess.run(
            [sys.executable, "-m", "markitdown", "--use-cu", "fake.pdf"],
            capture_output=True,
            text=True,
            env={**os.environ, "MARKITDOWN_CU_ENDPOINT": ""},
        )
        assert result.returncode != 0
        assert (
            "cu-endpoint" in result.stderr.lower()
            or "cu-endpoint" in (result.stdout or "").lower()
        )

    def test_use_cu_and_use_docintel_mutually_exclusive(self):
        """--use-cu and --use-docintel cannot be used together."""
        import subprocess

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "markitdown",
                "--use-cu",
                "--cu-endpoint",
                "https://fake",
                "--use-docintel",
                "-e",
                "https://fake-di",
                "fake.pdf",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2, result.stderr
        assert (
            "argument -d/--use-docintel: not allowed with argument "
            "--use-cu/--use-content-understanding"
        ) in result.stderr, result.stderr

    @pytest.mark.parametrize(
        "raw_features, expected_features",
        [
            ("formulas,ocrHighResolution", ["formulas", "ocrHighResolution"]),
            ("none", []),
        ],
    )
    def test_use_docintel_wires_configuration(
        self, monkeypatch, capsys, raw_features, expected_features
    ):
        import markitdown.__main__ as markitdown_cli

        markitdown_instance = MagicMock()
        markitdown_instance.convert.return_value.markdown = "converted"
        markitdown_cls = MagicMock(return_value=markitdown_instance)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--use-docintel",
                "--endpoint",
                "https://fake-di",
                "--docintel-model-id",
                "prebuilt-read",
                "--docintel-features",
                raw_features,
                "--docintel-query-fields",
                "Title,Author",
                "fake.pdf",
            ],
        )
        monkeypatch.setattr(markitdown_cli, "MarkItDown", markitdown_cls)

        markitdown_cli.main()

        markitdown_cls.assert_called_once_with(
            enable_plugins=False,
            docintel_endpoint="https://fake-di",
            docintel_model_id="prebuilt-read",
            docintel_features=expected_features,
            docintel_query_fields=["Title", "Author"],
        )
        markitdown_instance.convert.assert_called_once_with(
            "fake.pdf", stream_info=None, keep_data_uris=False
        )
        assert capsys.readouterr().out == "converted\n"

    @pytest.mark.parametrize("raw", ["pdf,jpeg,wav", " , PDF, JPEG,, WAV, "])
    @pytest.mark.parametrize(
        "filename, content_type, analyzer",
        [
            ("test.pdf", "application/pdf", "prebuilt-documentSearch"),
            ("test.jpg", "image/jpeg", "prebuilt-documentSearch"),
            ("test.wav", "audio/wav", "prebuilt-audioSearch"),
        ],
    )
    def test_cu_file_types_parsing(
        self, monkeypatch, capsys, raw, filename, content_type, analyzer
    ):
        self._check_cu_file_types(
            monkeypatch, capsys, raw, filename, content_type, analyzer
        )

    def test_cu_file_types_single_value(self, monkeypatch, capsys):
        self._check_cu_file_types(
            monkeypatch, capsys, "wav", "test.wav", "audio/wav", "prebuilt-audioSearch"
        )

    def _check_cu_file_types(
        self, monkeypatch, capsys, raw, filename, content_type, analyzer
    ):
        from azure.ai.contentunderstanding.models import AnalysisResult, DocumentContent
        from markitdown.converters import _cu_converter

        client = MagicMock()
        client.begin_analyze_binary.return_value.result.return_value = AnalysisResult(
            contents=[DocumentContent(kind="document", markdown="# Parsed CLI input")]
        )
        client_cls = MagicMock(return_value=client)
        monkeypatch.setattr(_cu_converter, "ContentUnderstandingClient", client_cls)
        monkeypatch.setenv("AZURE_API_KEY", "test-key")
        path = os.path.join(os.path.dirname(__file__), "test_files", filename)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--use-cu",
                "--cu-endpoint",
                "https://fake-cu",
                "--cu-file-types",
                raw,
                path,
            ],
        )

        main()

        client_cls.assert_called_once()
        client.begin_analyze_binary.assert_called_once()
        request = client.begin_analyze_binary.call_args.kwargs
        assert request["analyzer_id"] == analyzer
        assert request["content_type"] == content_type
        assert "# Parsed CLI input" in capsys.readouterr().out

        # An excluded format must use its local converter, not the CU service.
        # This also catches a CLI that silently ignores --cu-file-types.
        client.begin_analyze_binary.reset_mock()
        html_path = os.path.join(
            os.path.dirname(__file__), "test_files", "test_blog.html"
        )
        monkeypatch.setattr(sys, "argv", sys.argv[:-1] + [html_path])
        main()
        client.begin_analyze_binary.assert_not_called()
        output = capsys.readouterr().out
        assert "Large language models" in output
        assert "# Parsed CLI input" not in output

    @pytest.mark.parametrize("raw", ["nonsense", "pdf,nonsense"])
    def test_cu_file_types_invalid_value(self, monkeypatch, capsys, raw):
        from markitdown.converters import _cu_converter

        client_cls = MagicMock()
        monkeypatch.setattr(_cu_converter, "ContentUnderstandingClient", client_cls)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--use-cu",
                "--cu-endpoint",
                "https://fake-cu",
                "--cu-file-types",
                raw,
                "unused.pdf",
            ],
        )

        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 1
        assert "Unknown file type: nonsense" in capsys.readouterr().out
        client_cls.assert_not_called()

    def test_use_cu_wires_kwargs_to_markitdown(self, capsys):
        """--use-cu should pass CU options through to MarkItDown."""
        import markitdown.__main__ as markitdown_cli

        markitdown_instance = MagicMock()
        markitdown_instance.convert.return_value.markdown = "converted"
        markitdown_cls = MagicMock(return_value=markitdown_instance)

        with patch.object(
            sys,
            "argv",
            [
                "markitdown",
                "--use-cu",
                "--cu-endpoint",
                "https://fake-cu",
                "--cu-analyzer",
                "custom-analyzer",
                "--cu-file-types",
                "pdf,jpeg,mp4",
                "fake.pdf",
            ],
        ), patch.object(markitdown_cli, "MarkItDown", markitdown_cls):
            markitdown_cli.main()

        markitdown_cls.assert_called_once_with(
            enable_plugins=False,
            cu_endpoint="https://fake-cu",
            cu_analyzer_id="custom-analyzer",
            cu_file_types=[
                ContentUnderstandingFileType.PDF,
                ContentUnderstandingFileType.JPEG,
                ContentUnderstandingFileType.MP4,
            ],
        )
        markitdown_instance.convert.assert_called_once_with(
            "fake.pdf", stream_info=None, keep_data_uris=False
        )
        assert capsys.readouterr().out == "converted\n"

    def test_use_cu_reads_from_stdin(self, capsys):
        """--use-cu should preserve the CLI's filename-optional stdin mode."""
        import markitdown.__main__ as markitdown_cli

        input_buffer = io.BytesIO(b"fake pdf")
        stdin = MagicMock(buffer=input_buffer)
        markitdown_instance = MagicMock()
        markitdown_instance.convert_stream.return_value.markdown = "converted"
        markitdown_cls = MagicMock(return_value=markitdown_instance)

        with patch.object(
            sys,
            "argv",
            [
                "markitdown",
                "--use-cu",
                "--cu-endpoint",
                "https://fake-cu",
            ],
        ), patch.object(sys, "stdin", stdin), patch.object(
            markitdown_cli, "MarkItDown", markitdown_cls
        ):
            markitdown_cli.main()

        markitdown_cls.assert_called_once_with(
            enable_plugins=False,
            cu_endpoint="https://fake-cu",
        )

        assert markitdown_instance.convert_stream.call_count == 1
        call_args, call_kwargs = markitdown_instance.convert_stream.call_args
        assert call_args[0].read() == b"fake pdf"
        assert call_kwargs == {"stream_info": None, "keep_data_uris": False}
        assert capsys.readouterr().out == "converted\n"


# ---------------------------------------------------------------------------
# Endpoint environment variables (issue #2326)
# ---------------------------------------------------------------------------


class TestEndpointEnvVars:
    """Endpoint flags fall back to operator-configured environment variables."""

    @pytest.mark.parametrize(
        "env_var, argv, kwarg",
        [
            (
                "MARKITDOWN_CU_ENDPOINT",
                ["markitdown", "--use-cu", "fake.pdf"],
                "cu_endpoint",
            ),
            (
                "MARKITDOWN_DOCINTEL_ENDPOINT",
                ["markitdown", "-d", "fake.pdf"],
                "docintel_endpoint",
            ),
        ],
    )
    def test_endpoint_read_from_environment(self, monkeypatch, env_var, argv, kwarg):
        """With the env var set, the endpoint flag can be omitted entirely."""
        from markitdown.__main__ import main

        monkeypatch.setenv(env_var, "https://from-env")
        monkeypatch.setattr(sys, "argv", argv)

        with patch("markitdown.__main__.MarkItDown") as mock_markitdown:
            main()

        assert mock_markitdown.call_args.kwargs[kwarg] == "https://from-env"

    def test_flag_overrides_environment(self, monkeypatch):
        """Fails if the env var is ever read after parsing instead of as an argparse default."""
        from markitdown.__main__ import main

        monkeypatch.setenv("MARKITDOWN_CU_ENDPOINT", "https://from-env")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--use-cu",
                "--cu-endpoint",
                "https://from-flag",
                "fake.pdf",
            ],
        )

        with patch("markitdown.__main__.MarkItDown") as mock_markitdown:
            main()

        assert mock_markitdown.call_args.kwargs["cu_endpoint"] == "https://from-flag"

    def test_empty_environment_variable_is_treated_as_unset(self, monkeypatch, capsys):
        """An empty env var must not pass as a valid endpoint."""
        from markitdown.__main__ import main

        monkeypatch.setenv("MARKITDOWN_CU_ENDPOINT", "")
        monkeypatch.setattr(sys, "argv", ["markitdown", "--use-cu", "fake.pdf"])

        with pytest.raises(SystemExit):
            main()

        assert "MARKITDOWN_CU_ENDPOINT" in capsys.readouterr().out


class TestCLIBatch:
    def test_batch_workers_is_bounded_and_manifest_write_errors_are_reported(
        self, tmp_path, monkeypatch, capsys
    ):
        import markitdown.__main__ as markitdown_cli

        input_root = tmp_path / "input"
        input_root.mkdir()
        for name in ("a.txt", "b.txt", "c.txt"):
            (input_root / name).write_text(name, encoding="utf-8")

        import threading
        import time

        state = {"active": 0, "maximum": 0}
        lock = threading.Lock()

        class StubMarkItDown:
            def __init__(self, **kwargs):
                pass

            def convert(self, source, **kwargs):
                with lock:
                    state["active"] += 1
                    state["maximum"] = max(state["maximum"], state["active"])
                time.sleep(0.02)
                with lock:
                    state["active"] -= 1
                return SimpleNamespace(markdown=source.name)

        monkeypatch.setattr(markitdown_cli, "MarkItDown", StubMarkItDown)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_root),
                "--output-dir",
                str(tmp_path / "output"),
                "--workers",
                "2",
            ],
        )
        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()
        assert exc.value.code == 0
        assert state["maximum"] <= 2

        monkeypatch.setattr(
            markitdown_cli.os,
            "replace",
            lambda source, destination: (_ for _ in ()).throw(OSError("replace failed")),
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_root),
                "--output-dir",
                str(tmp_path / "output-2"),
            ],
        )
        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()
        assert exc.value.code == 1
        assert "Manifest write error" in capsys.readouterr().err

    def test_batch_layout_manifest_and_deterministic_order(
        self, tmp_path, monkeypatch, capsys
    ):
        import markitdown.__main__ as markitdown_cli

        input_root = tmp_path / "input"
        output_root = tmp_path / "output"
        (input_root / "nested").mkdir(parents=True)
        (input_root / "z.txt").write_text("z", encoding="utf-8")
        (input_root / "nested" / "a.pdf").write_text("a", encoding="utf-8")

        instances = []

        class StubMarkItDown:
            def __init__(self, **kwargs):
                instances.append(self)

            def convert(self, source, **kwargs):
                if source.name == "z.txt":
                    return SimpleNamespace(markdown="# Z")
                return SimpleNamespace(markdown="# A")

        monkeypatch.setattr(markitdown_cli, "MarkItDown", StubMarkItDown)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_root),
                "--output-dir",
                str(output_root),
            ],
        )

        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()

        assert exc.value.code == 0
        manifest = json.loads((output_root / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["totals"] == {"total": 2, "success": 2, "failed": 0}
        assert [record["source"] for record in manifest["files"]] == [
            "nested/a.pdf",
            "z.txt",
        ]
        assert (output_root / "nested" / "a.md").read_text(encoding="utf-8") == "# A"
        assert (output_root / "z.md").read_text(encoding="utf-8") == "# Z"
        assert all(
            "estimated_token_count" not in record for record in manifest["files"]
        )
        assert "estimated tokens" not in capsys.readouterr().err

    def test_batch_failure_keeps_processing_and_exits_nonzero(
        self, tmp_path, monkeypatch, capsys
    ):
        import markitdown.__main__ as markitdown_cli

        input_root = tmp_path / "input"
        output_root = tmp_path / "output"
        input_root.mkdir()
        (input_root / "a.txt").write_text("a", encoding="utf-8")
        (input_root / "b.txt").write_text("b", encoding="utf-8")

        class StubMarkItDown:
            def __init__(self, **kwargs):
                pass

            def convert(self, source, **kwargs):
                if source.name == "a.txt":
                    raise RuntimeError("broken")
                return SimpleNamespace(markdown="# B")

        monkeypatch.setattr(markitdown_cli, "MarkItDown", StubMarkItDown)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_root),
                "--output-dir",
                str(output_root),
                "--manifest",
                str(tmp_path / "custom.json"),
            ],
        )

        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()

        assert exc.value.code == 1
        manifest = json.loads((tmp_path / "custom.json").read_text(encoding="utf-8"))
        assert manifest["totals"] == {"total": 2, "success": 1, "failed": 1}
        assert manifest["files"][0]["error"]["type"] == "RuntimeError"
        assert (output_root / "b.md").exists()
        assert "1 failed" in capsys.readouterr().err

    def test_batch_collision_and_empty_directory(self, tmp_path, monkeypatch, capsys):
        import markitdown.__main__ as markitdown_cli

        input_root = tmp_path / "input"
        input_root.mkdir()
        (input_root / "same.pdf").write_text("pdf", encoding="utf-8")
        (input_root / "same.docx").write_text("docx", encoding="utf-8")
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_root),
                "--output-dir",
                str(tmp_path / "output"),
            ],
        )

        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()

        assert exc.value.code == 1
        assert "same.pdf" in capsys.readouterr().err

        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(empty),
                "--output-dir",
                str(tmp_path / "empty-output"),
            ],
        )
        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()
        assert exc.value.code == 0
        manifest = json.loads(
            (tmp_path / "empty-output" / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["totals"] == {"total": 0, "success": 0, "failed": 0}


class TestCLITokenEstimation:
    def test_single_file_keeps_markdown_on_stdout_and_reports_count_on_stderr(
        self, monkeypatch, capsys
    ):
        import markitdown.__main__ as markitdown_cli

        result = markitdown_cli.DocumentConverterResult("# Converted")
        converter = MagicMock()
        converter.convert.return_value = result
        monkeypatch.setattr(
            markitdown_cli, "MarkItDown", MagicMock(return_value=converter)
        )
        monkeypatch.setattr(markitdown_cli, "estimate_token_count", lambda text: 7)
        monkeypatch.setattr(
            sys, "argv", ["markitdown", "--estimate-tokens", "input.txt"]
        )

        main()

        captured = capsys.readouterr()
        assert captured.out == "# Converted\n"
        assert captured.err == "Estimated tokens (cl100k_base): 7\n"
        assert result.estimated_token_count == 7

    def test_stdin_estimation_preserves_output_file(self, tmp_path, monkeypatch, capsys):
        import markitdown.__main__ as markitdown_cli

        output = tmp_path / "converted.md"
        result = markitdown_cli.DocumentConverterResult("# From stdin")
        converter = MagicMock()
        converter.convert_stream.return_value = result
        monkeypatch.setattr(
            markitdown_cli, "MarkItDown", MagicMock(return_value=converter)
        )
        monkeypatch.setattr(markitdown_cli, "estimate_token_count", lambda text: 3)
        monkeypatch.setattr(
            sys,
            "argv",
            ["markitdown", "--estimate-tokens", "-o", str(output)],
        )
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"input")))

        main()

        captured = capsys.readouterr()
        assert output.read_text(encoding="utf-8") == "# From stdin"
        assert captured.out == ""
        assert captured.err == "Estimated tokens (cl100k_base): 3\n"
        assert result.estimated_token_count == 3

    @pytest.mark.parametrize(
        "error",
        [
            ImportError("Token estimation requires markitdown[tokens]"),
            RuntimeError("encoding failed"),
        ],
    )
    def test_estimation_errors_are_reported(self, monkeypatch, capsys, error):
        import markitdown.__main__ as markitdown_cli

        converter = MagicMock()
        converter.convert.return_value = markitdown_cli.DocumentConverterResult("text")
        monkeypatch.setattr(
            markitdown_cli, "MarkItDown", MagicMock(return_value=converter)
        )

        def fail_estimation(text):
            raise error

        monkeypatch.setattr(markitdown_cli, "estimate_token_count", fail_estimation)
        monkeypatch.setattr(
            sys, "argv", ["markitdown", "--estimate-tokens", "input.txt"]
        )
        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Token estimation failed" in captured.err
        assert str(error) in captured.err

    def test_batch_manifest_reports_file_and_aggregate_counts_and_failures(
        self, tmp_path, monkeypatch, capsys
    ):
        import markitdown.__main__ as markitdown_cli

        input_root = tmp_path / "input"
        output_root = tmp_path / "output"
        input_root.mkdir()
        (input_root / "a.txt").write_text("a", encoding="utf-8")
        (input_root / "b.txt").write_text("b", encoding="utf-8")

        class StubMarkItDown:
            def __init__(self, **kwargs):
                pass

            def convert(self, source, **kwargs):
                if source.name == "a.txt":
                    raise RuntimeError("conversion failed")
                return markitdown_cli.DocumentConverterResult("# B")

        monkeypatch.setattr(markitdown_cli, "MarkItDown", StubMarkItDown)
        monkeypatch.setattr(markitdown_cli, "estimate_token_count", lambda text: 5)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_root),
                "--output-dir",
                str(output_root),
                "--estimate-tokens",
            ],
        )

        with pytest.raises(SystemExit) as exc:
            main()

        assert exc.value.code == 1
        manifest = json.loads(
            (output_root / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["totals"] == {
            "total": 2,
            "success": 1,
            "failed": 1,
            "estimated_token_count": 5,
        }
        assert manifest["files"][0]["estimated_token_count"] is None
        assert manifest["files"][1]["estimated_token_count"] == 5
        assert "estimated tokens: 5" in capsys.readouterr().err


class TestCLIBatchArguments:
    @pytest.mark.parametrize(
        "args",
        [
            ["markitdown", "--input-dir", "missing", "--output-dir", "out"],
            ["markitdown", "--input-dir", ".", "--output-dir", "out", "-o", "one.md"],
            ["markitdown", "--input-dir", ".", "--output-dir", "out", "input.pdf"],
            ["markitdown", "--input-dir", ".", "--output-dir", "out", "--workers", "0"],
        ],
    )
    def test_batch_argument_errors(self, args, monkeypatch):
        import markitdown.__main__ as markitdown_cli

        monkeypatch.setattr(sys, "argv", args)
        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()
        assert exc.value.code != 0

    def test_output_inside_input_is_excluded_and_overlap_is_rejected(
        self, tmp_path, monkeypatch, capsys
    ):
        import markitdown.__main__ as markitdown_cli

        input_root = tmp_path / "input"
        output_root = input_root / "output"
        input_root.mkdir()
        (input_root / "source.txt").write_text("source", encoding="utf-8")
        output_root.mkdir()
        (output_root / "existing.md").write_text("old", encoding="utf-8")

        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_root),
                "--output-dir",
                str(output_root),
            ],
        )

        class StubMarkItDown:
            def __init__(self, **kwargs):
                pass

            def convert(self, source, **kwargs):
                return SimpleNamespace(markdown="converted")

        monkeypatch.setattr(markitdown_cli, "MarkItDown", StubMarkItDown)
        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()
        assert exc.value.code == 0
        manifest = json.loads((output_root / "manifest.json").read_text(encoding="utf-8"))
        assert [record["source"] for record in manifest["files"]] == ["source.txt"]

        input_inside_output = tmp_path / "container" / "input"
        input_inside_output.mkdir(parents=True)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "markitdown",
                "--input-dir",
                str(input_inside_output),
                "--output-dir",
                str(tmp_path / "container"),
            ],
        )
        with pytest.raises(SystemExit) as exc:
            markitdown_cli.main()
        assert exc.value.code == 1
        assert "overlapping" in capsys.readouterr().err


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
