"""Detect tool-call markup that a model wrote into its text instead of tool_calls."""
import re

_PATTERNS = [
    re.compile(r"<tool_call>\s*[\{\[<]"),
    re.compile(r"<function=[\w.\-]+>"),
    re.compile(r"\bto=functions\.\w+"),
    re.compile(r"<\|message\|>\s*[\{\[]"),
]


def leaks_tool_markup(content: str) -> bool:
    if not isinstance(content, str) or not content:
        return False
    return any(p.search(content) for p in _PATTERNS)
