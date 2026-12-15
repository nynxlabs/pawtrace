"""YAML reads with libyaml's C parser when PyYAML has it (the same safe types, several times faster), else the pure-Python one.

The web views read every spec and panel on each request, so the parser's speed is most of their cost.
"""
from __future__ import annotations

from typing import Any

import yaml

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def safe_load(text: str) -> Any:
    """``yaml.safe_load``, faster."""
    return yaml.load(text, Loader=_LOADER)  # noqa: S506 - a safe loader
