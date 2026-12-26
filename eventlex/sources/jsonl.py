"""Local JSONL / NDJSON file adapter — evaluate eventlex on your own log exports with zero SIEM.

Point ``EVENTLEX_JSONL_DIR`` at a directory containing newline-delimited JSON files (``.jsonl``,
``.ndjson``, ``.jsonl.gz``, ``.ndjson.gz``):

- Each top-level file becomes a scope (``idp_okta.jsonl`` → ``jsonl:idp_okta``).
- Each subdirectory containing JSONL files also becomes a scope (``cloudtrail/*.jsonl.gz`` →
  ``jsonl:cloudtrail``).

Configuration (``from_env``):

- ``EVENTLEX_JSONL_DIR``             directory containing log files (required)
- ``EVENTLEX_JSONL_IGNORE_WINDOW``   default ``true`` — static sample exports often have timestamps
                                     weeks in the past; set ``false`` for live rolling log files
- ``EVENTLEX_JSONL_MAX_EVENTS``      per-scope read cap (default ``50000``) to keep memory bounded
- ``EVENTLEX_JSONL_FAMILY_KEY``      optional field splitting a scope into record families

Expressions are JSON documents (``{"eq": [field, value]}``, ``{"exists": path}``, ``{"and": [...]}``,
``{"or": [...]}``), identical to :class:`eventlex.sources.postgres_json.PostgresJsonAdapter`.
"""

from __future__ import annotations

import gzip
import json
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from eventlex.normalize.jsonpath import resolve_jsonpath
from eventlex.sources.base import (
    CENSUS_WINDOW_H,
    SAMPLE_WINDOW_H,
    STRATIFIED_BUCKETS,
    Asset,
    BaseAdapter,
    SourceConfigError,
    sample_method_label,
)
from eventlex.sources.safety import safe_field, safe_name, safe_query_value

DEFAULT_MAX_EVENTS = 50_000
_SUFFIXES = (".jsonl.gz", ".ndjson.gz", ".jsonl", ".ndjson")
_TIME_FIELDS = (
    "@timestamp",
    "timestamp",
    "eventTime",
    "published",
    "event_time",
    "time",
    "date",
    "data.date",
    "created_at",
)


def _scope_from_filename(name: str) -> str | None:
    lower = name.lower()
    for suf in _SUFFIXES:
        if lower.endswith(suf):
            stem = name[: -len(suf)]
            return safe_name(stem)
    return None


def _is_jsonl_file(path: Path) -> bool:
    if not path.is_file():
        return False
    lower = path.name.lower()
    return any(lower.endswith(suf) for suf in _SUFFIXES)


