"""Optional token-count estimation for converted Markdown."""

from importlib import import_module


def estimate_token_count(markdown: str, encoding_name: str = "cl100k_base") -> int:
    """Estimate the number of tokens in Markdown using a tiktoken encoding."""
    try:
        tiktoken = import_module("tiktoken")
    except ImportError as exc:
        raise ImportError(
            "Token estimation requires the optional 'tokens' dependencies. "
            "Install them with: pip install 'markitdown[tokens]'"
        ) from exc

    return len(tiktoken.get_encoding(encoding_name).encode(markdown))
