"""Datadog Logs adapter — Logs Search and Logs Analytics (aggregate) APIs.

Configuration (``from_env``):

- ``EVENTLEX_DATADOG_SITE``     e.g. ``datadoghq.com``, ``datadoghq.eu``
- ``EVENTLEX_DATADOG_API_KEY``
- ``EVENTLEX_DATADOG_APP_KEY``

Path semantics: sampled events are the search API items, so profiled paths look like
``attributes.attributes.<custom attribute>``. The query language addresses custom attributes with
``@``, so expressions strip that envelope. Paths outside the envelope are not probe-able and yield
None (the caller records the probe as inconclusive).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

from eventlex.logging import get_logger
from eventlex.resolver.fragments import datadog_compared_values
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
from eventlex.sources.safety import safe_field, safe_query_value

log = get_logger(__name__)

ENVELOPE = "attributes.attributes."
MAX_PRESENCE_PATHS = 25


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def window(hours: int) -> tuple[str, str]:
    now = datetime.now(UTC)
    return _iso(now - timedelta(hours=hours)), _iso(now)


def time_buckets(window_h: int = SAMPLE_WINDOW_H, buckets: int = STRATIFIED_BUCKETS) -> list[tuple[str, str]]:
    """Absolute ISO (from, to) pairs slicing the window, oldest first."""
    now = datetime.now(UTC)
    step = timedelta(hours=window_h / buckets)
    start = now - timedelta(hours=window_h)
    out = []
    for i in range(buckets):
        a = start + step * i
        b = now if i == buckets - 1 else start + step * (i + 1)
        out.append((_iso(a), _iso(b)))
    return out


def strip_envelope(path: str) -> str | None:
    if not path.startswith(ENVELOPE):
        return None
    return path[len(ENVELOPE) :]


class DatadogAdapter(BaseAdapter):
    key = "datadog"
    default_family_key = None
    meta_prefixes = ("attributes.timestamp", "attributes.status", "attributes.tags", "type", "id")

    def __init__(self, site: str, api_key: str, app_key: str, *, timeout_s: float = QUERY_TIMEOUT_S):
        if not site or not api_key or not app_key:
            raise SourceConfigError("Datadog adapter needs a site, an API key and an application key")
        self.base = f"https://api.{site}"
        self.headers = {
            "DD-API-KEY": api_key,
            "DD-APPLICATION-KEY": app_key,
            "Content-Type": "application/json",
        }
        self.timeout_s = timeout_s

    @classmethod
    def from_env(cls) -> DatadogAdapter:
        site = os.environ.get("EVENTLEX_DATADOG_SITE")
        api_key = os.environ.get("EVENTLEX_DATADOG_API_KEY")
        app_key = os.environ.get("EVENTLEX_DATADOG_APP_KEY")
        if not site or not api_key or not app_key:
            raise SourceConfigError(
                "Datadog is not configured (EVENTLEX_DATADOG_SITE / EVENTLEX_DATADOG_API_KEY / EVENTLEX_DATADOG_APP_KEY)"
            )
        return cls(site, api_key, app_key)

    # ── transport ───────────────────────────────────────────────────────────
    def aggregate(self, payload: dict[str, Any]) -> dict[str, Any]:
        import httpx

        with httpx.Client(verify=True, timeout=self.timeout_s) as client:
            r = client.post(
                f"{self.base}/api/v2/logs/analytics/aggregate", headers=self.headers, json=payload
            )
            r.raise_for_status()
            return r.json()

    def search(self, query: str, limit: int, frm: str, to: str) -> list[dict[str, Any]]:
        import httpx

        payload = {
            "filter": {"query": query, "from": frm, "to": to},
            "page": {"limit": min(limit, 1000)},
            "sort": "-timestamp",
        }
        with httpx.Client(verify=True, timeout=self.timeout_s) as client:
            r = client.post(f"{self.base}/api/v2/logs/events/search", headers=self.headers, json=payload)
            r.raise_for_status()
            items = r.json().get("data") or []
        # Keep the full item shape so profiled paths match what a consumer's query would address.
        return [item for item in items if isinstance(item, dict)]

    def _query(self, asset: Asset, expr: str | None) -> str:
        return f"{asset.selector or ''} {expr or ''}".strip() or "*"

    # ── expressions ─────────────────────────────────────────────────────────
    def shape_expr(self, field: str, value: str) -> str | None:
        attr = strip_envelope(field)
        v = safe_query_value(value)
        if attr is None or "[]" in attr or v is None or not safe_field(attr):
            return None
        return f'@{attr}:"{v}"'

    def exists_expr(self, path: str) -> str | None:
        """Datadog attribute search flattens arrays, so ``results[].location.country`` is queried as
        ``@results.location.country:*``."""
        attr = strip_envelope(path)
        if attr is None:
            return None
        attr = attr.replace("[]", "")
        return f"@{attr}:*" if safe_field(attr) else None

    def compared_values(self, fragment: str, field: str) -> list[str]:
        return sorted(datadog_compared_values(fragment, field))

    # ── inventory + sampling ────────────────────────────────────────────────
    def census(self, window_h: int = CENSUS_WINDOW_H) -> list[Asset]:
        """Distinct source / service values with counts via two group-by aggregates. Each facet is
        best-effort — one failing (e.g. facet not enabled) must not sink the other."""
        frm, to = window(window_h)
        out: list[Asset] = []
        for facet in ("source", "service"):
            try:
                resp = self.aggregate(
                    {
                        "compute": [{"aggregation": "count", "type": "total"}],
                        "filter": {"query": "*", "from": frm, "to": to},
                        # sort.type "measure" is REQUIRED for aggregation sorts; the API rejects
                        # an aggregation sort key under the default alphabetical sort type.
                        "group_by": [
                            {
                                "facet": facet,
                                "limit": 200,
                                "sort": {"type": "measure", "aggregation": "count", "order": "desc"},
                            }
                        ],
                    }
                )
                for bucket in resp.get("data", {}).get("buckets") or []:
                    value = (bucket.get("by") or {}).get(facet)
                    if value:
                        name = str(value)
                        out.append(
                            Asset(
                                asset_id=f"{self.key}:{name}",
                                source=self.key,
                                scope=name,
                                selector=f"{facet}:{name}",
                                count=int((bucket.get("computes") or {}).get("c0", 0)),
                                extra={"facet": facet},
                            )
                        )
            except Exception as e:  # noqa: BLE001 — per-facet best-effort
                log.warning(
                    "datadog census facet failed", extra={"facet": facet, "error": f"{type(e).__name__}: {e}"}
                )
        return out

    def sample(
        self, asset: Asset, expr: str, limit: int, *, window_h: int = SAMPLE_WINDOW_H
    ) -> list[dict[str, Any]]:
        frm, to = window(window_h)
        return self.search(self._query(asset, expr), limit, frm, to)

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
        for frm, to in time_buckets(window_h, buckets):
            try:
                events.extend(self.search(self._query(asset, expr), per_bucket, frm, to))
            except Exception as e:  # noqa: BLE001 — per-bucket best-effort
                log.warning(
                    "stratified datadog bucket failed",
                    extra={"bucket": f"{frm}..{to}", "error": f"{type(e).__name__}: {e}"},
                )
        return events, sample_method_label(buckets, per_bucket)

    # ── probes ──────────────────────────────────────────────────────────────
    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        try:
            frm, to = window(hours)
            resp = self.aggregate(
                {
                    "compute": [{"aggregation": "count", "type": "total"}],
                    "filter": {"query": self._query(asset, expr), "from": frm, "to": to},
                }
            )
            buckets = resp.get("data", {}).get("buckets") or []
            return int((buckets[0].get("computes") or {}).get("c0", 0)) if buckets else 0
        except Exception as e:  # noqa: BLE001 — best-effort probe
            log.warning("datadog count probe failed", extra={"error": f"{type(e).__name__}: {e}"})
            return None

    def value_counts(self, asset: Asset, field: str, values: list[str], hours: int) -> dict[str, int]:
        """One aggregate grouped by the attribute, filtered to the literal values. Grouping requires
        the attribute to be a facet in the Datadog organisation; when it is not, the API rejects
        the request and the probe reports inconclusive (empty dict)."""
        attr = strip_envelope(field)
        safe = [v for v in (safe_query_value(x) for x in values) if v]
        if attr is None or not safe_field(attr) or not safe:
            return {}
        frm, to = window(hours)
        literal = " OR ".join(f'"{v}"' for v in safe)
        try:
            resp = self.aggregate(
                {
                    "compute": [{"aggregation": "count", "type": "total"}],
                    "filter": {"query": self._query(asset, f"@{attr}:({literal})"), "from": frm, "to": to},
                    "group_by": [
                        {
                            "facet": f"@{attr}",
                            "limit": len(safe) + 10,
                            "sort": {"type": "measure", "aggregation": "count", "order": "desc"},
                        }
                    ],
                }
            )
        except Exception as e:  # noqa: BLE001 — best-effort probe
            log.warning(
                "datadog value-count probe failed", extra={"error": f"{type(e).__name__}: {e}", "field": attr}
            )
            return {}
        out: dict[str, int] = {}
        for bucket in resp.get("data", {}).get("buckets") or []:
            key = (bucket.get("by") or {}).get(f"@{attr}")
            if key is not None:
                out[str(key)] = int((bucket.get("computes") or {}).get("c0", 0))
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
        """Coverage as count(family AND path exists) / count(family) over the window — one aggregate
        per path (capped), since the analytics API cannot count several different filters at once.
        ``sample`` is accepted for interface parity; the measurement is over the whole window."""
        exprs = {p: self.exists_expr(p) for p in paths[:MAX_PRESENCE_PATHS]}
        exprs = {p: e for p, e in exprs.items() if e}
        if not exprs:
            return {}
        denominator = self.count(asset, family_expr or "", window_h)
        if not denominator:
            return {}
        out: dict[str, float] = {}
        for path, expr in exprs.items():
            n = self.count(asset, self.and_expr(family_expr, expr), window_h)
            if n is not None:
                out[path] = round(min(n, denominator) / denominator, 4)
        return out