def _parse_timestamp(raw: Any) -> datetime | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        val = float(raw)
        if val > 1e12:  # epoch milliseconds
            val /= 1000.0
        try:
            return datetime.fromtimestamp(val, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _event_time(ev: dict[str, Any]) -> datetime | None:
    for path in _TIME_FIELDS:
        val = resolve_jsonpath(ev, path)
        dt = _parse_timestamp(val)
        if dt is not None:
            return dt
    return None


def _matches_node(ev: dict[str, Any], node: dict[str, Any], family_key: str | None) -> bool:
    if "and" in node:
        return all(_matches_node(ev, child, family_key) for child in node["and"])
    if "or" in node:
        return any(_matches_node(ev, child, family_key) for child in node["or"])
    if "eq" in node:
        field, expected = node["eq"]
        val = resolve_jsonpath(ev, field)
        if isinstance(val, list):
            return any(str(item) == str(expected) for item in val)
        return val is not None and str(val) == str(expected)
    if "exists" in node:
        val = resolve_jsonpath(ev, node["exists"])
        if isinstance(val, list):
            return len(val) > 0
        return val is not None
    if "family" in node:
        if not family_key:
            return True
        val = resolve_jsonpath(ev, family_key)
        return val is not None and str(val) == str(node["family"])
    return False


class JsonlAdapter(BaseAdapter):
    key = "jsonl"
    default_family_key: str | None = None
    meta_prefixes = ()

    def __init__(
        self,
        directory: str | Path,
        *,
        ignore_window: bool = True,
        max_events: int = DEFAULT_MAX_EVENTS,
        family_key: str | None = None,
    ):
        root = Path(directory).expanduser()
        if not root.is_dir():
            raise SourceConfigError(f"JSONL directory does not exist: {root}")
        self.directory = root
        self.ignore_window = ignore_window
        self.max_events = max(1, int(max_events))
        self.default_family_key = family_key

    @classmethod
    def from_env(cls) -> JsonlAdapter:
        raw_dir = os.environ.get("EVENTLEX_JSONL_DIR")
        if not raw_dir:
            raise SourceConfigError("JSONL adapter is not configured (set EVENTLEX_JSONL_DIR)")
        ignore_window = os.environ.get("EVENTLEX_JSONL_IGNORE_WINDOW", "true").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )
        try:
            max_events = int(os.environ.get("EVENTLEX_JSONL_MAX_EVENTS", str(DEFAULT_MAX_EVENTS)))
        except ValueError:
            max_events = DEFAULT_MAX_EVENTS
        family_key = (os.environ.get("EVENTLEX_JSONL_FAMILY_KEY") or "").strip() or None
        return cls(raw_dir, ignore_window=ignore_window, max_events=max_events, family_key=family_key)

    # ── expressions (JSON documents) ────────────────────────────────────────
    def shape_expr(self, field: str, value: str) -> str | None:
        if safe_field(field) is None or safe_query_value(value) is None:
            return None
        return json.dumps({"eq": [field, str(value)]})

    def exists_expr(self, path: str) -> str | None:
        if safe_field(path) is None:
            return None
        return json.dumps({"exists": path})

    def family_expr(self, family: str | None) -> str | None:
        if family is None:
            return None
        return json.dumps({"family": str(family)})

    def and_expr(self, *exprs: str | None) -> str:
        parts = [json.loads(e) for e in exprs if e]
        if not parts:
            return ""
        return json.dumps({"and": parts}) if len(parts) > 1 else json.dumps(parts[0])

    def or_expr(self, *exprs: str | None) -> str:
        parts = [json.loads(e) for e in exprs if e]
        if not parts:
            return ""
        return json.dumps({"or": parts}) if len(parts) > 1 else json.dumps(parts[0])

    def compared_values(self, fragment: str, field: str) -> list[str]:
        from eventlex.resolver.fragments import postgres_json_compared_values

        return sorted(postgres_json_compared_values(fragment, field))

    # ── file reading ────────────────────────────────────────────────────────
    def _discover_scopes(self) -> dict[str, list[Path]]:
        scopes: dict[str, list[Path]] = {}
        for entry in sorted(self.directory.iterdir()):
            if _is_jsonl_file(entry):
                scope = _scope_from_filename(entry.name)
                if scope:
                    scopes.setdefault(scope, []).append(entry)
            elif entry.is_dir():
                scope = safe_name(entry.name)
                if not scope:
                    continue
                files = sorted(p for p in entry.iterdir() if _is_jsonl_file(p))
                if files:
                    scopes.setdefault(scope, []).extend(files)
        return scopes

    def _files_for(self, asset: Asset) -> list[Path]:
        target = asset.selector or asset.scope
        scopes = self._discover_scopes()
        if target in scopes:
            return scopes[target]
        direct = self.directory / target
        if direct.is_file() and _is_jsonl_file(direct):
            return [direct]
        return []

    def _load_events(self, asset: Asset, *, window_h: int | None = None) -> list[dict[str, Any]]:
        files = self._files_for(asset)
        if not files:
            return []
        cutoff = None
        if window_h is not None and not self.ignore_window:
            cutoff = datetime.now(UTC) - timedelta(hours=int(window_h))

        out: list[dict[str, Any]] = []
        for path in files:
            opener = gzip.open if path.name.lower().endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if cutoff is not None:
                        ts = _event_time(obj)
                        if ts is not None and ts < cutoff:
                            continue
                    out.append(obj)
                    if len(out) >= self.max_events:
                        return out
        return out

    def _filter(self, events: list[dict[str, Any]], expr: str | None, asset: Asset) -> list[dict[str, Any]]:
        if not expr:
            return events
        try:
            node = json.loads(expr)
        except ValueError:
            return []
        fkey = asset.family_key or self.default_family_key
        return [ev for ev in events if _matches_node(ev, node, fkey)]

    # ── inventory + sampling ────────────────────────────────────────────────
    def census(self, window_h: int = CENSUS_WINDOW_H) -> list[Asset]:
        out: list[Asset] = []
        for scope, files in self._discover_scopes().items():
            asset = Asset(
                asset_id=f"{self.key}:{scope}",
                source=self.key,
                scope=scope,
                selector=scope,
                family_key=self.default_family_key,
            )
            events = self._load_events(asset, window_h=window_h)
            families: Counter[str] = Counter()
            if self.default_family_key:
                for ev in events:
                    val = resolve_jsonpath(ev, self.default_family_key)
                    if val is not None:
                        families[str(val)] += 1
            out.append(
                Asset(
                    asset_id=asset.asset_id,
                    source=self.key,
                    scope=scope,
                    selector=scope,
                    family_key=self.default_family_key if families else None,
                    count=len(events),
                    extra={"files": [p.name for p in files], "families": dict(families)},
                )
            )
        return out

    def sample(
        self, asset: Asset, expr: str, limit: int, *, window_h: int = SAMPLE_WINDOW_H
    ) -> list[dict[str, Any]]:
        matched = self._filter(self._load_events(asset, window_h=window_h), expr, asset)
        return matched[-int(limit) :][::-1] if limit > 0 else []

    def sample_stratified(
        self,
        asset: Asset,
        expr: str,
        per_bucket: int,
        *,
        buckets: int = STRATIFIED_BUCKETS,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> tuple[list[dict[str, Any]], str]:
        matched = self._filter(self._load_events(asset, window_h=window_h), expr, asset)
        if not matched or per_bucket <= 0 or buckets <= 0:
            return [], sample_method_label(buckets, per_bucket)
        # Slice evenly across the ordered stream (stratified by file/time position).
        n = len(matched)
        chosen: list[dict[str, Any]] = []
        for i in range(buckets):
            lo = (i * n) // buckets
            hi = ((i + 1) * n) // buckets
            if hi > lo:
                chosen.extend(matched[lo:hi][:per_bucket])
        return chosen, sample_method_label(buckets, per_bucket)

    # ── probes ──────────────────────────────────────────────────────────────
    def shape_counts(
        self,
        asset: Asset,
        family_expr: str | None,
        field: str,
        limit: int = 20,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> list[tuple[str, int]] | None:
        if safe_field(field) is None:
            return None
        matched = self._filter(self._load_events(asset, window_h=window_h), family_expr, asset)
        counts: Counter[str] = Counter()
        for ev in matched:
            val = resolve_jsonpath(ev, field)
            if val is not None and not isinstance(val, dict | list):
                counts[str(val)] += 1
        return counts.most_common(int(limit))

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        try:
            return len(self._filter(self._load_events(asset, window_h=hours), expr, asset))
        except Exception:  # noqa: BLE001 — best-effort probe
            return None

    def value_counts(self, asset: Asset, field: str, values: list[str], hours: int) -> dict[str, int]:
        if safe_field(field) is None:
            return {}
        wanted = {v for v in (safe_query_value(x) for x in values) if v}
        if not wanted:
            return {}
        counts: Counter[str] = Counter()
        for ev in self._load_events(asset, window_h=hours):
            val = resolve_jsonpath(ev, field)
            if isinstance(val, list):
                for item in val:
                    s = str(item)
                    if s in wanted:
                        counts[s] += 1
            elif val is not None:
                s = str(val)
                if s in wanted:
                    counts[s] += 1
        return dict(counts)

    def field_presence(
        self,
        asset: Asset,
        family_expr: str | None,
        paths: list[str],
        sample: int,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> dict[str, float]:
        valid = [p for p in paths if safe_field(p)]
        if not valid:
            return {}
        matched = self._filter(self._load_events(asset, window_h=window_h), family_expr, asset)
        if sample > 0:
            matched = matched[-int(sample) :]
        if not matched:
            return {}
        n = len(matched)
        out: dict[str, float] = {}
        for p in valid:
            present = sum(
                1
                for ev in matched
                if (val := resolve_jsonpath(ev, p)) is not None
                and (not isinstance(val, list) or len(val) > 0)
            )
            out[p] = round(present / n, 4)
        return out
