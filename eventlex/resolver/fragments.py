"""Parsers that read the literals a consumer's query compares a field against.

Used by the advisory checks and the bindings-used snapshot. Adapters may return their own parser
result from ``BaseAdapter.compared_values``; these are the built-ins for the common query languages
and a generic fallback. Glob values (``*`` / ``?``) are dropped — they cannot be checked.
"""

from __future__ import annotations

import re


def splunk_compared_values(fragment: str, field: str) -> set[str]:
    """``field=v``, ``field="v"``, ``field IN (a, b)``."""
    values: set[str] = set()
    esc = re.escape(field)
    for m in re.finditer(rf'(?<![\w.]){esc}\s*=\s*("([^"]*)"|\'([^\']*)\'|([^\s()"]+))', fragment):
        values.add(m.group(2) or m.group(3) or m.group(4) or "")
    for m in re.finditer(rf"(?<![\w.]){esc}\s+IN\s*\(([^)]*)\)", fragment, re.IGNORECASE):
        for tok in m.group(1).split(","):
            values.add(tok.strip().strip("\"'"))
    return {v for v in values if v and "*" not in v and "?" not in v}


def datadog_compared_values(fragment: str, field: str) -> set[str]:
    """``@f:v``, ``@f:"v"``, ``@f:(a OR b)``; the ``@`` prefix is optional."""
    values: set[str] = set()
    esc = re.escape(field)
    for m in re.finditer(rf'@?{esc}\s*:\s*(\(([^)]*)\)|"([^"]*)"|([^\s()]+))', fragment):
        if m.group(2) is not None:
            for tok in re.split(r"\bOR\b", m.group(2), flags=re.IGNORECASE):
                values.add(tok.strip().strip("\"'"))
        else:
            values.add(m.group(3) or m.group(4) or "")
    return {v for v in values if v and "*" not in v and "?" not in v}


def generic_compared_values(fragment: str, field: str) -> set[str]:
    """Union of the two dialects — for sources without a registered parser."""
    return splunk_compared_values(fragment, field) | datadog_compared_values(fragment, field)


def sql_compared_literals(sql: str, column: str) -> set[str]:
    """String literals SQL compares ``<alias>.<column>`` (or bare ``<column>``) against via
    ``=``, ``!=``, ``<>`` or ``IN (...)``."""
    values: set[str] = set()
    esc = re.escape(column)
    for m in re.finditer(rf"(?:\b\w+\.)?\b{esc}\b\s*(?:=|!=|<>)\s*'([^']*)'", sql, re.IGNORECASE):
        values.add(m.group(1))
    for m in re.finditer(rf"(?:\b\w+\.)?\b{esc}\b\s+(?:NOT\s+)?IN\s*\(([^)]*)\)", sql, re.IGNORECASE):
        for tok in m.group(1).split(","):
            tok = tok.strip()
            if tok.startswith("'") and tok.endswith("'"):
                values.add(tok[1:-1])
    return {v for v in values if v}


BUILTIN_PARSERS = {"splunk": splunk_compared_values, "datadog": datadog_compared_values}


def compared_values(source: str, fragment: str, field: str) -> set[str]:
    """Registered adapter's opinion first, then the built-in dialect parser, then the generic one."""
    try:
        from eventlex.sources import get_adapter

        adapter = get_adapter(source)
        got = adapter.compared_values(fragment, field)
        if got:
            return set(got)
    except Exception:  # noqa: BLE001, S110 — no adapter registered for this source; use the built-ins
        pass
    parser = BUILTIN_PARSERS.get(source, generic_compared_values)
    return parser(fragment, field)
