"""Elasticsearch & OpenSearch Logs adapter — standard REST ``/_cat/indices``, ``/_search``, and
``/_count`` APIs over ``httpx`` (zero extra SDK required).

Configuration (``from_env``):

- ``EVENTLEX_ES_URL``            e.g. ``https://es.example.net:9200`` (also ``EVENTLEX_OPENSEARCH_URL``)
- ``EVENTLEX_ES_API_KEY``        optional: ``Authorization: ApiKey <key>``
- ``EVENTLEX_ES_TOKEN``          optional: ``Authorization: Bearer <token>``
- ``EVENTLEX_ES_USER`` / ``EVENTLEX_ES_PASSWORD``  optional: HTTP Basic auth
- ``EVENTLEX_ES_VERIFY_TLS``     default ``true``
- ``EVENTLEX_ES_TIME_FIELD``     default ``@timestamp``

Works with Elastic Security, Wazuh Indexer, Security Onion, and OpenSearch clusters. Register
either ``elasticsearch`` or ``opensearch`` in ``EVENTLEX_SOURCES`` (``OpenSearchAdapter`` inherits
the same implementation under ``key = "opensearch"``).
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from eventlex.logging import get_logger
from eventlex.resolver.fragments import es_compared_values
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

MAX_CENSUS_INDEXES = 200
MAX_PRESENCE_PATHS = 25
_INDEX_PATTERN_RE = re.compile(r"^[A-Za-z0-9_.\-*,]{1,128}$")


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _clean_index(selector: str | None, scope: str) -> str | None:
    raw = (selector or scope or "").strip()
    if raw.startswith("index:"):
        raw = raw[len("index:") :].strip()
    if not raw or ".." in raw or "/" in raw or not _INDEX_PATTERN_RE.match(raw):
        return None
    return raw


def _clean_field(path: str) -> str | None:
    """Reject array notation ``[]`` and unsafe characters; ES/OpenSearch flatten nested arrays."""
    clean = path.replace("[]", "")
    return safe_field(clean)


def time_buckets(window_h: int = SAMPLE_WINDOW_H, buckets: int = STRATIFIED_BUCKETS) -> list[tuple[str, str]]:
    """Absolute ISO (gte, lte) pairs slicing the window into equal buckets, oldest first."""
    now = datetime.now(UTC)
    step = timedelta(hours=window_h / buckets)
    start = now - timedelta(hours=window_h)
    out: list[tuple[str, str]] = []
    for i in range(buckets):
        a = start + step * i
        b = now if i == buckets - 1 else start + step * (i + 1)
        out.append((_iso(a), _iso(b)))
    return out


class ElasticsearchAdapter(BaseAdapter):
    key = "elasticsearch"
    default_family_key: str | None = "event.dataset"
    meta_prefixes = ("_id", "_index", "_score", "_version", "@version")

    def __init__(
        self,
        url: str,
        *,
        api_key: str | None = None,
        token: str | None = None,
        user: str | None = None,
        password: str | None = None,
        verify_tls: bool = True,
        time_field: str = "@timestamp",
        timeout_s: float = QUERY_TIMEOUT_S,
        max_census_indexes: int = MAX_CENSUS_INDEXES,
    ):
        if not url or not url.strip():
            raise SourceConfigError(f"{self.key} adapter needs a base URL")
        self.base = url.strip().rstrip("/")
        self.api_key = api_key
        self.token = token
        self.auth = (user, password) if user and password else None
        self.verify_tls = verify_tls
        self.time_field = time_field or "@timestamp"
        self.timeout_s = timeout_s
        self.max_census_indexes = max(1, int(max_census_indexes))

    @classmethod
    def _env(cls, suffix: str, default: str = "") -> str:
        if cls.key == "opensearch":
            val = os.environ.get(f"EVENTLEX_OPENSEARCH_{suffix}")
            if val is not None:
                return val
        return os.environ.get(f"EVENTLEX_ES_{suffix}", default)

    @classmethod
    def from_env(cls) -> ElasticsearchAdapter:
        url = cls._env("URL").strip()
        if not url:
            var = (
                "EVENTLEX_OPENSEARCH_URL / EVENTLEX_ES_URL" if cls.key == "opensearch" else "EVENTLEX_ES_URL"
            )
            raise SourceConfigError(f"{cls.key} adapter is not configured (set {var})")
        verify = cls._env("VERIFY_TLS", "true").strip().lower() not in ("0", "false", "no", "off")
        return cls(
            url,
            api_key=cls._env("API_KEY").strip() or None,
            token=cls._env("TOKEN").strip() or None,
            user=cls._env("USER").strip() or None,
            password=cls._env("PASSWORD").strip() or None,
            verify_tls=verify,
            time_field=cls._env("TIME_FIELD", "@timestamp").strip() or "@timestamp",
        )

    # ── transport ───────────────────────────────────────────────────────────
    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            h["Authorization"] = f"ApiKey {self.api_key}"
        elif self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _request(self, method: str, path: str, *, payload: dict[str, Any] | None = None) -> Any:
        url = f"{self.base}{path}"
        with httpx.Client(verify=self.verify_tls, timeout=self.timeout_s, auth=self.auth) as client:
            resp = client.request(method, url, headers=self._headers(), json=payload)
            resp.raise_for_status()
            return resp.json()

    def _bool_query(self, expr: str | None, start_iso: str, end_iso: str) -> dict[str, Any]:
        filters: list[dict[str, Any]] = [
            {"range": {self.time_field: {"gte": start_iso, "lte": end_iso}}},
        ]
        if expr and expr.strip():
            filters.append({"query_string": {"query": expr.strip(), "analyze_wildcard": False}})
        return {"bool": {"filter": filters}}

    # ── expressions (Lucene / KQL query_string) ─────────────────────────────
    def shape_expr(self, field: str, value: str) -> str | None:
        f = _clean_field(field)
        v = safe_query_value(value)
        if f is None or v is None:
            return None
        return f'{f}:"{v}"'

    def exists_expr(self, path: str) -> str | None:
        p = _clean_field(path)
        if p is None:
            return None
        return f"_exists_:{p}"

    def and_expr(self, *exprs: str | None) -> str:
        parts = [e.strip() for e in exprs if e and e.strip()]
        if not parts:
            return ""
        return " AND ".join(parts)

    def compared_values(self, fragment: str, field: str) -> list[str]:
        return sorted(es_compared_values(fragment, field))

    # ── inventory + sampling ────────────────────────────────────────────────
    def census(self, window_h: int = CENSUS_WINDOW_H) -> list[Asset]:
        rows = self._request("GET", "/_cat/indices?format=json&h=index,docs.count") or []
        assets: list[Asset] = []
        for row in rows:
            name = str(row.get("index") or "").strip()
            if not name or name.startswith("."):
                continue
            try:
                count = int(row.get("docs.count") or 0)
            except (TypeError, ValueError):
                count = 0
            assets.append(
                Asset(
                    asset_id=f"{self.key}:{name}",
                    source=self.key,
                    scope=name,
                    selector=name,
                    family_key=self.default_family_key,
                    count=count,
                )
            )
            if len(assets) >= self.max_census_indexes:
                break
        return assets

    def _search_hits(self, index: str, body: dict[str, Any]) -> list[dict[str, Any]]:
        data = self._request("POST", f"/{index}/_search", payload=body) or {}
        hits = ((data.get("hits") or {}).get("hits")) or []
        return [
            dict(h["_source"]) for h in hits if isinstance(h, dict) and isinstance(h.get("_source"), dict)
        ]

    def sample(
        self, asset: Asset, expr: str, limit: int, *, window_h: int = SAMPLE_WINDOW_H
    ) -> list[dict[str, Any]]:
        index = _clean_index(asset.selector, asset.scope)
        if not index:
            return []
        now = datetime.now(UTC)
        body = {
            "size": int(limit),
            "sort": [{self.time_field: {"order": "desc", "unmapped_type": "date"}}],
            "query": self._bool_query(expr, _iso(now - timedelta(hours=window_h)), _iso(now)),
        }
        return self._search_hits(index, body)

    def sample_stratified(
        self,
        asset: Asset,
        expr: str,
        per_bucket: int,
        *,
        buckets: int = STRATIFIED_BUCKETS,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> tuple[list[dict[str, Any]], str]:
        index = _clean_index(asset.selector, asset.scope)
        if not index:
            return [], sample_method_label(buckets, per_bucket)
        events: list[dict[str, Any]] = []
        for start_iso, end_iso in time_buckets(window_h, buckets):
            body = {
                "size": int(per_bucket),
                "sort": [{self.time_field: {"order": "desc", "unmapped_type": "date"}}],
                "query": self._bool_query(expr, start_iso, end_iso),
            }
            events.extend(self._search_hits(index, body))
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
        index = _clean_index(asset.selector, asset.scope)
        f = _clean_field(field)
        if not index or not f:
            return None
        now = datetime.now(UTC)
        q = self._bool_query(family_expr, _iso(now - timedelta(hours=window_h)), _iso(now))
        # Try `.keyword` first for text fields, fall back to raw field for keyword/numeric mappings.
        candidates = (f,) if f.endswith(".keyword") else (f"{f}.keyword", f)
        for target_field in candidates:
            try:
                data = self._request(
                    "POST",
                    f"/{index}/_search",
                    payload={
                        "size": 0,
                        "query": q,
                        "aggs": {"shapes": {"terms": {"field": target_field, "size": int(limit)}}},
                    },
                )
                buckets = (((data or {}).get("aggregations") or {}).get("shapes") or {}).get("buckets") or []
                if buckets:
                    return [(str(b["key"]), int(b["doc_count"])) for b in buckets]
            except Exception as e:  # noqa: BLE001 — fall through to raw field or None
                log.debug(
                    "elasticsearch shape_counts probe skipped field",
                    extra={"field": target_field, "error": f"{type(e).__name__}: {e}"},
                )
        return None

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        index = _clean_index(asset.selector, asset.scope)
        if not index:
            return None
        now = datetime.now(UTC)
        try:
            data = self._request(
                "POST",
                f"/{index}/_count",
                payload={"query": self._bool_query(expr, _iso(now - timedelta(hours=hours)), _iso(now))},
            )
            return int(data["count"]) if isinstance(data, dict) and "count" in data else None
        except Exception as e:  # noqa: BLE001 — best-effort probe
            log.warning(
                "elasticsearch count probe failed",
                extra={"asset_id": asset.asset_id, "error": f"{type(e).__name__}: {e}"},
            )
            return None

    def value_counts(self, asset: Asset, field: str, values: list[str], hours: int) -> dict[str, int]:
        index = _clean_index(asset.selector, asset.scope)
        f = _clean_field(field)
        safe = [v for v in (safe_query_value(x) for x in values) if v]
        if not index or not f or not safe:
            return {}
        now = datetime.now(UTC)
        filters = {v: {"query_string": {"query": f'{f}:"{v}"', "analyze_wildcard": False}} for v in safe}
        try:
            data = self._request(
                "POST",
                f"/{index}/_search",
                payload={
                    "size": 0,
                    "query": self._bool_query(None, _iso(now - timedelta(hours=hours)), _iso(now)),
                    "aggs": {"vals": {"filters": {"filters": filters}}},
                },
            )
            buckets = (((data or {}).get("aggregations") or {}).get("vals") or {}).get("buckets") or {}
            return {
                k: int(v.get("doc_count") or 0)
                for k, v in buckets.items()
                if int(v.get("doc_count") or 0) > 0
            }
        except Exception:  # noqa: BLE001
            return {}

    def field_presence(
        self,
        asset: Asset,
        family_expr: str | None,
        paths: list[str],
        sample: int,
        *,
        window_h: int = SAMPLE_WINDOW_H,
    ) -> dict[str, float]:
        index = _clean_index(asset.selector, asset.scope)
        clean = [(p, _clean_field(p)) for p in paths[:MAX_PRESENCE_PATHS]]
        clean = [(p, c) for p, c in clean if c]
        if not index or not clean:
            return {}
        now = datetime.now(UTC)
        filters = {p: {"exists": {"field": c}} for p, c in clean}
        try:
            data = self._request(
                "POST",
                f"/{index}/_search",
                payload={
                    "size": 0,
                    "query": self._bool_query(family_expr, _iso(now - timedelta(hours=window_h)), _iso(now)),
                    "aggs": {"present": {"filters": {"filters": filters}}},
                },
            )
            total_obj = ((data or {}).get("hits") or {}).get("total")
            total = int(total_obj["value"]) if isinstance(total_obj, dict) else int(total_obj or 0)
            if total <= 0:
                return {}
            buckets = (((data or {}).get("aggregations") or {}).get("present") or {}).get("buckets") or {}
            return {p: round(int((buckets.get(p) or {}).get("doc_count") or 0) / total, 4) for p, _ in clean}
        except Exception:  # noqa: BLE001
            return {}


class OpenSearchAdapter(ElasticsearchAdapter):
    """OpenSearch adapter — identical REST protocol registered under ``key = "opensearch"``."""

    key = "opensearch"
