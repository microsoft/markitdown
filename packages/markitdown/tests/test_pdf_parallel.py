"""Opt-in parallel PDF page extraction (``pdf_workers``)."""

import faulthandler
import hashlib
import io
import multiprocessing
import os
import subprocess
import sys
import threading
import time
import warnings
import zipfile
from concurrent.futures import ProcessPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from markitdown import (
    FileConversionException,
    MarkItDown,
    PdfLimits,
    ResourceLimitExceeded,
    StreamInfo,
)
from markitdown._pdf_limits import pdf_budget, pdf_context
from markitdown.converters import PdfConverter, _pdf_converter, _pdf_parallel
from markitdown.converters._pdf_parallel import PdfParallelWarning

TEST_FILES_DIR = os.path.join(os.path.dirname(__file__), "test_files")

EQUIVALENCE_FIXTURES = [
    "pdf_cleanup_plain.pdf",  # plain text only: per-range pdfminer path
    "REPAIR-2022-INV-001_multipage.pdf",  # form pages
    "SPARSE-2024-INV-1234_borderless_table.pdf",
    "MEDRPT-2024-PAT-3847_medical_report_scan.pdf",  # scanned: no text layer
]  # pdf_cleanup_mixed.pdf is covered through MarkItDown in TestParallelOutput


def _text_pdf(pages: list[list[str]]) -> bytes:
    """Build a minimal PDF with one Helvetica text line per list entry."""
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # page tree, filled in below
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for lines in pages:
        ops = ["BT /F1 12 Tf 72 720 Td 16 TL"]
        for line in lines:
            escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            ops.append(f"({escaped}) Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
        objects.append(
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
        )
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % len(objects)
        )
        kids.append(len(objects))
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % kid for kid in kids),
        len(kids),
    )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def _read_fixture(name: str) -> bytes:
    with open(os.path.join(TEST_FILES_DIR, name), "rb") as f:
        return f.read()


