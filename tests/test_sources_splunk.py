"""Golden-string tests for the Splunk adapter: every expression and query shape it can produce."""

from __future__ import annotations

import pytest

from eventlex.sources import Asset
from eventlex.sources.splunk import SplunkAdapter, merge_census_rows, rows_to_events, time_buckets


@pytest.fixture
def adapter() -> SplunkAdapter:
    return SplunkAdapter("splunk.example.net", "token-a", previous_token="token-b")


@pytest.fixture
def asset() -> Asset:
    return Asset("splunk:idp", "splunk", "idp", selector="index=idp", family_key="sourcetype")


def test_expressions(adapter: SplunkAdapter) -> None:
    assert adapter.shape_expr("eventType", "user.session.start") == '"eventType"="user.session.start"'
    assert adapter.exists_expr("target[].alternateId") == '"target.alternateId"=*'
    assert adapter.family_expr("system:log") == '"sourcetype"="system:log"'
    assert adapter.family_expr(None) is None
    assert (
        adapter.and_expr(adapter.family_expr("system:log"), None, adapter.shape_expr("a", "b"))
        == '"sourcetype"="system:log" "a"="b"'
    )


def test_unsafe_values_are_refused(adapter: SplunkAdapter) -> None:
    assert adapter.shape_expr("eventType", 'x" OR index=*') is None
    assert adapter.shape_expr("bad field!", "x") is None
    assert adapter.exists_expr('a" OR index=*') is None


def test_time_buckets_cover_the_window_oldest_first() -> None:
    buckets = time_buckets(24, 6)
    assert buckets[0] == ("-24h", "-20h")
    assert buckets[-1] == ("-4h", "now")
    assert len(buckets) == 6


def test_census_merge_keeps_quiet_indexes() -> None:
    merged = merge_census_rows(["a", "b"], [{"index": "a", "sourcetype": "t", "count": "5"}])
    assert {"index": "b", "sourcetype": None, "count": 0} in merged
    assert {"index": "a", "sourcetype": "t", "count": 5} in merged


def test_rows_to_events_merges_json_body_under_extracted_fields() -> None:
    assert rows_to_events([{"_raw": '{"a": 1, "b": 0}', "b": 2}]) == [{"a": 1, "b": 2}]
    assert rows_to_events([{"_raw": "not json", "b": 2}]) == [{"b": 2}]


def test_queries_are_built_from_adapter_expressions(
    adapter: SplunkAdapter, asset: Asset, monkeypatch
) -> None:
    seen: list[str] = []

    def fake_search(spl: str, count: int):
        seen.append(spl)
        if "eval" in spl:
            return [{"n": "10", "p0": "9", "p1": "0"}]
        if "stats count by" in spl:
            return [{"eventType": "a", "count": "3"}]
        if "| stats count" in spl:
            return [{"count": "7"}]
        return [{"_raw": '{"x": 1}'}]

    monkeypatch.setattr(adapter, "search", fake_search)
    fam = adapter.family_expr("system:log")
    assert adapter.shape_counts(asset, fam, "eventType", limit=5) == [("a", 3)]
    assert adapter.count(asset, adapter.shape_expr("eventType", "a"), 24) == 7
    assert adapter.value_counts(asset, "eventType", ["a", 'evil" OR x'], 24) == {"a": 3}
    assert adapter.field_presence(asset, fam, ["actor.id", "missing", "bad path!"], 100) == {
        "actor.id": 0.9,
        "missing": 0.0,
    }
    events, label = adapter.sample_stratified(asset, "", 2, buckets=3, window_h=6)
    assert len(events) == 3 and label == "stratified_3x2"
    assert all(s.startswith("search earliest=") and "index=idp" in s for s in seen)
    assert not any("evil" in s for s in seen)


def test_census_uses_explicit_index_list(adapter: SplunkAdapter, monkeypatch) -> None:
    calls: list[str] = []

    def fake_search(spl: str, count: int):
        calls.append(spl)
        if "eventcount" in spl:
            return [{"index": "idp", "count": "10"}, {"index": "bad name", "count": "1"}]
        return [{"index": "idp", "sourcetype": "system:log", "count": "10"}]

    monkeypatch.setattr(adapter, "search", fake_search)
    assets = adapter.census()
    assert [a.asset_id for a in assets] == ["splunk:idp"]
    assert assets[0].extra["families"] == {"system:log": 10}
    assert "index IN (idp)" in calls[1] and "index=*" not in calls[1]


def test_401_falls_back_to_previous_token(adapter: SplunkAdapter, monkeypatch) -> None:
    import httpx

    attempts: list[str] = []

    class FakeResponse:
        def __init__(self, status: int, body: dict):
            self.status_code = status
            self._body = body
            self.request = httpx.Request("POST", "https://x")

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=self.request, response=self)  # type: ignore[arg-type]

        def json(self):
            return self._body

    class FakeClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers, data):
            attempts.append(headers["Authorization"])
            return (
                FakeResponse(401, {})
                if headers["Authorization"].endswith("token-a")
                else FakeResponse(200, {"sid": "1"})
            )

        def get(self, url, headers, params):
            return FakeResponse(200, {"results": [{"ok": 1}]})

    monkeypatch.setattr(httpx, "Client", FakeClient)
    assert adapter.search("search x", 1) == [{"ok": 1}]
    assert attempts == ["Bearer token-a", "Bearer token-b"]
