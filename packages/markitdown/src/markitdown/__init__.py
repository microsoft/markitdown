# SPDX-FileCopyrightText: 2024-present Adam Fourney <adamfo@microsoft.com>
#
# SPDX-License-Identifier: MIT

from .__about__ import __version__
from ._markitdown import (
    MarkItDown,
    PRIORITY_SPECIFIC_FILE_FORMAT,
    PRIORITY_GENERIC_FILE_FORMAT,
)
from ._base_converter import DocumentConverterResult, AsyncDocumentConverterResult, DocumentConverter
from ._stream_info import StreamInfo
from ._archive import ArchiveLimits
from ._pdf_limits import PdfLimits
from ._exceptions import (
    ResourceLimitExceeded,
    ArchiveLimitExceeded,
    MarkItDownException,
    MissingDependencyException,
    FailedConversionAttempt,
    FileConversionException,
    UnsupportedFormatException,
)

__all__ = [
    "__version__",
    "MarkItDown",
    "DocumentConverter",
    "DocumentConverterResult",
    "AsyncDocumentConverterResult",
    "MarkItDownException",
    "ResourceLimitExceeded",
    "ArchiveLimits",
    "PdfLimits",
    "ArchiveLimitExceeded",
    "MissingDependencyException",
    "FailedConversionAttempt",
    "FileConversionException",
    "UnsupportedFormatException",
    "StreamInfo",
    "PRIORITY_SPECIFIC_FILE_FORMAT",
    "PRIORITY_GENERIC_FILE_FORMAT",
]