def _convert(data: bytes, **kwargs) -> str:
    return (
        PdfConverter()
        .convert(io.BytesIO(data), StreamInfo(extension=".pdf"), **kwargs)
        .markdown
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# Worker replacements for fault injection. They are module-level so that spawned
# workers can import them by name, exactly like the real worker functions.
def _raising_range(start, stop):
    raise RuntimeError("injected worker failure")


def _exiting_range(start, stop):
    os._exit(3)


def _exiting_init(shm_name, size, limits, used, lock_timeout):
    os._exit(4)


def _extracting_then_raising_range(start, stop):
    _pdf_parallel._plumber_range(start, stop)
    raise RuntimeError("injected worker failure")


def _extracting_then_exiting_range(start, stop):
    _pdf_parallel._plumber_range(start, stop)
    os._exit(3)


def _raising_or_limited_range(start, stop):
    if start == 0:
        raise RuntimeError("injected worker failure")
    pdf_budget().fail("injected limit")


def _wrapping_limit_range(start, stop):
    try:
        return _pdf_parallel._plumber_range(start, stop)
    except ResourceLimitExceeded as exc:
        raise ValueError("wrapped parser error") from exc


def _swallowing_limit_range(start, stop):
    try:
        return _pdf_parallel._plumber_range(start, stop)
    except ResourceLimitExceeded:
        return []


def _exiting_or_outliving_range(start, stop):
    marker = os.environ["MARKITDOWN_TEST_MARKER"]
    if start == 0:  # crash once the other worker is running
        deadline = time.monotonic() + 60
        while not os.path.exists(marker) and time.monotonic() < deadline:
            time.sleep(0.05)
        os._exit(3)
    import signal

    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # outlive the pool's terminate()
    open(marker, "w").close()
    time.sleep(1)
    _pdf_parallel._plumber_range(start, stop)  # charges its 400 characters
    os._exit(0)  # a worker of a broken pool would otherwise wait for more work


def _exiting_with_lock_range(start, stop):
    _pdf_parallel._worker_used.get_lock().acquire()
    os._exit(3)


def _locking_or_charging_range(start, stop):
    if start == 0:  # takes the budget lock and keeps it
        _pdf_parallel._worker_used.get_lock().acquire()
        time.sleep(5)  # longer than the test's timeout; never releases it
        return []
    return _pdf_parallel._plumber_range(start, stop)


def _exiting_or_blocking_range(start, stop):
    if start == 0:
        os._exit(3)
    time.sleep(600)


def _convert_in_worker(path):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        markdown = MarkItDown().convert(path, pdf_workers=2).markdown
    return markdown, [
        str(w.message) for w in caught if issubclass(w.category, PdfParallelWarning)
    ]


PARALLEL_PLATFORM = sys.platform.startswith(("linux", "win32"))


@pytest.fixture
def parallel(monkeypatch, recwarn):
    """Deterministic resources; records pools and shared-memory blocks.

    Teardown fails the test on any unexpected fallback warning and on any
    shared-memory block that was not released, after success or failure.
    """
    if not PARALLEL_PLATFORM:
        pytest.skip("parallel PDF conversion is not supported on this platform")
    monkeypatch.setattr(_pdf_parallel, "_disabled_reason", None)
    monkeypatch.setattr(_pdf_parallel, "_cpu_count", lambda: 4)
    state = SimpleNamespace(pools=[], blocks=[])

    class RecordingPool(ProcessPoolExecutor):
        def __init__(self, *args, **kwargs):
            state.pools.append(kwargs["max_workers"])
            super().__init__(*args, **kwargs)

    class RecordingSharedMemory(_pdf_parallel.SharedMemory):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.unlinked = False
            state.blocks.append(self)

        def unlink(self):
            self.unlinked = True
            super().unlink()

    monkeypatch.setattr(_pdf_parallel, "ProcessPoolExecutor", RecordingPool)
    monkeypatch.setattr(_pdf_parallel, "SharedMemory", RecordingSharedMemory)
    yield state
    assert all(block.unlinked for block in state.blocks)
    if sys.platform.startswith("linux"):
        assert not any(os.path.exists(f"/dev/shm/{b.name}") for b in state.blocks)
    # Warnings a test expects are consumed by its pytest.warns block.
    unexpected = [
        str(w.message) for w in recwarn if issubclass(w.category, PdfParallelWarning)
    ]
    assert not unexpected, unexpected


class TestDefaultBehaviour:
    def test_sequential_by_default(self, monkeypatch):
        def fail(*args, **kwargs):
            raise AssertionError("parallel path used without pdf_workers")

        monkeypatch.setattr(_pdf_parallel, "extract_markdown", fail)
        path = os.path.join(TEST_FILES_DIR, "pdf_cleanup_mixed.pdf")
        assert MarkItDown().convert(path).markdown
        assert MarkItDown().convert(path, pdf_workers=None).markdown
        assert MarkItDown().convert(path, pdf_workers=1).markdown

    @pytest.mark.parametrize("value", [0, -2])
    def test_invalid_worker_count(self, value):
        with pytest.raises(ValueError, match="pdf_workers"):
            _convert(_read_fixture("pdf_cleanup_plain.pdf"), pdf_workers=value)

    @pytest.mark.parametrize("value", ["2", 2.0, True])
    def test_invalid_worker_type(self, value):
        with pytest.raises(TypeError, match="pdf_workers"):
            _convert(_read_fixture("pdf_cleanup_plain.pdf"), pdf_workers=value)

    def test_invalid_value_reported_through_markitdown(self):
        path = os.path.join(TEST_FILES_DIR, "pdf_cleanup_plain.pdf")
        with pytest.raises(FileConversionException, match="pdf_workers"):
            MarkItDown().convert(path, pdf_workers=0)


class TestParallelOutput:
    @pytest.mark.parametrize("name", EQUIVALENCE_FIXTURES)
    def test_matches_sequential(self, parallel, name):
        data = _read_fixture(name)
        assert _convert(data, pdf_workers=2) == _convert(data)
        assert parallel.pools == [2]

    def test_page_order_and_numbering_across_worker_ranges(self, parallel):
        pages = [[f"Marker for page {n}", "Body text."] for n in range(1, 6)]
        # Ranges for 5 pages and 3 workers are pages 1-2, 3-4 and 5, so the
        # numbering ".1" ends the first range and its text starts the second.
        pages[1].append(".1")
        pages[2].insert(0, "The intent of this Request for Proposal.")
        data = _text_pdf(pages)
        markdown = _convert(data, pdf_workers=3)
        assert markdown == _convert(data)
        assert parallel.pools == [3]
        positions = [markdown.index(f"Marker for page {n}") for n in range(1, 6)]
        assert positions == sorted(positions)
        assert ".1 The intent of this Request for Proposal." in markdown

    def test_through_markitdown_from_a_thread(self, parallel):
        path = os.path.join(TEST_FILES_DIR, "pdf_cleanup_mixed.pdf")
        expected = MarkItDown().convert(path).markdown
        results = []
        thread = threading.Thread(
            target=lambda: results.append(
                MarkItDown().convert(path, pdf_workers=2).markdown
            )
        )
        thread.start()
        thread.join()
        assert results == [expected]
        assert parallel.pools == [2]


class TestFailures:
    """Every failure converts sequentially, with the same output, and warns.

    The ``parallel`` fixture also verifies that shared memory was released.
    """

    def test_worker_exception(self, parallel, monkeypatch):
        data = _read_fixture("pdf_cleanup_mixed.pdf")
        monkeypatch.setattr(_pdf_parallel, "_plumber_range", _raising_range)
        with pytest.warns(PdfParallelWarning, match="injected worker failure"):
            markdown = _convert(data, pdf_workers=2)
        assert markdown == _convert(data)
        assert _pdf_parallel._disabled_reason is None  # the pool itself was healthy
        assert len(parallel.blocks) == 1 and parallel.blocks[0].unlinked

    def test_worker_crash_disables_parallel_conversion(self, parallel, monkeypatch):
        data = _read_fixture("pdf_cleanup_plain.pdf")
        monkeypatch.setattr(_pdf_parallel, "_pdfminer_range", _exiting_range)
        with pytest.warns(PdfParallelWarning, match="exited unexpectedly"):
            markdown = _convert(data, pdf_workers=2)
        assert markdown == _convert(data)
        assert _pdf_parallel._disabled_reason is not None
        with pytest.warns(PdfParallelWarning, match="disabled after an earlier"):
            assert _convert(data, pdf_workers=2) == markdown
        assert parallel.pools == [2]  # no second pool
        assert len(parallel.blocks) == 1 and parallel.blocks[0].unlinked

    def test_worker_dies_during_startup(self, parallel, monkeypatch):
        # With the PDF in the start-up arguments this case blocked forever on
        # some platforms; fail loudly instead of hanging the test run.
        data = _read_fixture("REPAIR-2022-INV-001_multipage.pdf")
        monkeypatch.setattr(_pdf_parallel, "_init_worker", _exiting_init)
        faulthandler.dump_traceback_later(120, exit=True)
        try:
            with pytest.warns(PdfParallelWarning, match="exited unexpectedly"):
                markdown = _convert(data, pdf_workers=2)
        finally:
            faulthandler.cancel_dump_traceback_later()
        assert markdown == _convert(data)

    @pytest.mark.parametrize("error", [OSError(5, "injected"), KeyboardInterrupt()])
    def test_shared_memory_copy_failure(self, parallel, monkeypatch, error):
        class FailingBuffer:
            def __setitem__(self, key, value):
                raise error

        class FailingSharedMemory(_pdf_parallel.SharedMemory):  # still recording
            @property
            def buf(self):
                return FailingBuffer()

        monkeypatch.setattr(_pdf_parallel, "SharedMemory", FailingSharedMemory)
        data = _read_fixture("pdf_cleanup_mixed.pdf")
        if isinstance(error, OSError):
            with pytest.warns(PdfParallelWarning, match="could not be copied"):
                assert _convert(data, pdf_workers=2) == _convert(data)
        else:  # interrupts are not swallowed
            with pytest.raises(KeyboardInterrupt):
                _convert(data, pdf_workers=2)
        assert parallel.pools == []
        assert len(parallel.blocks) == 1 and parallel.blocks[0].unlinked
        assert _pdf_parallel._disabled_reason is None

    def test_unsupported_platform_converts_sequentially(self, monkeypatch):
        def fail(*args, **kwargs):
            raise AssertionError("worker pool created on an unsupported platform")

        data = _read_fixture("pdf_cleanup_mixed.pdf")
        expected = _convert(data)
        monkeypatch.setattr(_pdf_parallel, "_disabled_reason", None)
        monkeypatch.setattr(_pdf_parallel, "ProcessPoolExecutor", fail)
        monkeypatch.setattr(sys, "platform", "darwin")
        with pytest.warns(PdfParallelWarning, match="not supported on this platform"):
            assert _convert(data, pdf_workers=2) == expected

    def test_inside_a_multiprocessing_worker(self):
        path = os.path.join(TEST_FILES_DIR, "pdf_cleanup_plain.pdf")
        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(1, mp_context=context) as pool:
            markdown, messages = pool.submit(_convert_in_worker, path).result()
        assert markdown == MarkItDown().convert(path).markdown
        assert messages and "inside a multiprocessing worker" in messages[0]


class TestPdfLimits:
    """Workers enforce the conversion's PdfLimits exactly as sequentially."""

    # 4 pages of 200 characters, extracted twice (pdfplumber, then pdfminer).
    DATA = _text_pdf([["A" * 50] * 4] * 4)

    @pytest.mark.parametrize(
        "limits, error",
        [
            (dict(max_chars_per_page=199), "per-page"),
            (dict(max_chars_per_page=200), None),
            (dict(max_total_chars=799), "total"),  # first pass, across workers
            (dict(max_total_chars=1599), "total"),  # second pass
            (dict(max_total_chars=1600), None),
            (dict(max_output_chars=500), "output"),
        ],
    )
    def test_same_limits_as_sequential(self, parallel, limits, error):
        options = dict(pdf_limits=PdfLimits(**limits))
        if error is None:
            assert _convert(self.DATA, pdf_workers=2, **options) == _convert(
                self.DATA, **options
            )
        else:
            for workers in (None, 2):
                with pytest.raises(ResourceLimitExceeded, match=error):
                    _convert(self.DATA, pdf_workers=workers, **options)
        assert parallel.pools == [2]

    def test_workers_share_one_budget(self, parallel):
        # Every page is within the limit on its own; all of them are not.
        with pytest.raises(ResourceLimitExceeded, match="total"):
            with pdf_context(PdfLimits(max_total_chars=300)) as budget:
                _convert(self.DATA, pdf_workers=4)
        assert parallel.pools == [4]
        assert budget.characters == 300  # not 4 * 200, and never above

    @pytest.mark.parametrize("bits", [64, 32])
    def test_limit_too_large_for_the_counter(self, parallel, monkeypatch, bits):
        limit = 2**63 - 1 if bits == 64 else 2**32 - 1
        monkeypatch.setattr(_pdf_parallel, "_COUNTER_LIMIT", limit)
        with pdf_context(PdfLimits(max_total_chars=limit + 1)):
            with pytest.warns(PdfParallelWarning, match="too large"):
                assert _convert(self.DATA, pdf_workers=2) == _convert(self.DATA)
        with pdf_context(PdfLimits(max_total_chars=limit)):
            assert _convert(self.DATA, pdf_workers=2) == _convert(self.DATA)
        assert parallel.pools == [2]

    def test_uneven_pages_are_not_rejected(self, parallel):
        # One worker needs nearly the whole budget, the other almost none.
        data = _text_pdf([["A" * 50] * 10, ["B"]])
        options = dict(pdf_limits=PdfLimits(max_total_chars=1002))
        assert _convert(data, pdf_workers=2, **options) == _convert(data, **options)

    @pytest.mark.parametrize("limit, error", [(2400, None), (2399, "total")])
    def test_failed_attempt_stays_charged(self, parallel, monkeypatch, limit, error):
        # 800 characters in the failed attempt, then 1600 sequentially.
        monkeypatch.setattr(
            _pdf_parallel, "_plumber_range", _extracting_then_raising_range
        )
        options = dict(pdf_limits=PdfLimits(max_total_chars=limit))
        with pytest.warns(PdfParallelWarning, match="injected worker failure"):
            if error is None:
                assert _convert(self.DATA, pdf_workers=2, **options)
            else:
                with pytest.raises(ResourceLimitExceeded, match=error):
                    _convert(self.DATA, pdf_workers=2, **options)

    @pytest.mark.skipif(
        not sys.platform.startswith("linux"), reason="needs a SIGTERM to ignore"
    )
    def test_fallback_waits_for_surviving_workers(
        self, parallel, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("MARKITDOWN_TEST_MARKER", str(tmp_path / "running"))
        monkeypatch.setattr(
            _pdf_parallel, "_plumber_range", _exiting_or_outliving_range
        )
        faulthandler.dump_traceback_later(120, exit=True)
        try:
            with pdf_context() as budget:
                with pytest.warns(PdfParallelWarning, match="exited unexpectedly"):
                    _convert(self.DATA, pdf_workers=2)
        finally:
            faulthandler.cancel_dump_traceback_later()
        # The survivor's 400 characters, charged after the crash, then 1600 for
        # the sequential fallback: the counter was read only after it exited.
        assert budget.characters == 400 + 1600

    def test_crashed_attempt_stays_charged(self, parallel, monkeypatch):
        monkeypatch.setattr(
            _pdf_parallel, "_plumber_range", _extracting_then_exiting_range
        )
        with pdf_context() as budget:
            with pytest.warns(PdfParallelWarning, match="exited unexpectedly"):
                _convert(self.DATA, pdf_workers=2)
        # At least the crashed worker's 2 pages, at most all 4.
        assert 400 <= budget.characters - 1600 <= 800

    def test_limit_wins_over_another_workers_failure(self, parallel, monkeypatch):
        monkeypatch.setattr(_pdf_parallel, "_plumber_range", _raising_or_limited_range)
        with pytest.raises(ResourceLimitExceeded, match="injected limit"):
            _convert(self.DATA, pdf_workers=2)

    @pytest.mark.parametrize("fn", [_wrapping_limit_range, _swallowing_limit_range])
    def test_wrapped_limit_in_a_worker_is_terminal(self, parallel, monkeypatch, fn):
        # Like test_wrapped_character_failure_is_terminal in test_pdf.py, but
        # in a worker: neither the fallback nor the sequential converter runs.
        monkeypatch.setattr(_pdf_parallel, "_plumber_range", fn)
        retry = Mock(side_effect=AssertionError("must not retry"))
        monkeypatch.setattr(_pdf_converter, "open_pdf", retry)
        monkeypatch.setattr(_pdf_converter, "extract_text", retry)
        with pytest.raises(ResourceLimitExceeded, match="per-page character"):
            _convert(
                self.DATA, pdf_workers=2, pdf_limits=PdfLimits(max_chars_per_page=199)
            )
        retry.assert_not_called()
        assert parallel.pools == [2]

    def test_worker_death_is_noticed_while_others_block(self, parallel, monkeypatch):
        monkeypatch.setattr(_pdf_parallel, "_plumber_range", _exiting_or_blocking_range)
        faulthandler.dump_traceback_later(120, exit=True)
        try:
            with pytest.warns(PdfParallelWarning, match="exited unexpectedly"):
                markdown = _convert(self.DATA, pdf_workers=2)
        finally:
            faulthandler.cancel_dump_traceback_later()
        assert markdown == _convert(self.DATA)

    def test_worker_dies_holding_the_budget_lock(self, parallel, monkeypatch):
        monkeypatch.setattr(_pdf_parallel, "_plumber_range", _exiting_with_lock_range)
        faulthandler.dump_traceback_later(120, exit=True)
        try:
            with pytest.warns(PdfParallelWarning, match="exited unexpectedly"):
                markdown = _convert(self.DATA, pdf_workers=2)
        finally:
            faulthandler.cancel_dump_traceback_later()
        assert markdown == _convert(self.DATA)

    def test_budget_lock_timeout_falls_back(self, parallel, monkeypatch):
        # A worker keeps the lock: the others give up instead of waiting.
        monkeypatch.setattr(_pdf_parallel, "_LOCK_TIMEOUT", 2.0)
        monkeypatch.setattr(_pdf_parallel, "_plumber_range", _locking_or_charging_range)
        faulthandler.dump_traceback_later(120, exit=True)
        try:
            with pytest.warns(PdfParallelWarning, match="not responding"):
                markdown = _convert(self.DATA, pdf_workers=2)
        finally:
            faulthandler.cancel_dump_traceback_later()
        assert markdown == _convert(self.DATA)

    @pytest.mark.parametrize("limit, error", [(3200, None), (3199, "total")])
    def test_budget_shared_by_pdfs_in_a_zip(self, parallel, limit, error):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name in ("a.pdf", "b.pdf"):
                info = zipfile.ZipInfo(name, (2020, 6, 15, 12, 0, 0))
                archive.writestr(info, self.DATA)
        buffer.seek(0)
        converter = MarkItDown(pdf_limits=PdfLimits(max_total_chars=limit))
        options = dict(stream_info=StreamInfo(extension=".zip"), pdf_workers=2)
        if error is None:
            markdown = converter.convert_stream(buffer, **options).markdown
            assert markdown.count("A" * 50) == 32
        else:
            with pytest.raises(ResourceLimitExceeded, match=error):
                converter.convert_stream(buffer, **options)
        assert parallel.pools == [2, 2]


class TestWorkerBounds:
    @pytest.mark.parametrize(
        "requested, cpus, expected", [(8, 4, [4]), (2, 4, [2]), (8, 8, [5])]
    )
    def test_capped_by_request_cpus_and_pages(
        self, parallel, monkeypatch, requested, cpus, expected
    ):
        monkeypatch.setattr(_pdf_parallel, "_cpu_count", lambda: cpus)
        data = _text_pdf([[f"Page {n}"] for n in range(5)])
        assert _convert(data, pdf_workers=requested) == _convert(data)
        assert parallel.pools == expected

    @pytest.mark.parametrize(
        "name, value, message",
        [
            ("_cpu_count", lambda: 1, "fewer than 2 CPUs"),
            ("_shared_memory_has_room", lambda size: False, "/dev/shm"),
        ],
    )
    def test_sequential_without_resources(
        self, parallel, monkeypatch, name, value, message
    ):
        monkeypatch.setattr(_pdf_parallel, name, value)
        data = _read_fixture("pdf_cleanup_mixed.pdf")
        with pytest.warns(PdfParallelWarning, match=message):
            assert _convert(data, pdf_workers=2) == _convert(data)
        assert parallel.pools == [] and parallel.blocks == []

    def test_one_parallel_conversion_at_a_time(self, parallel):
        data = _read_fixture("pdf_cleanup_mixed.pdf")
        assert _pdf_parallel._pool_lock.acquire(blocking=False)
        try:
            with pytest.warns(PdfParallelWarning, match="already running"):
                assert _convert(data, pdf_workers=2) == _convert(data)
        finally:
            _pdf_parallel._pool_lock.release()
        assert parallel.pools == []


_UNGUARDED_SCRIPT = """\
import hashlib, sys, warnings
warnings.simplefilter("always")
from markitdown import MarkItDown

# Deliberately no `if __name__ == "__main__":` guard.
result = MarkItDown().convert(sys.argv[1], pdf_workers=2)
with open(sys.argv[2], "a") as f:
    f.write(hashlib.sha256(result.markdown.encode()).hexdigest() + "\\n")
"""


@pytest.mark.skipif(
    not PARALLEL_PLATFORM or _pdf_parallel._cpu_count() < 2,
    reason="needs parallel conversion and 2 CPUs",
)
def test_unguarded_script_does_not_convert_in_workers(tmp_path):
    """spawn re-imports the calling script in every worker.

    Guarded entry points are exercised by every other test in this module,
    which run under pytest's guarded main module.
    """
    script = tmp_path / "unguarded.py"
    script.write_text(_UNGUARDED_SCRIPT)
    marker = tmp_path / "results.txt"
    path = os.path.join(TEST_FILES_DIR, "pdf_cleanup_mixed.pdf")
    completed = subprocess.run(
        [sys.executable, str(script), path, str(marker)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert completed.returncode == 0, completed.stderr
    # Only the parent completed a conversion; it fell back and said why.
    assert marker.read_text().splitlines() == [
        _sha(MarkItDown().convert(path).markdown)
    ]
    assert "PdfParallelWarning" in completed.stderr
    assert "__main__" in completed.stderr
