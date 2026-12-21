"""Opt-in parallel page extraction for ``PdfConverter`` (``pdf_workers=N``).

Pages are split into contiguous ranges and extracted in ``spawn`` worker
processes using exactly the same bounded pdfplumber / pdfminer adapters as the
sequential converter, then reassembled in page order, so the output is identical.

The conversion's ``PdfLimits`` budget covers all workers together: every
character is charged to one shared counter, under a lock, before it is created,
exactly as in the sequential converter. A worker that cannot get the lock within
``_LOCK_TIMEOUT`` seconds (for example because a worker died holding it) fails,
and the document is converted sequentially. The timeout only bounds waiting for
the lock: it does not bound how long a worker takes to parse its pages, and the
parent waits for every worker to stop before it reads the counter or falls back.
Work done by a failed attempt stays charged, like any other repeated extraction.
Exceeding a limit is terminal and never falls back.

``extract_markdown`` returns ``None`` whenever parallel extraction is not used
or does not complete (too few CPUs, a worker failed, ...). The caller then
runs the unchanged sequential converter, so a failure never produces partial or
reordered output. Each such case emits a ``PdfParallelWarning`` that says why,
except for PDFs with fewer than two pages or that pdfplumber cannot open, which
the sequential converter handles exactly as before.

Notes:
- The PDF is passed to workers through ``multiprocessing.shared_memory``; only
  its name and size travel through the worker start-up pipe. CPython writes the
  start-up data to that pipe while still holding the pipe's read end, so if a
  worker died before reading a large payload, the parent would block forever.
- ``spawn`` re-imports the caller's ``__main__`` module in every worker, so
  scripts must call the converter under ``if __name__ == "__main__":``.
- Supported on Linux and Windows; elsewhere conversion stays sequential.
- Memory is not checked. Each worker holds its own copy of the PDF, so callers
  choose ``pdf_workers`` to fit their memory or container limit.
- One parallel conversion runs per process at a time; concurrent calls convert
  sequentially. Other processes on the machine are not coordinated with.
"""

from __future__ import annotations

import io
import multiprocessing
import os
import sys
import threading
import warnings
from concurrent.futures import ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from multiprocessing.shared_memory import SharedMemory
from typing import Any, Callable, Optional

from .._exceptions import ResourceLimitExceeded
from .._pdf_limits import (
    PdfLimits,
    PdfTextParts,
    _current_pdf_budget,
    _PdfBudget,
    pdf_budget,
    pdf_context,
)

_SHM_SLACK = 16 * 1024 * 1024
# The budget lock is held for microseconds per character, so waiting this long
# means that its holder died or stopped.
_LOCK_TIMEOUT = 30.0
# The shared counter never exceeds max_total_chars. Below this bound it fits a
# signed 64-bit counter, and on 32-bit Python, where the counter is written as
# two 32-bit halves, its upper half never changes, so a worker killed in the
# middle of a write cannot leave a wrong count.
_COUNTER_LIMIT = 2**63 - 1 if sys.maxsize > 2**32 else 2**32 - 1

_ENTRY_POINT_ERROR = (
    "pdf_workers was used while a worker process was importing the main module. "
    "The calling script converts PDFs at import time, so every worker would run "
    'the conversion again. Call the converter under `if __name__ == "__main__":` '
    "(see 'Safe importing of main module' in the multiprocessing documentation)."
)


class PdfParallelWarning(RuntimeWarning):
    """``pdf_workers`` was requested, but the PDF was converted sequentially."""


# After a pool-level failure (a worker died or could not start), parallel
# conversion stays disabled for the rest of the process, so a broken
# environment is not retried for every document.
_disabled_reason: Optional[str] = None
_pool_lock = threading.Lock()


class _PoolFailure(Exception):
    """The worker pool itself failed."""


class _TaskFailure(Exception):
    """A worker raised while extracting pages; the pool is healthy."""


def extract_markdown(pdf: bytes, pdf_workers: int) -> Optional[str]:
    """Return the joined page text, or None to use the sequential converter.

    The returned text corresponds to what ``PdfConverter.convert`` produces
    before its empty-result fallback and numbering post-processing.
    """
    from ..converter_utils._pdf import open_pdf

    reason = _environment_reason()
    if reason is not None:
        _warn(reason)
        return None
    if pdf_budget().limits.max_total_chars > _COUNTER_LIMIT:
        _warn("max_total_chars is too large for the shared character counter")
        return None

    try:
        with open_pdf(io.BytesIO(pdf)) as document:
            n_pages = len(document.pages)
    except Exception:
        return None  # the sequential converter handles unreadable PDFs as before
    if n_pages < 2:
        return None

    # One pool per process at a time: concurrent calls would otherwise multiply
    # the number of workers and their memory use. Others convert sequentially.
    if not _pool_lock.acquire(blocking=False):
        _warn("another parallel PDF conversion is already running in this process")
        return None
    try:
        return _plan_and_extract(pdf, pdf_workers, n_pages)
    finally:
        _pool_lock.release()


