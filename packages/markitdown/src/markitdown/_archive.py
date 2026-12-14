"""Bound ZIP member expansion performed by MarkItDown itself."""

import io
import math
import zipfile
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from typing import BinaryIO, IO, Iterator, NoReturn, Optional, Union, cast

from ._exceptions import ArchiveLimitExceeded, UnsupportedFormatException


@dataclass(frozen=True)
class ArchiveLimits:
    """Limits for application-owned archive reads in one conversion.

    The total counts repeated reads, including cached members and nested archives.
    Failed reads retain a conservative reservation for output produced before
    an exception.
    The ratio is uncompressed bytes / compressed bytes; members up to ratio_grace_bytes
    are exempt from the ratio check, but not the absolute byte limits.
    Only stored and deflated members are read, regardless of these limits.
    These limits do not constrain third-party parsers or total process memory.
    """

    max_member_bytes: int = 32 * 1024 * 1024
    max_total_bytes: int = 128 * 1024 * 1024
    max_entries: int = 10_000
    max_depth: int = 16
    max_compression_ratio: float = 100.0
    ratio_grace_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        for name in ("max_member_bytes", "max_total_bytes", "max_entries", "max_depth"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if (
            isinstance(self.ratio_grace_bytes, bool)
            or not isinstance(self.ratio_grace_bytes, int)
            or self.ratio_grace_bytes < 0
        ):
            raise ValueError("ratio_grace_bytes must be a nonnegative integer")
        ratio = self.max_compression_ratio
        if (
            isinstance(ratio, bool)
            or not isinstance(ratio, (int, float))
            or not math.isfinite(ratio)
            or ratio < 1
        ):
            raise ValueError("max_compression_ratio must be finite and at least 1")


@dataclass
class _ArchiveBudget:
    limits: ArchiveLimits
    bytes_read: int = 0
    entries: int = 0
    depth: int = 0
    failure: Optional[str] = None

    def check(self) -> None:
        if self.failure is not None:
            raise ArchiveLimitExceeded(self.failure)

    def fail(self, message: str) -> NoReturn:
        self.failure = message
        raise ArchiveLimitExceeded(message)

    @property
    def remaining(self) -> int:
        return self.limits.max_total_bytes - self.bytes_read


# A context-local budget follows synchronous converter recursion without passing
# internal options to HTML/image libraries. Independent conversions get new state.
_current_budget: ContextVar[Optional[_ArchiveBudget]] = ContextVar(
    "markitdown_archive_budget", default=None
)


@contextmanager
def archive_context(limits: Optional[ArchiveLimits] = None) -> Iterator[_ArchiveBudget]:
    if limits is not None and not isinstance(limits, ArchiveLimits):
        raise TypeError("archive_limits must be an ArchiveLimits instance")
    budget = _current_budget.get()
    token = None
    if budget is None:
        budget = _ArchiveBudget(limits if limits is not None else ArchiveLimits())
        token = _current_budget.set(budget)
    try:
        budget.check()
        yield budget
        # A converter must not turn a swallowed limit failure into success.
        budget.check()
    finally:
        if token is not None:
            _current_budget.reset(token)


class ArchiveReader:
    """Bound stored/deflated member reads; never expose a raw member stream."""

    CHUNK_SIZE = 64 * 1024

    def __init__(
        self,
        archive: zipfile.ZipFile,
        budget: _ArchiveBudget,
        *,
        skip_unsupported_compression: bool = False,
    ):
        self._archive = archive
        self._budget = budget
        self._skip_unsupported_compression = skip_unsupported_compression

    def infolist(self) -> list[zipfile.ZipInfo]:
        return self._archive.infolist()

    def namelist(self) -> list[str]:
        return self._archive.namelist()

    @property
    def comment(self) -> bytes:
        return self._archive.comment

    def iter_chunks(self, member: Union[str, zipfile.ZipInfo]) -> Iterator[bytes]:
        """Yield bounded chunks. Consume through EOF to validate the member size."""
        budget = self._budget
        budget.check()
        info = self._archive.getinfo(member) if isinstance(member, str) else member
        # On supported Python versions, ZipExtFile can decompress BZIP2/LZMA
        # without an output bound before truncating to the declared file_size.
        # A bounded read() and metadata checks cannot make those codecs safe.
        # Use an allowlist so newly supported codecs are not enabled implicitly.
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            message = (
                f"Unsupported ZIP compression method {info.compress_type}: "
                f"{info.filename!r}; only stored and deflated members are supported"
            )
            if self._skip_unsupported_compression:
                raise UnsupportedFormatException(message)
            budget.fail(message)
        if info.file_size < 0 or info.compress_size < 0:
            budget.fail(f"Invalid ZIP member size: {info.filename!r}")
        if info.compress_size == 0 and info.file_size != 0:
            budget.fail(
                f"Invalid ZIP member with zero compressed size: {info.filename!r}"
            )

        limits = budget.limits
        # Integer arithmetic avoids overflow/rounding with large ZIP64 sizes.
        numerator, denominator = limits.max_compression_ratio.as_integer_ratio()
        ratio_limit = max(
            limits.ratio_grace_bytes, info.compress_size * numerator // denominator
        )
        member_limit = min(limits.max_member_bytes, ratio_limit)
        limit_name = (
            "compression ratio"
            if ratio_limit < limits.max_member_bytes
            else "member size"
        )
        if info.file_size > member_limit:
            budget.fail(f"Archive {limit_name} limit exceeded: {info.filename!r}")
        if info.file_size > budget.remaining:
            budget.fail("Archive total expansion limit exceeded")

        # ZipExtFile truncates decoded output to file_size before checking CRC.
        # Give it one extra byte so an understated size cannot silently discard
        # output and pass with the CRC of the declared prefix. Keep the original
        # metadata for validation, and retain the reservation on either a CRC
        # failure or an expanded-size mismatch before refunding any bytes.
        read_info = copy(info)
        read_info.file_size += 1
        member_bytes = 0
        with cast(zipfile.ZipExtFile, self._archive.open(read_info)) as source:
            while True:
                budget.check()
                remaining = budget.remaining
                allowance = min(member_limit - member_bytes, remaining)
                # A bounded one-byte probe distinguishes an exact fit from overflow.
                read_size = min(self.CHUNK_SIZE, allowance + 1)
                # ZipExtFile can raise (e.g. on CRC validation) after expanding
                # data but before returning it. Reserve before calling read(),
                # including its final internal block's possible read-ahead.
                reservation = read_size + zipfile.ZipExtFile.MIN_READ_SIZE - 1
                budget.bytes_read += reservation
                try:
                    # Avoid read() combining a short decoder result with another
                    # internal block and buffering output beyond this chunk.
                    chunk = source.read1(read_size)
                except Exception:
                    # Keep the entire reservation: the amount expanded is unknown.
                    # A limit failure must stay terminal across converter fallback.
                    if budget.remaining < 0:
                        budget.fail("Archive total expansion limit exceeded")
                    raise
                member_bytes += len(chunk)
                if member_bytes > member_limit:
                    budget.fail(
                        f"Archive {limit_name} limit exceeded: {info.filename!r}"
                    )
                if len(chunk) > remaining:
                    budget.fail("Archive total expansion limit exceeded")
                if member_bytes > info.file_size or (
                    not chunk and member_bytes != info.file_size
                ):
                    budget.fail(
                        f"ZIP member expanded size does not match metadata: {info.filename!r}"
                    )
                # Only a successful, size-consistent read can refund the unused
                # reservation, including EOF when the budget is exactly exhausted.
                budget.bytes_read -= reservation - len(chunk)
                if not chunk:
                    return
                yield chunk

    def copy_to(
        self, member: Union[str, zipfile.ZipInfo], destination: IO[bytes]
    ) -> None:
        for chunk in self.iter_chunks(member):
            # Support binary writers that accept only part of a chunk.
            remaining = memoryview(chunk)
            while remaining:
                written = destination.write(remaining)
                if written is None or written <= 0 or written > len(remaining):
                    raise OSError("Archive destination did not accept the data")
                remaining = remaining[written:]

    def read_bytes(self, member: Union[str, zipfile.ZipInfo]) -> bytes:
        with io.BytesIO() as output:
            self.copy_to(member, output)
            return output.getvalue()

    def account_cached_read(self, data: bytes) -> None:
        """Charge a reused member against the same total as a fresh read."""
        self._budget.check()
        if len(data) > self._budget.remaining:
            self._budget.fail("Archive total expansion limit exceeded")
        self._budget.bytes_read += len(data)


@contextmanager
def open_archive(
    stream: BinaryIO,
    *,
    limits: Optional[ArchiveLimits] = None,
    skip_unsupported_compression: bool = False,
) -> Iterator[ArchiveReader]:
    """Open an archive whose member reads allow only stored/deflated content.

    Unsupported compression is terminal by default. Generic ZIP conversion can
    opt into UnsupportedFormatException for individual members and skip them.
    Neither mode opens a member with an unsupported compression method.
    """
    with archive_context(limits) as budget:
        if budget.depth >= budget.limits.max_depth:
            budget.fail("Archive nesting depth limit exceeded")
        budget.depth += 1
        try:
            with zipfile.ZipFile(stream) as archive:
                # ZipFile has already parsed the central directory at this point.
                budget.entries += len(archive.infolist())
                if budget.entries > budget.limits.max_entries:
                    budget.fail("Archive entry count limit exceeded")
                yield ArchiveReader(
                    archive,
                    budget,
                    skip_unsupported_compression=skip_unsupported_compression,
                )
        finally:
            budget.depth -= 1
