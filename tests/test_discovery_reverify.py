"""Tests for eventlex.discovery.reverify — continuous re-verification of published bindings.

Contract under test:
  - family_events / class_events restrict the coverage denominator to the record family (or
    class's event types) a binding actually describes, as a pure Python filter over an
    already-sampled bag of events.
  - drift.evaluate_field is re-exported at the old location callers may still import from.
  - _consumers_pinned / _stamp_consumer_drift / _raise_drift / _clear_consumer_drift wire the
    drift lifecycle onto ontology.consumer_pins, delegating the clear to the exact primitive
    (eventlex.core.clear_consumer_drift_marks) the analyst verdict path uses, so the two can
    never disagree about when a healed binding's drift mark comes off a consumer pin.
  - _reverify_asset drives an adapter (BaseAdapter contract) rather than any source-specific
    branch: a clean field binding marks ok, a binding whose event type never appears live for
    STREAK_TO_FLAG consecutive sweeps raises a reverify_drift proposal, and a first drifted sweep
    only puts the asset in suspect mode.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

from eventlex import drift
from eventlex import measurements as meas
from eventlex.discovery import reverify
from eventlex.sources.base import Asset, BaseAdapter

# ── FakeAdapter: in-memory stand-in for the BaseAdapter contract ─────────────


class FakeAdapter(BaseAdapter):
    key = "fake"
    default_family_key = "sourcetype"

    def __init__(
        self, *, events: list[dict[str, Any]] | None = None, counts: dict[str, int | None] | None = None
    ):
        self.events = list(events or [])
        self.counts = dict(counts or {})
        self.count_calls: list[tuple[str, int]] = []
        self.sample_calls: list[str] = []

    def shape_expr(self, field: str, value: str) -> str | None:
        return f'{field}="{value}"'

    def exists_expr(self, path: str) -> str | None:
        return f"{path}=*"

    def census(self, window_h: int = 24) -> list[Asset]:
        return []

    def sample(self, asset: Asset, expr: str, limit: int, *, window_h: int = 24) -> list[dict[str, Any]]:
        return list(self.events)[:limit]

    def sample_stratified(
        self, asset: Asset, expr: str, per_bucket: int, *, buckets: int = 6, window_h: int = 24
    ) -> tuple[list[dict[str, Any]], str]:
        self.sample_calls.append(expr)
        return list(self.events), f"stratified_{buckets}x{per_bucket}"

    def count(self, asset: Asset, expr: str, hours: int) -> int | None:
        self.count_calls.append((expr, hours))
        return self.counts.get(expr, 0)


def _asset_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "asset_id": "fake:idp",
        "source": "fake",
        "scope": "idp",
        "selector": "index=idp",
        "family_key": None,
        "identity_realm": None,
        "sensitivity": "medium",
    }
    row.update(overrides)
    return row


def _patch_measurements(monkeypatch, *, weekday: int = 2) -> None:
    """Neutral stand-ins for every eventlex.measurements call reverify.py makes, so a test only
    has to set up the history/composition it actually cares about."""
    monkeypatch.setattr(meas, "utc_weekday", lambda now=None: weekday)
    monkeypatch.setattr(meas, "asset_volume_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(meas, "previous_asset_composition", AsyncMock(return_value=None))
    monkeypatch.setattr(meas, "record_asset_measurement", AsyncMock(return_value=None))
    monkeypatch.setattr(meas, "note_asset", AsyncMock(return_value=None))
    monkeypatch.setattr(meas, "clear_asset_note", AsyncMock(return_value=None))
    monkeypatch.setattr(meas, "record_binding_measurement", AsyncMock(return_value=None))
    monkeypatch.setattr(meas, "binding_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(meas, "set_baseline_if_missing", AsyncMock(return_value=None))
    monkeypatch.setattr(meas, "set_streak", AsyncMock(return_value=None))
    monkeypatch.setattr(meas, "mark_suspect", AsyncMock(return_value=None))


async def _fake_fetchval(query: str, *args: Any) -> Any:
    if "consumer_pins" in query and "count(*)" in query:
        return 0
    if "INSERT INTO ontology.change_proposals" in query:
        return 1
    return None


async def _fake_execute(query: str, *args: Any) -> str:
    # No open drift flag to supersede in these scenarios — _clear_consumer_drift stays untested
    # here; it has its own dedicated test below.
    if "status = 'superseded'" in query and "reverify_drift" in query:
        return "UPDATE 0"
    return "UPDATE 1"


def _run_reverify(monkeypatch, adapter: FakeAdapter, event_bindings: list[dict], field_bindings: list[dict]):
    monkeypatch.setattr(reverify, "adapter_for", lambda asset: adapter)
    monkeypatch.setattr(reverify, "fetch", AsyncMock(side_effect=[event_bindings, field_bindings]))
    monkeypatch.setattr(reverify, "fetchval", AsyncMock(side_effect=_fake_fetchval))
    monkeypatch.setattr(reverify, "execute", AsyncMock(side_effect=_fake_execute))
    return asyncio.run(reverify._reverify_asset(_asset_row(), "run-1"))


# ── pure denominator helpers ──────────────────────────────────────────────────


def test_family_events_restricts_denominator():
    events = [{"groupid": "g1"}] * 9 + [{"eventType": "user.session.start", "actor": {"alternateId": "u"}}]
    denom = reverify.family_events(events, {"eventType"})
    assert len(denom) == 1
    assert reverify.family_events(events, set()) == events


def test_class_events_denominator_is_the_classs_event_types():
    events = [{"eventType": "user.session.start"}] * 3 + [{"eventType": "user.mfa.factor.update"}] * 2
    pairs = {("eventType", "user.mfa.factor.update")}
    assert len(reverify.class_events(events, pairs)) == 2
    assert reverify.class_events(events, set()) == []


def test_evaluate_field_is_the_drift_module_reexported():
    assert reverify.evaluate_field is drift.evaluate_field


# ── consumer-pin wiring ────────────────────────────────────────────────────────


def test_consumers_pinned_counts_matching_pins():
    with patch.object(reverify, "fetchval", AsyncMock(return_value=3)):
        assert asyncio.run(reverify._consumers_pinned("b-1")) == 3


def test_consumers_pinned_is_best_effort_none_on_error():
    with patch.object(reverify, "fetchval", AsyncMock(side_effect=RuntimeError("db down"))):
        assert asyncio.run(reverify._consumers_pinned("b-1")) is None


def test_raise_drift_stamps_consumer_pins_when_a_new_flag_is_inserted():
    with (
        patch.object(reverify, "fetchval", AsyncMock(return_value=1)),
        patch.object(reverify, "_stamp_consumer_drift", AsyncMock()) as stamp,
    ):
        raised = asyncio.run(
            reverify._raise_drift(
                asset_id="fake:idp",
                table="field_bindings",
                binding_id="fb-1",
                summary={},
                rationale="r",
                run_id="run-1",
            )
        )
    assert raised is True
    stamp.assert_awaited_once_with("fb-1")


def test_raise_drift_skips_stamp_when_a_flag_is_already_open():
    with (
        patch.object(reverify, "fetchval", AsyncMock(return_value=None)),
        patch.object(reverify, "_stamp_consumer_drift", AsyncMock()) as stamp,
    ):
        raised = asyncio.run(
            reverify._raise_drift(
                asset_id="fake:idp",
                table="field_bindings",
                binding_id="fb-1",
                summary={},
                rationale="r",
                run_id="run-1",
            )
        )
    assert raised is False
    stamp.assert_not_awaited()


def test_mark_ok_clears_consumer_drift_only_when_a_flag_was_superseded():
    async def execute_cleared(query, *args):
        return "UPDATE 1" if "superseded" in query else "UPDATE 1"

    async def execute_nothing_open(query, *args):
        return "UPDATE 0" if "superseded" in query else "UPDATE 1"

    with (
        patch.object(reverify, "execute", AsyncMock(side_effect=execute_cleared)),
        patch.object(reverify, "_clear_consumer_drift", AsyncMock()) as clear,
    ):
        asyncio.run(reverify._mark_ok("field_bindings", "fb-1", {}, coverage=0.9))
    clear.assert_awaited_once_with("fb-1")

    with (
        patch.object(reverify, "execute", AsyncMock(side_effect=execute_nothing_open)),
        patch.object(reverify, "_clear_consumer_drift", AsyncMock()) as clear,
    ):
        asyncio.run(reverify._mark_ok("field_bindings", "fb-1", {}, coverage=0.9))
    clear.assert_not_awaited()


class _FakeConn:
    """Records every statement; no real SQL evaluation (see the module docstring — this test
    asserts on the SQL/args reaching the connection, not on a simulated JSONB engine)."""

    def __init__(self):
        self.executed: list[tuple[str, tuple]] = []

    async def execute(self, query, *args):
        self.executed.append((query, args))
        return "UPDATE 1"


class _Ctx:
    def __init__(self, value):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *a):
        return False


def test_clear_consumer_drift_delegates_to_the_shared_neighbor_guard():
    """_clear_consumer_drift must not roll its own SQL: it delegates to
    eventlex.core.clear_consumer_drift_marks, whose guard leaves drift_detected_at set when
    another binding on the SAME consumer pin still has an open reverify_drift proposal. Asserting
    on the statement text/args reaching the connection is how we prove that guard travelled with
    the delegation, without a real Postgres JSONB engine to evaluate it against."""
    conn = _FakeConn()
    with patch.object(reverify, "transaction", AsyncMock(return_value=_Ctx(conn))):
        asyncio.run(reverify._clear_consumer_drift("b-healed"))
    assert len(conn.executed) == 1
    query, args = conn.executed[0]
    assert "ontology.consumer_pins" in query
    assert "drift_detected_at = NULL" in query
    # The self-exclusion that lets a binding clear its OWN pin's mark while a neighbor's open
    # flag on the same pin still blocks the clear.
    assert "cp.target_id <> $1::uuid" in query
    assert "reverify_drift" in query and "pending_review" in query
    assert args == ("b-healed",)


# ── _reverify_asset: adapter-driven end to end ────────────────────────────────


def test_reverify_asset_marks_a_healthy_field_binding_ok(monkeypatch):
    _patch_measurements(monkeypatch)
    events = [{"actor": {"email": f"user{i}@example.com"}} for i in range(30)]
    adapter = FakeAdapter(events=events, counts={"": 500})
    field_bindings = [
        {
            "binding_id": "fb-1",
            "class_key": None,
            "canonical_field": "actor_email",
            "source_path": "actor.email",
            "coverage_ratio": 0.9,
            "baseline_coverage": 0.9,
            "drift_streak": 0,
        }
    ]
    result = _run_reverify(monkeypatch, adapter, event_bindings=[], field_bindings=field_bindings)
    assert result["ok"] == 1
    assert result["drift"] == 0
    assert result["flagged"] == 0


def test_reverify_asset_flags_drift_at_the_streak_threshold(monkeypatch):
    _patch_measurements(monkeypatch)
    # No sample hit for the discriminator value, and both live probes (24h then 7d) come back
    # zero: a genuine drift verdict. drift_streak starts one below STREAK_TO_FLAG so this sweep
    # is the one that raises the proposal.
    adapter = FakeAdapter(
        events=[],
        counts={
            "": 0,
            "eventType=*": 0,
            'eventType="user.account.lock"': 0,
        },
    )
    event_bindings = [
        {
            "binding_id": "eb-1",
            "discriminator_field": "eventType",
            "discriminator_value": "user.account.lock",
            "class_key": "account_change.account_lock",
            "last_verified_at": None,
            "drift_streak": drift.STREAK_TO_FLAG - 1,
        }
    ]
    result = _run_reverify(monkeypatch, adapter, event_bindings=event_bindings, field_bindings=[])
    assert result["drift"] == 1
    assert result["flagged"] == 1
    assert result["ok"] == 0


def test_reverify_asset_first_drifted_sweep_only_suspects_the_asset(monkeypatch):
    _patch_measurements(monkeypatch)
    adapter = FakeAdapter(events=[], counts={"": 0, "eventType=*": 0, 'eventType="user.account.lock"': 0})
    event_bindings = [
        {
            "binding_id": "eb-1",
            "discriminator_field": "eventType",
            "discriminator_value": "user.account.lock",
            "class_key": "account_change.account_lock",
            "last_verified_at": None,
            "drift_streak": 0,
        }
    ]
    result = _run_reverify(monkeypatch, adapter, event_bindings=event_bindings, field_bindings=[])
    assert result["drift"] == 1
    assert result["flagged"] == 0  # below STREAK_TO_FLAG — suspect mode only, no proposal yet
    meas.mark_suspect.assert_awaited_once_with("fake:idp")