def _plan_and_extract(pdf: bytes, pdf_workers: int, n_pages: int) -> Optional[str]:
    global _disabled_reason
    workers = min(pdf_workers, n_pages, _cpu_count())
    if workers < 2:
        _warn("fewer than 2 CPUs are available")
        return None
    if not _shared_memory_has_room(len(pdf)):
        _warn("/dev/shm has too little free space for the PDF")
        return None

    try:
        shm = SharedMemory(create=True, size=len(pdf))
    except (OSError, ValueError) as exc:
        _warn(f"shared memory is unavailable ({type(exc).__name__}: {exc})")
        return None
    try:
        try:
            buffer = shm.buf
            assert buffer is not None  # only None after close()
            buffer[: len(pdf)] = pdf
        except (OSError, ValueError, BufferError) as exc:
            _warn(f"the PDF could not be copied to shared memory ({exc!r})")
            return None
        return _extract_in_pool(shm.name, len(pdf), n_pages, workers)
    except _PoolFailure as exc:
        _disabled_reason = str(exc)
        _warn(
            f"{exc}. Parallel PDF conversion is disabled for the rest of this "
            "process. Possible causes: the operating system terminated a worker "
            "(for example for lack of memory), worker processes cannot be "
            "started here, or the main script lacks an "
            '`if __name__ == "__main__":` guard'
        )
        return None
    except _TaskFailure as exc:
        _warn(f"a worker failed ({exc})")
        return None
    finally:
        shm.close()
        try:
            shm.unlink()  # no-op on Windows, where the last close frees it
        except FileNotFoundError:
            pass


def _extract_in_pool(shm_name: str, size: int, n_pages: int, workers: int) -> str:
    ranges = _page_ranges(n_pages, workers)
    budget = pdf_budget()
    context = multiprocessing.get_context("spawn")
    try:
        used = context.Value("q", budget.characters)
        pool = ProcessPoolExecutor(
            max_workers=workers,
            mp_context=context,
            initializer=_init_worker,
            initargs=(shm_name, size, budget.limits, used, _LOCK_TIMEOUT),
        )
    except Exception as exc:
        raise _PoolFailure(f"the worker pool could not be created ({exc})") from exc
    try:
        parts = PdfTextParts()
        any_form = False
        for pages in _run(pool, _plumber_range, ranges):
            for is_form, text in pages:
                any_form = any_form or is_form
                if text is not None:
                    parts.append(text)
        # Same global decision as the sequential converter: without any
        # form-style page, the whole document is extracted with pdfminer.
        if any_form:
            return parts.join().strip()
        texts = PdfTextParts(separator="")
        for text in _run(pool, _pdfminer_range, ranges):
            texts.append(text)
        return texts.join()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        # Also after a failure. shutdown() has waited for every worker to exit,
        # so none can change the counter now; read it without the lock, which a
        # worker that died may still hold.
        budget.characters = used.get_obj().value


def _run(
    pool: ProcessPoolExecutor, fn: Callable, ranges: list[tuple[int, int]]
) -> list:
    try:
        futures = [pool.submit(_budgeted, fn, start, stop) for start, stop in ranges]
        # The executor can miss the death of the worker it started last until
        # something wakes it up again, so wake it once all have been started.
        pool.submit(int)
    except Exception as exc:  # submit() starts the worker processes
        raise _PoolFailure(f"a worker failed to start ({type(exc).__name__})") from exc
    wait(futures)
    errors = [future.exception() for future in futures]
    # A limit exceeded in any worker is terminal, whatever else went wrong.
    for error in errors:
        if isinstance(error, ResourceLimitExceeded):
            pdf_budget().fail(str(error))
    for error in errors:
        if isinstance(error, BrokenProcessPool):
            raise _PoolFailure("a worker process exited unexpectedly") from error
        if error is not None:
            raise _TaskFailure(f"{type(error).__name__}: {error}") from error
    results = [future.result() for future in futures]
    for result, (start, stop) in zip(results, ranges):
        if isinstance(result, list) and len(result) != stop - start:
            raise _TaskFailure(f"pages {start}-{stop} returned {len(result)} results")
    return results


def _page_ranges(n_pages: int, n_chunks: int) -> list[tuple[int, int]]:
    """Split [0, n_pages) into n_chunks contiguous, near-equal ranges."""
    base, extra = divmod(n_pages, n_chunks)
    ranges, start = [], 0
    for i in range(n_chunks):
        stop = start + base + (1 if i < extra else 0)
        ranges.append((start, stop))
        start = stop
    return ranges


