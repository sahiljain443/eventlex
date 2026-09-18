"""Tests for eventlex.drift — pure drift arithmetic for re-verification."""

from __future__ import annotations

import pytest

from eventlex import drift, profiling, redactor


def test_evaluate_field_needs_denominator_and_double_collapse():
    N = drift.MIN_DENOMINATOR
    assert drift.evaluate_field(0.95, 0.0, N) == "drift"  # gone is gone
    assert drift.evaluate_field(0.95, 0.60, N) == "drift"  # -35pt and <70%
    assert drift.evaluate_field(0.95, 0.80, N) == "ok"  # within tolerance
    # -25pt absolute but still ≥70% of expected → not drift (high-coverage fields
    # wobble more in absolute points; both conditions must hold).
    assert drift.evaluate_field(0.95, 0.70, N) == "ok"
    assert drift.evaluate_field(0.30, 0.05, N) == "drift"  # both conditions
    assert drift.evaluate_field(None, 0.40, N) == "ok"  # first measurement
    assert drift.evaluate_field(None, 0.0, N) == "drift"
    assert drift.evaluate_field(0.95, 0.0, N - 1) == "inconclusive"  # thin sample


def test_expected_value_prefers_same_weekday_history():
    # Sat readings 0.2; weekday readings 0.9 — a Saturday must be judged
    # against Saturdays (some sources drop on weekends by design).
    hist = [
        {"weekday": 4, "value": 0.9},
        {"weekday": 5, "value": 0.2},
        {"weekday": 3, "value": 0.9},
        {"weekday": 2, "value": 0.9},
        {"weekday": 5, "value": 0.22},
        {"weekday": 1, "value": 0.9},
    ]
    assert drift.expected_value(hist, 5, fallback=0.9) == pytest.approx(0.21)
    assert drift.expected_value(hist, 2, fallback=0.9) == pytest.approx(0.9)


def test_expected_value_falls_back_to_recent_then_baseline():
    # Only one same-weekday point → recent median (≥3 points).
    hist = [{"weekday": 0, "value": 0.5}, {"weekday": 1, "value": 0.7}, {"weekday": 2, "value": 0.6}]
    assert drift.expected_value(hist, 0, fallback=0.9) == pytest.approx(0.6)
    # Too little history → the publish-time baseline.
    assert drift.expected_value(hist[:2], 0, fallback=0.9) == pytest.approx(0.9)
    assert drift.expected_value([], 0, fallback=None) is None


def test_volume_gate_and_streaks():
    assert drift.volume_is_low(expected=1000, measured=100)
    assert not drift.volume_is_low(expected=1000, measured=400)
    assert not drift.volume_is_low(expected=None, measured=0)  # no norm yet
    assert drift.next_streak("drift", 0) == 1
    assert drift.next_streak("drift", 1) == 2
    assert drift.next_streak("ok", 4) == 0
    assert drift.next_streak("inconclusive", 1) == 1
    assert drift.STREAK_TO_FLAG == 2


def test_js_distance_and_composition_shift():
    same = {"a": 0.5, "b": 0.5}
    assert drift.js_distance(same, dict(same)) == pytest.approx(0.0)
    assert drift.js_distance({"a": 1.0}, {"b": 1.0}) == pytest.approx(1.0)
    assert drift.js_distance({}, same) == 0.0
    assert not drift.composition_shifted({"field": "t", "shares": same}, {"field": "t", "shares": same})
    assert drift.composition_shifted(
        {"field": "t", "shares": {"a": 1.0}}, {"field": "t", "shares": {"b": 1.0}}
    )
    assert drift.composition_shifted({"field": "t", "shares": same}, {"field": "u", "shares": same})
    assert not drift.composition_shifted(None, {"field": "t", "shares": same})


def test_composition_excludes_sensitive_fields_and_hostish_values():
    events = [
        {"eventType": "user.session.start", "host": "ip-203-0-113-2.compute.amazonaws.com", "user": "a@x"}
    ] * 6 + [
        {"eventType": "user.mfa.factor.update", "host": "ip-203-0-113-3.compute.amazonaws.com", "user": "b@x"}
    ] * 4
    stats = profiling.field_stats(events)
    comp = drift.composition_of(
        stats, events, sensitive=redactor.field_name_sensitive, shape_of=profiling.shape_of
    )
    assert comp["field"] == "eventType"
    assert comp["shares"] == {"user.session.start": 0.6, "user.mfa.factor.update": 0.4}
    # Forced onto a hostname-shaped field → nothing persistable → empty.
    comp2 = drift.composition_of(
        stats, events, sensitive=redactor.field_name_sensitive, shape_of=profiling.shape_of, prefer="host"
    )
    assert comp2 == {}


def test_expected_with_basis_labels():
    hist = [{"weekday": 5, "value": 0.2}, {"weekday": 5, "value": 0.22}, {"weekday": 1, "value": 0.9}]
    assert drift.expected_with_basis(hist, 5, 0.9) == (pytest.approx(0.21), "same_weekday:2")
    assert drift.expected_with_basis(hist, 2, 0.9) == (pytest.approx(0.22), "recent:3")
    assert drift.expected_with_basis(hist[:1], 2, 0.9) == (0.9, "baseline")
    assert drift.expected_with_basis([], 2, None) == (None, "none")


def test_rare_field_detection():
    assert drift.is_rare(baseline=0.014, expected=None)
    assert drift.is_rare(baseline=0.9, expected=0.02)  # expectation wins
    assert not drift.is_rare(baseline=0.5, expected=None)
    assert not drift.is_rare(baseline=None, expected=None)
    assert not drift.is_rare(baseline=0.0, expected=None)  # zero is "gone", not "rare"
