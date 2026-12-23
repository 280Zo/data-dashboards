"""Neutral setting names with the old ones as fallbacks (template P6): an install that still sets
an old name keeps working, and one that sets the new name gets it."""

import os


def env(new: str, old: str | None = None, default: str = "") -> str:
    """The new name if set and non-empty, else the old name if set and non-empty, else default."""
    value = os.environ.get(new, "")
    if value:
        return value
    if old:
        value = os.environ.get(old, "")
        if value:
            return value
    return default
