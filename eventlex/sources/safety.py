"""Charset gates for values that travel from sampled data back into a query.

Discriminator values, field paths and index names are DATA read from logs. Only values this tame
may be embedded into a query (quoted); everything else is skipped, so a hostile value planted in a
log line cannot smuggle query syntax back into the source it came from. Every adapter applies
these gates internally — callers never build query text.
"""

from __future__ import annotations

import re
from typing import Any

SAFE_VALUE_RE = re.compile(r"^[\w.\-:/@ ]{1,128}$")
VALID_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\[\]{}]*$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


def safe_query_value(value: Any) -> str | None:
    """The value as a string when it may be embedded (quoted) in a query, else None."""
    v = str(value)
    return v if SAFE_VALUE_RE.match(v) else None


def safe_field(path: Any) -> str | None:
    """A dotted / bracketed field path when it is syntactically a field reference, else None."""
    p = str(path or "")
    return p if VALID_FIELD_RE.match(p) else None


def safe_name(name: Any) -> str | None:
    """An index / service / scope name when it is a plain identifier, else None."""
    n = str(name or "")
    return n if SAFE_NAME_RE.match(n) else None
