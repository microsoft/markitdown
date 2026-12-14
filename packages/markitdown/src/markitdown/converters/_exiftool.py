import json
import re
import subprocess
from typing import Any, BinaryIO, Union

_VERSION_NUMBER = re.compile(r"\d+")


def _parse_version(version: str) -> tuple[int, ...]:
    """Read the numeric release components from an ExifTool version string.

    Distribution builds and pre-releases append suffixes to the version
    reported by ``exiftool -ver``, for example ``12.76+dfsg-1`` or
    ``13.00-beta``. Compare only the leading number of each dot-separated
    component so those builds are not rejected as unverifiable.
    """
    numbers = []
    for component in version.strip().split("."):
        match = _VERSION_NUMBER.match(component)
        if match is None:
            break
        numbers.append(int(match.group(0)))
    if not numbers:
        raise ValueError(f"Invalid ExifTool version: {version!r}")
    return tuple(numbers)


def exiftool_metadata(
    file_stream: BinaryIO,
    *,
    exiftool_path: Union[str, None],
) -> Any:  # Need a better type for json data
    # Nothing to do
    if not exiftool_path:
        return {}

    # Verify exiftool version
    try:
        version_output = subprocess.run(
            [exiftool_path, "-ver"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        version = _parse_version(version_output)
        min_version = (12, 24)
        if version < min_version:
            raise RuntimeError(
                f"ExifTool version {version_output} is vulnerable to CVE-2021-22204. "
                "Please upgrade to version 12.24 or later."
            )
    except OSError as e:
        raise RuntimeError(f"Failed to invoke exiftool at {exiftool_path}: {e}") from e
    except (subprocess.CalledProcessError, ValueError) as e:
        raise RuntimeError("Failed to verify ExifTool version.") from e

    # Run exiftool
    cur_pos = file_stream.tell()
    try:
        output = subprocess.run(
            [exiftool_path, "-json", "-"],
            input=file_stream.read(),
            capture_output=True,
            text=False,
        ).stdout

        # ExifTool always outputs UTF-8 encoded JSON, even if the input file is
        # not UTF-8 encoded. A file with no readable metadata produces an empty
        # array, which means "no metadata" rather than a failed conversion.
        results = json.loads(output.decode("utf-8"))
        return results[0] if results else {}
    except OSError as e:
        raise RuntimeError(f"Failed to invoke exiftool at {exiftool_path}: {e}") from e
    finally:
        file_stream.seek(cur_pos)
