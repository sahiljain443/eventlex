"""Pure event-shape analysis for ontology discovery — no I/O.

Given a bag of sampled raw events, compute the field statistics (paths,
types, coverage, sample values) and pick the event-shape discriminator —
the low-cardinality field whose values partition the asset into event types
(Okta's eventType, Auth0's data.type). Deterministic so the same samples
always produce the same profile, and unit-testable without a source.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

MAX_DISTINCT_TRACKED = 40
DISCRIMINATOR_MIN_COVERAGE = 0.7
DISCRIMINATOR_MAX_DISTINCT = 50
MAX_PROFILED_FIELDS = 120

_DISC_NAME_RE = re.compile(r"(?i)(event[_.]?type|event[_.]?name|\btype\b|action|activity|category|operation)")
_IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
# Values that can be event-type tokens (user.session.start, AssumeRole, scp,
# gd_auth_failed): word/dot/colon/dash/slash charset, no whitespace, not
# hostname / address / uuid / timestamp shaped. Used when a field's NAME does
# not announce itself as an event type — a field named `host` carrying EC2
# hostnames is exactly the kind of low-cardinality, fully-covered field that
# a naive heuristic can mistake for a discriminator.
_EVENT_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_HOSTISH_VALUE_RE = re.compile(
    r"^(ip-\d|\d{1,3}(\.\d{1,3}){3}$)|\.(internal|local|localdomain|com|net|org|io|co|dev|cloud|aws)$",
    re.IGNORECASE,
)
_UUIDISH_VALUE_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.IGNORECASE)
MIN_EVENT_TOKEN_VALUES = 3

# Splunk job results carry search-time metadata fields alongside the event
# body; they describe the search, not the event, so they must never become
# bindings or discriminators. Exposed publicly so adapters for other sources
# can extend or replace the prefix list via `meta_prefixes=`.
DEFAULT_META_PREFIXES = ("_", "splunk_server", "linecount", "punct", "timestartpos", "timeendpos")


def flatten(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Dotted-path flattening: dicts recurse, lists become `path[]` sampling
    the first element (shape, not exhaustive contents)."""
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}.{k}" if prefix else str(k)
            out.update(flatten(v, key))
    elif isinstance(obj, list):
        if obj:
            first = obj[0]
            if isinstance(first, dict | list):
                out.update(flatten(first, f"{prefix}[]"))
            else:
                out[f"{prefix}[]"] = first
    else:
        if prefix:
            out[prefix] = obj
    return out


def infer_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    s = str(value)
    if _IP_RE.match(s):
        return "ip"
    if _TS_RE.match(s):
        return "timestamp"
    return "string"


def field_stats(
    events: list[dict[str, Any]],
    ensure: tuple[str, ...] = (),
    *,
    meta_prefixes: tuple[str, ...] = DEFAULT_META_PREFIXES,
) -> dict[str, dict[str, Any]]:
    """Per-path stats across the sample: coverage ratio, dominant type,
    distinct values (capped — overflow just marks high cardinality).

    `ensure` paths bypass the MAX_PROFILED_FIELDS truncation — on field-rich
    events (some IdPs ship 200+ extracted paths at full coverage) the cap can
    otherwise silently drop the asset's KNOWN discriminator, defeating the
    known-binding-wins rule: a field with broader coverage can otherwise
    outrank the field a binding has already published.

    `meta_prefixes` excludes source-specific search-time metadata fields
    (see `DEFAULT_META_PREFIXES`); pass a different tuple for sources whose
    metadata fields use other prefixes."""
    total = len(events)
    if total == 0:
        return {}
    seen: dict[str, dict[str, Any]] = {}
    for event in events:
        for path, value in flatten(event).items():
            if value is None or value == "":
                continue
            if any(path.startswith(p) for p in meta_prefixes):
                continue
            st = seen.setdefault(path, {"present": 0, "types": Counter(), "values": set(), "overflow": False})
            st["present"] += 1
            st["types"][infer_type(value)] += 1
            if len(st["values"]) < MAX_DISTINCT_TRACKED:
                st["values"].add(str(value)[:256])
            else:
                st["overflow"] = True

    ranked = sorted(seen.items(), key=lambda kv: kv[1]["present"], reverse=True)
    kept = ranked[:MAX_PROFILED_FIELDS]
    kept_paths = {p for p, _ in kept}
    kept += [(p, seen[p]) for p in ensure if p in seen and p not in kept_paths]
    out: dict[str, dict[str, Any]] = {}
    for path, st in kept:
        out[path] = {
            "coverage": round(st["present"] / total, 4),
            "type": st["types"].most_common(1)[0][0],
            "distinct": len(st["values"]) if not st["overflow"] else f">{MAX_DISTINCT_TRACKED}",
            "values": sorted(st["values"]),
            "high_cardinality": st["overflow"],
        }
    return out


def values_look_like_event_types(values: list[str] | set[str]) -> bool:
    """True when a field's distinct values read as event-type tokens rather
    than hostnames, addresses, ids, timestamps or prose."""
    vals = [str(v) for v in values]
    if len(vals) < MIN_EVENT_TOKEN_VALUES:
        return False
    for v in vals:
        if not _EVENT_TOKEN_RE.match(v):
            return False
        if _HOSTISH_VALUE_RE.search(v) or _UUIDISH_VALUE_RE.match(v) or _TS_RE.match(v):
            return False
    return True


def pick_discriminator(stats: dict[str, dict[str, Any]], known: str | None = None) -> str | None:
    """The event-shape discriminator. A discriminator already published on
    the asset's bindings always wins (stability beats rediscovery); otherwise
    a deterministic heuristic over covered, string-typed, low-cardinality
    fields — but a candidate must EITHER be named like an event-type field OR
    carry values that look like event-type tokens. When neither holds the
    honest answer is None ("no event-type field identified"), not a guess —
    guessing can produce hostname-shaped "event types" on assets where a
    field like `host` looks structurally like a discriminator but its values
    are just hostnames."""
    if known and known in stats:
        return known
    best: tuple[float, str] | None = None
    for path, st in stats.items():
        if st["high_cardinality"] or st["type"] not in ("string",):
            continue
        distinct = st["distinct"] if isinstance(st["distinct"], int) else 999
        if not (2 <= distinct <= DISCRIMINATOR_MAX_DISTINCT):
            continue
        if st["coverage"] < DISCRIMINATOR_MIN_COVERAGE:
            continue
        name_ok = bool(_DISC_NAME_RE.search(path))
        values_ok = values_look_like_event_types(st.get("values") or [])
        if not (name_ok or values_ok):
            continue
        score = st["coverage"] * 10 - distinct * 0.05
        if name_ok:
            score += 10
        if best is None or score > best[0]:
            best = (score, path)
    return best[1] if best else (known or None)


def shape_of(event: dict[str, Any], disc_field: str) -> str | None:
    value = flatten(event).get(disc_field)
    return None if value is None else str(value)
