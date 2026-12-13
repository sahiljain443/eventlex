"""Tests for eventlex.resolver.fragments — the literal-extraction parsers behind the resolver's
advisory checks and bindings-used snapshot.

Contract under test:
  - splunk_compared_values / datadog_compared_values / generic_compared_values: dialect-specific
    ``field=value`` / ``field IN (...)`` extraction; globs (``*`` / ``?``) are dropped.
  - sql_compared_literals: string literals SQL compares a column against, regardless of alias
    (``e.col``, ``x.col``, bare ``col``).
  - compared_values: a registered adapter's opinion wins when it has one; otherwise the built-in
    dialect parser; otherwise the generic fallback.
"""

from __future__ import annotations

import pytest

from eventlex.resolver.fragments import (
    compared_values,
    datadog_compared_values,
    generic_compared_values,
    postgres_json_compared_values,
    splunk_compared_values,
    sql_compared_literals,
)
from eventlex.sources import BaseAdapter, register_adapter, unregister_all


@pytest.fixture(autouse=True)
def _clean_registry():
    unregister_all()
    yield
    unregister_all()


# ── splunk_compared_values ───────────────────────────────────────────────────


def test_splunk_bare_equals_and_quoted():
    assert splunk_compared_values("data.type=s", "data.type") == {"s"}
    assert splunk_compared_values('data.type="s"', "data.type") == {"s"}
    assert splunk_compared_values("data.type='s'", "data.type") == {"s"}


def test_splunk_in_list():
    assert splunk_compared_values('data.type IN (s, f, "zzz")', "data.type") == {"s", "f", "zzz"}


def test_splunk_multiple_predicates_union():
    frag = "data.type=s OR data.type=f"
    assert splunk_compared_values(frag, "data.type") == {"s", "f"}


def test_splunk_glob_values_dropped():
    assert splunk_compared_values("data.type=gd_*", "data.type") == set()
    assert splunk_compared_values("data.type=a? OR data.type=b", "data.type") == {"b"}


def test_splunk_does_not_match_dotted_prefix_field():
    # A field name that is a suffix of another dotted field must not match.
    assert splunk_compared_values("other.data.type=x", "data.type") == set()


# ── datadog_compared_values ──────────────────────────────────────────────────


def test_datadog_facet_with_at_prefix_and_bare():
    assert datadog_compared_values("@data.type:s", "data.type") == {"s"}
    assert datadog_compared_values("data.type:s", "data.type") == {"s"}


def test_datadog_quoted_and_or_group():
    assert datadog_compared_values("@data.type:(s OR nope)", "data.type") == {"s", "nope"}
    assert datadog_compared_values('@data.type:"s"', "data.type") == {"s"}


def test_datadog_glob_dropped():
    assert datadog_compared_values("@data.type:(s OR no*pe)", "data.type") == {"s"}


# ── generic_compared_values ──────────────────────────────────────────────────


def test_generic_unions_both_dialects():
    assert generic_compared_values("data.type=s", "data.type") == {"s"}
    assert generic_compared_values("@data.type:f", "data.type") == {"f"}
    assert generic_compared_values("data.type=s @data.type:f", "data.type") == {"s", "f"}


# ── sql_compared_literals ────────────────────────────────────────────────────


def test_sql_literals_accept_any_alias_or_bare_column():
    assert sql_compared_literals("SELECT * FROM x WHERE e.geo_country = 'RU'", "geo_country") == {"RU"}
    assert sql_compared_literals("SELECT * FROM x WHERE geo_country = 'RU'", "geo_country") == {"RU"}
    assert sql_compared_literals("SELECT * FROM x WHERE tbl.geo_country = 'RU'", "geo_country") == {"RU"}


def test_sql_literals_in_list_and_operators():
    sql = "SELECT * FROM x WHERE e.geo_country IN ('RU', 'IR') AND e.status != 'ok'"
    assert sql_compared_literals(sql, "geo_country") == {"RU", "IR"}
    assert sql_compared_literals(sql, "status") == {"ok"}


def test_sql_literals_not_in_and_no_match():
    sql = "SELECT * FROM x WHERE e.geo_country NOT IN ('RU', 'IR')"
    assert sql_compared_literals(sql, "geo_country") == {"RU", "IR"}
    assert sql_compared_literals(sql, "nonexistent_column") == set()


# ── compared_values dispatch ─────────────────────────────────────────────────


class _CustomAdapter(BaseAdapter):
    key = "custom"

    def shape_expr(self, field, value):
        return None

    def exists_expr(self, path):
        return None

    def census(self, window_h=24):
        return []

    def sample(self, asset, expr, limit, *, window_h=24):
        return []

    def sample_stratified(self, asset, expr, per_bucket, *, buckets=6, window_h=24):
        return [], "x"

    def count(self, asset, expr, hours):
        return None

    def compared_values(self, fragment, field):
        return ["fixed_value"]


class _SilentAdapter(BaseAdapter):
    """A registered adapter that declines to have an opinion — falls back to the built-ins."""

    key = "silent"

    def shape_expr(self, field, value):
        return None

    def exists_expr(self, path):
        return None

    def census(self, window_h=24):
        return []

    def sample(self, asset, expr, limit, *, window_h=24):
        return []

    def sample_stratified(self, asset, expr, per_bucket, *, buckets=6, window_h=24):
        return [], "x"

    def count(self, asset, expr, hours):
        return None

    # compared_values not overridden → BaseAdapter default returns [].


def test_compared_values_prefers_registered_adapter():
    register_adapter(_CustomAdapter())
    assert compared_values("custom", "irrelevant fragment", "irrelevant_field") == {"fixed_value"}


def test_compared_values_falls_back_to_builtin_dialect_parser():
    assert compared_values("splunk", "data.type=s", "data.type") == {"s"}
    assert compared_values("datadog", "@data.type:s", "data.type") == {"s"}


def test_compared_values_unknown_source_uses_generic_fallback():
    # No adapter registered for "elastic" → generic (union of both dialects).
    assert compared_values("elastic", "data.type=s", "data.type") == {"s"}


def test_compared_values_registered_adapter_with_no_opinion_falls_back_to_builtins():
    register_adapter(_SilentAdapter())
    # "silent" carries no builtin dialect parser either → generic fallback still finds it.
    assert compared_values("silent", "data.type=s", "data.type") == {"s"}


# ── postgres_json_compared_values ────────────────────────────────────────────


def test_postgres_json_extracts_nested_and_or_eq_values():
    frag = '{"or": [{"eq": ["eventType", "user.session.start"]}, {"eq": ["eventType", "user.bogus"]}]}'
    assert postgres_json_compared_values(frag, "eventType") == {"user.session.start", "user.bogus"}
    assert postgres_json_compared_values(frag, "other") == set()
    assert compared_values("postgres_json", frag, "eventType") == {"user.session.start", "user.bogus"}


def test_postgres_json_handles_concatenated_json_and_drops_globs():
    frag = '({"eq": ["eventType", "user.mfa.factor.update"]} OR {"eq": ["eventType", "user.*"]})'
    assert postgres_json_compared_values(frag, "eventType") == {"user.mfa.factor.update"}
