"""A tiny JSON-path resolver for raw event dicts.

Supports dotted paths (``a.b.c``) and one level of array traversal per segment (``a[].c`` — resolve
``c`` on every element of the array at ``a``, returning a list). No wildcards, no filters, no
external dependency: raw events are already parsed JSON/dicts by the time anything in eventlex
looks at them, and every mapping file (:mod:`eventlex.normalize.mappings`) and published field
binding stores paths in this syntax.
"""

from __future__ import annotations

from typing import Any


def resolve_jsonpath(obj: dict[str, Any], path: str) -> Any:
    """Resolve a dotted path within a nested dict.

    ``a.b.c`` walks plain nesting. ``a[].c`` treats ``a`` as a list and resolves the remainder of
    the path against each element, returning a list (elements that are not dicts are skipped).
    Returns ``None`` whenever the path cannot be followed to the end.
    """
    if not path:
        return None
    cur: Any = obj
    parts = path.split(".")
    for i, part in enumerate(parts):
        if part.endswith("[]"):
            key = part[:-2]
            if not isinstance(cur, dict) or key not in cur:
                return None
            arr = cur[key]
            if not isinstance(arr, list):
                return None
            remaining = ".".join(parts[i + 1 :])
            if not remaining:
                return arr
            return [resolve_jsonpath(e, remaining) for e in arr if isinstance(e, dict)]
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
        if cur is None:
            return None
    return cur


def resolve_first(obj: dict[str, Any], paths: Any) -> Any:
    """``resolve_jsonpath`` over a single path or an ordered list of candidate paths; the first
    non-empty value wins. Used wherever a canonical field may live at different raw paths on
    different assets of the same kind (a floor mapping's candidate-path lists, in particular)."""
    if isinstance(paths, str):
        return resolve_jsonpath(obj, paths)
    for path in paths or []:
        if not isinstance(path, str):
            continue
        val = resolve_jsonpath(obj, path)
        if val not in (None, "", [], {}):
            return val
    return None
