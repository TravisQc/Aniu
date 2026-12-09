"""Conversions for numeric arguments received from model tool calls."""

from __future__ import annotations


def integer_argument(value: object) -> int | None:
    """Accept JSON numbers with an integer value."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None