# --------------------------------------------------------------------- workers

_worker_pdf: bytes = b""
_worker_limits = PdfLimits()
_worker_used: Any = None
_worker_lock_timeout = _LOCK_TIMEOUT


def _init_worker(
    shm_name: str, size: int, limits: PdfLimits, used: Any, lock_timeout: float
) -> None:
    global _worker_pdf, _worker_limits, _worker_used, _worker_lock_timeout
    _worker_limits, _worker_used, _worker_lock_timeout = limits, used, lock_timeout
    kwargs: dict[str, Any] = {"track": False} if sys.version_info >= (3, 13) else {}
    shm = SharedMemory(name=shm_name, **kwargs)
    try:
        buffer = shm.buf
        assert buffer is not None  # only None after close()
        _worker_pdf = bytes(buffer[:size])
    finally:
        shm.close()


class _SharedBudget(_PdfBudget):
    """The conversion's budget, with the character count shared by all workers."""

    def character(self, page_characters: int) -> None:
        lock = _worker_used.get_lock()
        if not lock.acquire(timeout=_worker_lock_timeout):
            raise RuntimeError("the shared character budget is not responding")
        try:
            shared = _worker_used.get_obj()
            self.characters = shared.value
            super().character(page_characters)
            shared.value = self.characters
        finally:
            lock.release()


def _budgeted(fn: Callable, start: int, stop: int) -> Any:
    token = _current_pdf_budget.set(_SharedBudget(_worker_limits))
    try:
        with pdf_context():  # re-raises a limit failure that a parser wrapped
            return fn(start, stop)
    finally:
        _current_pdf_budget.reset(token)


def _plumber_range(start: int, stop: int) -> list[tuple[bool, Optional[str]]]:
    """The sequential converter's per-page loop body for pages [start, stop)."""
    from ..converter_utils._pdf import open_pdf
    from ._pdf_converter import _extract_form_content_from_words

    results: list[tuple[bool, Optional[str]]] = []
    parts = PdfTextParts()  # bounds the text this worker retains
    pages = list(range(start + 1, stop + 1))  # pdfplumber page numbers are 1-based
    with open_pdf(io.BytesIO(_worker_pdf), pages=pages) as document:
        for page in document.pages:
            try:
                content = _extract_form_content_from_words(page)
                is_form = content is not None
                if content is None:
                    content = (page.extract_text() or "").strip()
                text = content if content.strip() else None
                if text is not None:
                    parts.append(text)
                results.append((is_form, text))
            finally:
                page.close()
    return results


def _pdfminer_range(start: int, stop: int) -> str:
    from ..converter_utils._pdf import extract_text

    return extract_text(io.BytesIO(_worker_pdf), page_numbers=set(range(start, stop)))


# ------------------------------------------------------------ resource checks


def _environment_reason() -> Optional[str]:
    """Why worker processes must not be started here, or None."""
    if getattr(multiprocessing.current_process(), "_inheriting", False):
        # The same condition multiprocessing itself rejects: this process is
        # still importing the parent's __main__ module. Raise instead of
        # converting a second time inside the worker.
        raise RuntimeError(_ENTRY_POINT_ERROR)
    if multiprocessing.parent_process() is not None:
        return "already running inside a multiprocessing worker"
    if not sys.platform.startswith(("linux", "win32")):
        return "not supported on this platform"
    if getattr(sys, "frozen", False):
        return "not supported in frozen executables"
    if _disabled_reason is not None:
        return f"disabled after an earlier failure ({_disabled_reason})"
    return None


def _cpu_count() -> int:
    """CPUs usable by this process, including its affinity mask."""
    process_cpu_count = getattr(os, "process_cpu_count", None)  # Python 3.13+
    if process_cpu_count is not None:
        count = process_cpu_count()
    elif hasattr(os, "sched_getaffinity"):
        count = len(os.sched_getaffinity(0))
    else:
        count = os.cpu_count()
    # ProcessPoolExecutor supports at most 61 workers on Windows.
    return min(count or 1, 61) if sys.platform == "win32" else count or 1


def _shared_memory_has_room(size: int) -> bool:
    """On Linux, shared memory lives in /dev/shm (often only 64 MiB in
    containers), and writing past its free space raises SIGBUS, which kills the
    process, instead of an exception. So check first."""
    if not sys.platform.startswith("linux"):
        return True
    try:
        stat = os.statvfs("/dev/shm")
    except OSError:
        return False
    return stat.f_bavail * stat.f_frsize >= size + _SHM_SLACK


def _warn(reason: str) -> None:
    warnings.warn(
        f"pdf_workers: {reason}; converting sequentially.",
        PdfParallelWarning,
        stacklevel=3,
    )
