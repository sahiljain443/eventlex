"""Splunk adapter — REST job API on the management port.

Configuration (``from_env``):

- ``EVENTLEX_SPLUNK_HOST``          e.g. ``splunk.example.net``
- ``EVENTLEX_SPLUNK_TOKEN``         bearer token for the search API
- ``EVENTLEX_SPLUNK_PREVIOUS_TOKEN`` optional: tried when the current token is rejected (rotation)
- ``EVENTLEX_SPLUNK_PORT``          default 8089
- ``EVENTLEX_SPLUNK_VERIFY_TLS``    default true

Deployments that keep the token in a secret manager construct the adapter directly.
"""

from __future__ import annotations

import json
import os
from typing import Any

from eventlex.logging import get_logger
from eventlex.profiling import DEFAULT_META_PREFIXES
from eventlex.resolver.fragments import splunk_compared_values
from eventlex.sources.base import (
    CENSUS_WINDOW_H,
    QUERY_TIMEOUT_S,
    SAMPLE_WINDOW_H,
    STRATIFIED_BUCKETS,
    Asset,
    BaseAdapter,
    SourceConfigError,
    sample_method_label,
)
from eventlex.sources.safety import safe_field, safe_name, safe_query_value

log = get_logger(__name__)

MAX_CENSUS_INDEXES = 200
SPLUNK_META_PREFIXES = DEFAULT_META_PREFIXES + ("date_",)


def time_buckets(window_h: int = SAMPLE_WINDOW_H, buckets: int = STRATIFIED_BUCKETS) -> list[tuple[str, str]]:
    """(earliest, latest) relative-time pairs slicing the window into equal buckets, oldest first."""
    step = window_h / buckets
    out: list[tuple[str, str]] = []
    for i in range(buckets):
        start_h = window_h - i * step
        end_h = window_h - (i + 1) * step
        earliest = f"-{start_h:g}h"
        latest = "now" if end_h <= 0 else f"-{end_h:g}h"
        out.append((earliest, latest))
    return out


