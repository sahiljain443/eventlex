"""Parsers that read the literals a consumer's query compares a field against.

Used by the advisory checks and the bindings-used snapshot. Adapters may return their own parser
result from ``BaseAdapter.compared_values``; these are the built-ins for the common query languages
and a generic fallback. Glob values (``*`` / ``?``) are dropped — they cannot be checked.
"""

from __future__ import annotations

import json
import re
from typing import Any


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


def _walk_pgjson_node(node: Any, field: str, out: set[str]) -> None:
    if isinstance(node, dict):
        if "eq" in node and isinstance(node["eq"], list) and len(node["eq"]) == 2:
            f, v = node["eq"]
            if f == field and isinstance(v, str) and v and "*" not in v and "?" not in v:
                out.add(v)
        for key in ("and", "or"):
            if isinstance(node.get(key), list):
                for child in node[key]:
                    _walk_pgjson_node(child, field, out)


def postgres_json_compared_values(fragment: str, field: str) -> set[str]:
    """Extract values compared against ``field`` from ``PostgresJsonAdapter`` JSON expression
    documents (``{"eq": [field, value]}``, ``{"and": [...]}``, ``{"or": [...]}``)."""
    values: set[str] = set()
    text = (fragment or "").strip()
    if not text:
        return values
    try:
        _walk_pgjson_node(json.loads(text), field, values)
        return values
    except ValueError:
        pass
    # Fallback for callers that concatenated JSON expression objects inside a compound string.
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            _walk_pgjson_node(obj, field, values)
            idx = end
        except ValueError:
            idx = brace + 1
    return values


def es_compared_values(fragment: str, field: str) -> set[str]:
    """KQL / Lucene query_string: ``field:v``, ``field:"v"``, ``field:(a OR b)``."""
    values: set[str] = set()
    esc = re.escape(field)
    for m in re.finditer(rf'(?<![\w.]){esc}\s*:\s*(\(([^)]*)\)|"([^"]*)"|([^\s()]+))', fragment):
        if m.group(2) is not None:
            for tok in re.split(r"\bOR\b", m.group(2), flags=re.IGNORECASE):
                values.add(tok.strip().strip("\"'"))
        else:
            values.add(m.group(3) or m.group(4) or "")
    return {v for v in values if v and "*" not in v and "?" not in v}


def generic_compared_values(fragment: str, field: str) -> set[str]:
    """Union of the built-in dialects — for sources without a registered parser."""
    return (
        splunk_compared_values(fragment, field)
        | datadog_compared_values(fragment, field)
        | es_compared_values(fragment, field)
        | postgres_json_compared_values(fragment, field)
    )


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


BUILTIN_PARSERS = {
    "splunk": splunk_compared_values,
    "datadog": datadog_compared_values,
    "elasticsearch": es_compared_values,
    "opensearch": es_compared_values,
    "postgres_json": postgres_json_compared_values,
    "jsonl": postgres_json_compared_values,
}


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
