import re

# Match a pipe and the backslashes before it without retrying inside the run.
_PIPE_ESCAPE_RE = re.compile(r"(?<!\\)(\\*)\|")


def escape_table_cell(value: str) -> str:
    r"""Escape pipes and collapse line breaks inside a Markdown table cell."""
    value = _PIPE_ESCAPE_RE.sub(lambda match: match.group(1) * 2 + r"\|", value)
    return value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