def merge_census_rows(index_names: list[str], tstats_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Union the index enumeration with the in-window detail: indexes tstats saw get real
    sourcetype/count rows; quiet indexes still appear as zero-count rows so the inventory is complete."""
    out = [
        {"index": r.get("index"), "sourcetype": r.get("sourcetype"), "count": int(r.get("count", 0))}
        for r in tstats_rows
        if r.get("index")
    ]
    detailed = {r["index"] for r in out}
    out += [{"index": name, "sourcetype": None, "count": 0} for name in index_names if name not in detailed]
    return out


def rows_to_events(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge each row's JSON body under its extracted fields."""
    events: list[dict[str, Any]] = []
    for row in rows:
        parsed = dict(row)
        raw_text = row.get("_raw")
        if isinstance(raw_text, str):
            try:
                body = json.loads(raw_text)
                if isinstance(body, dict):
                    parsed = {**body, **row}
            except (ValueError, TypeError):
                pass
        parsed.pop("_raw", None)
        events.append(parsed)
    return events


class SplunkAdapter(BaseAdapter):
    key = "splunk"
    default_family_key = "sourcetype"
    meta_prefixes = SPLUNK_META_PREFIXES

    def __init__(
        self,
        host: str,
        token: str,
        *,
        previous_token: str | None = None,
        port: int = 8089,
        verify_tls: bool = True,
        timeout_s: float = QUERY_TIMEOUT_S,
        max_census_indexes: int = MAX_CENSUS_INDEXES,
    ):
        if not host or not token:
            raise SourceConfigError("Splunk adapter needs a host and a token")
        self.base = f"https://{host}:{port}"
        self._tokens = [t for t in (token, previous_token) if t]
        self.verify_tls = verify_tls
        self.timeout_s = timeout_s
        self.max_census_indexes = max_census_indexes

    @classmethod
    def from_env(cls) -> SplunkAdapter:
        host = os.environ.get("EVENTLEX_SPLUNK_HOST")
        token = os.environ.get("EVENTLEX_SPLUNK_TOKEN")
        if not host or not token:
            raise SourceConfigError("Splunk is not configured (EVENTLEX_SPLUNK_HOST / EVENTLEX_SPLUNK_TOKEN)")
        return cls(
            host,
            token,
            previous_token=os.environ.get("EVENTLEX_SPLUNK_PREVIOUS_TOKEN") or None,
            port=int(os.environ.get("EVENTLEX_SPLUNK_PORT", "8089")),
            verify_tls=os.environ.get("EVENTLEX_SPLUNK_VERIFY_TLS", "true").lower()
            not in ("0", "false", "no"),
        )

    # ── transport ───────────────────────────────────────────────────────────
    def search(self, spl: str, count: int) -> list[dict[str, Any]]:
        """Blocking job-API search: submit, then read results."""
        import httpx

        last_error: Exception | None = None
        for token in self._tokens:
            headers = {"Authorization": f"Bearer {token}"}
            try:
                with httpx.Client(verify=self.verify_tls, timeout=self.timeout_s) as client:
                    create = client.post(
                        f"{self.base}/services/search/jobs",
                        headers=headers,
                        data={"search": spl, "output_mode": "json", "exec_mode": "blocking"},
                    )
                    if create.status_code == 401 and len(self._tokens) > 1:
                        last_error = httpx.HTTPStatusError("401", request=create.request, response=create)
                        continue
                    create.raise_for_status()
                    sid = create.json()["sid"]
                    results = client.get(
                        f"{self.base}/services/search/jobs/{sid}/results",
                        headers=headers,
                        params={"output_mode": "json", "count": count},
                    )
                    results.raise_for_status()
                    return results.json().get("results") or []
            except httpx.HTTPStatusError as e:
                if e.response is not None and e.response.status_code == 401 and len(self._tokens) > 1:
                    last_error = e
                    continue
                raise
        assert last_error is not None
        raise last_error

    # ── expressions ─────────────────────────────────────────────────────────
    def shape_expr(self, field: str, value: str) -> str | None:
        f = safe_field(field)
        v = safe_query_value(value)
        if not f or v is None:
            return None
        return f'"{f}"="{v}"'

    def exists_expr(self, path: str) -> str | None:
        """Presence filter for a (possibly nested / array) JSON path as the auto-extracted field
        name. Array markers fold away: the profiler records ``target[].id``; presence is the same."""
        safe = safe_query_value(path.replace("[]", ""))
        return f'"{safe}"=*' if safe else None

    def compared_values(self, fragment: str, field: str) -> list[str]:
        return sorted(splunk_compared_values(fragment, field))

    # ── inventory + sampling ────────────────────────────────────────────────
    def census(self, window_h: int = CENSUS_WINDOW_H) -> list[Asset]:
        """index / sourcetype / count over the window — metadata-tier cost, no event bodies.

        Two steps because some Splunk Cloud stacks reject ``index=*`` in tstats: eventcount (which
        accepts the wildcard) enumerates the visible indexes, then one tstats with an EXPLICIT
        index list pulls volume by sourcetype. Names are regex-gated before being embedded."""
        idx_rows = self.search(
            "| eventcount summarize=false index=* | stats sum(count) as count by index",
            count=self.max_census_indexes + 100,
        )
        names = [r["index"] for r in idx_rows if r.get("index") and safe_name(r["index"])][
            : self.max_census_indexes
        ]
        skipped = len(idx_rows) - len(names)
        if skipped > 0:
            log.warning("census skipped unsafe/overflow index names", extra={"skipped": skipped})
        tstats_rows: list[dict[str, Any]] = []
        if names:
            tstats_rows = self.search(
                f"| tstats count where index IN ({', '.join(names)}) earliest=-{window_h}h by index, sourcetype",
                count=4000,
            )
        by_index: dict[str, dict[str, Any]] = {}
        for row in merge_census_rows(names, tstats_rows):
            entry = by_index.setdefault(row["index"], {"count": 0, "families": {}})
            entry["count"] += row["count"]
            if row["sourcetype"]:
                entry["families"][row["sourcetype"]] = (
                    entry["families"].get(row["sourcetype"], 0) + row["count"]
                )
        return [
            Asset(
                asset_id=f"{self.key}:{name}",
                source=self.key,
                scope=name,
                selector=f"index={name}",
                family_key=self.default_family_key,
                count=entry["count"],
                extra={"families": entry["families"]},
            )
            for name, entry in by_index.items()
        ]

    def _base_search(self, asset: Asset, expr: str, earliest: str, latest: str) -> str:
        return f"search earliest={earliest} latest={latest} {asset.selector or ''} {expr}".strip()

    def sample(
        self, asset: Asset, expr: str, limit: int, *, window_h: int = SAMPLE_WINDOW_H
    ) -> list[dict[str, Any]]:
        spl = f"{self._base_search(asset, expr, f'-{window_h}h', 'now')} | head {limit}"
        return rows_to_events(self.search(spl, count=limit))

    def sample_stratified(
        self,
        asset: Asset,
        expr: str,
        per_bucket: int,
        *,
        buckets: int = STRATIFIED_BUCKETS,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> tuple[list[dict[str, Any]], str]:
        events: list[dict[str, Any]] = []
        for earliest, latest in time_buckets(window_h, buckets):
            spl = f"{self._base_search(asset, expr, earliest, latest)} | head {per_bucket}"
            try:
                events.extend(rows_to_events(self.search(spl, count=per_bucket)))
            except Exception as e:  # noqa: BLE001 — per-bucket best-effort
                log.warning(
                    "stratified splunk bucket failed",
                    extra={"bucket": f"{earliest}..{latest}", "error": f"{type(e).__name__}: {e}"},
                )
        return events, sample_method_label(buckets, per_bucket)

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
        f = safe_field(field)
        if not f:
            return None
        rows = self.search(
            f"{self._base_search(asset, family_expr or '', f'-{window_h}h', 'now')} "
            f'| stats count by "{f}" | sort -count | head {limit}',
            count=limit,
        )
        return [(r.get(f, ""), int(r.get("count", 0))) for r in rows if r.get(f)]

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        try:
            rows = self.search(
                f"{self._base_search(asset, expr, f'-{hours}h', 'now')} | stats count", count=1
            )
            return int(rows[0].get("count", 0)) if rows else 0
        except Exception as e:  # noqa: BLE001 — best-effort probe
            log.warning("splunk count probe failed", extra={"error": f"{type(e).__name__}: {e}"})
            return None

    def value_counts(self, asset: Asset, field: str, values: list[str], hours: int) -> dict[str, int]:
        """Filter FIRST on the literal values (an indexed keyword match), then aggregate — a bare
        ``stats count by`` over a high-volume index times out and reports a false zero."""
        f = safe_field(field)
        safe = [v for v in (safe_query_value(x) for x in values) if v]
        if not f or not safe:
            return {}
        in_list = ", ".join(f'"{v}"' for v in safe)
        try:
            rows = self.search(
                f"{self._base_search(asset, '', f'-{hours}h', 'now')} "
                f'"{f}" IN ({in_list}) | stats count by "{f}"',
                count=len(safe) + 10,
            )
        except Exception as e:  # noqa: BLE001 — best-effort probe
            log.warning(
                "splunk value-count probe failed", extra={"error": f"{type(e).__name__}: {e}", "field": f}
            )
            return {}
        out: dict[str, int] = {}
        for r in rows:
            key = r.get(f)
            if key:
                out[str(key)] = int(r.get("count", 0) or 0)
        return out

    def field_presence(
        self,
        asset: Asset,
        family_expr: str | None,
        paths: list[str],
        sample: int,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> dict[str, float]:
        """Per-path coverage over one bounded sample, measured server-side, inside the family
        (the denominator that makes the number honest)."""
        safe_paths = [p for p in paths if safe_field(p)]
        if not safe_paths:
            return {}
        evals = ", ".join(f"p{i}=if(isnotnull('{p}'), 1, 0)" for i, p in enumerate(safe_paths))
        sums = ", ".join(f"sum(p{i}) as p{i}" for i in range(len(safe_paths)))
        try:
            rows = self.search(
                f"{self._base_search(asset, family_expr or '', f'-{window_h}h', 'now')} "
                f"| head {sample} | eval {evals} | stats count as n, {sums}",
                count=1,
            )
        except Exception as e:  # noqa: BLE001 — best-effort probe
            log.warning("splunk field-presence probe failed", extra={"error": f"{type(e).__name__}: {e}"})
            return {}
        if not rows:
            return {}
        n = int(rows[0].get("n", 0) or 0)
        if n == 0:
            return {}
        out: dict[str, float] = {}
        for i, p in enumerate(safe_paths):
            raw = rows[0].get(f"p{i}")
            if raw not in (None, ""):
                out[p] = round(int(float(raw)) / n, 4)
        return out
