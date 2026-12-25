"""Small helpers shared by desktop pages and widgets."""
from __future__ import annotations


def field(obj, name, default=""):
    """Read ``name`` from a mapping or attribute object, normalizing None."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        value = obj.get(name, default)
    else:
        value = getattr(obj, name, default)
    return default if value is None else value


def format_size(size):
    """Format a byte count as B / KB / MB, returning ``--`` for bad input."""
    try:
        number = float(size)
    except (TypeError, ValueError):
        return "--"
    if number >= 1024 * 1024:
        return "{:.1f} MB".format(number / (1024 ** 2))
    if number >= 1024:
        return "{:.1f} KB".format(number / 1024.0)
    return "{:.0f} B".format(number)


def format_int(value):
    """Format an integer count, returning ``--`` for missing/bool values."""
    if value is None or isinstance(value, bool):
        return "--"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "--"
