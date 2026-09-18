"""Tests for eventlex.discovery.feedback — scoring published bindings from consumer outcomes.

Contract under test:
  - outcome_score is a pure, deterministic ladder (drift-guard: change the module docstring's
    table and this test together).
  - LOW_WATER is exactly the ladder's "never matched" floor — the outcome_low proposal trigger
    and the ladder's bottom rung must move together.
  - run() sources outcome facts through a pluggable OutcomeSource (eventlex.discovery.outcomes)
    rather than reading any hunt-specific run/finding tables directly; a binding used by several
    consumer versions takes the MAX score across them.
  - without a real OutcomeSource configured, NullOutcomeSource answers "no opinion" for every
    consumer and the job leaves every outcome_score untouched, recording a note instead of a
    fabricated score.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from eventlex.discovery import feedback
from eventlex.discovery.outcomes import (
    NullOutcomeSource,
    OutcomeSource,
    OutcomeStats,
    outcome_source_from_env,
)

# ── the deterministic ladder ───────────────────────────────────────────────────


def test_outcome_score_ladder():
    # Not enough history → no judgment.
    assert (
        feedback.outcome_score(
            runs=feedback.MIN_RUNS - 1, zero_candidate_runs=0, findings=5, non_benign=2, confirmed_tp=1
        )
        is None
    )
    # Every run matched nothing → the "looked right, never matched" floor.
    assert (
        feedback.outcome_score(runs=10, zero_candidate_runs=10, findings=0, non_benign=0, confirmed_tp=0)
        == 0.25
    )
    # Candidates flow but detection never yields findings.
    assert (
        feedback.outcome_score(runs=10, zero_candidate_runs=3, findings=0, non_benign=0, confirmed_tp=0)
        == 0.40
    )
    # Findings, all benign — noise.
    assert (
        feedback.outcome_score(runs=10, zero_candidate_runs=0, findings=8, non_benign=0, confirmed_tp=0)
        == 0.50
    )
    # Non-benign findings.
    assert (
        feedback.outcome_score(runs=10, zero_candidate_runs=0, findings=8, non_benign=3, confirmed_tp=0)
        == 0.70
    )
    # Analyst-confirmed true positive outranks everything.
    assert (
        feedback.outcome_score(runs=10, zero_candidate_runs=0, findings=8, non_benign=3, confirmed_tp=1)
        == 0.90
    )


def test_outcome_low_water_matches_zero_match_floor():
    # The proposal trigger and the ladder's floor must move together — an outcome_low flag fires
    # exactly for the never-matched case today.
    assert feedback.LOW_WATER == 0.25


# ── outcomes.py: the pluggable source ─────────────────────────────────────────


def test_outcome_source_from_env_defaults_to_null(monkeypatch):
    monkeypatch.delenv("EVENTLEX_OUTCOME_SOURCE", raising=False)
    assert isinstance(outcome_source_from_env(), NullOutcomeSource)
    monkeypatch.setenv("EVENTLEX_OUTCOME_SOURCE", "null")
    assert isinstance(outcome_source_from_env(), NullOutcomeSource)


def test_outcome_source_from_env_loads_a_dotted_class(monkeypatch):
    monkeypatch.setenv("EVENTLEX_OUTCOME_SOURCE", "tests.test_discovery_feedback:_EchoOutcomeSource")
    source = outcome_source_from_env()
    assert isinstance(source, _EchoOutcomeSource)


def test_outcome_source_from_env_rejects_a_non_source_class(monkeypatch):
    monkeypatch.setenv("EVENTLEX_OUTCOME_SOURCE", "tests.test_discovery_feedback:_NotASource")
    with pytest.raises(TypeError):
        outcome_source_from_env()


def test_outcome_source_from_env_rejects_a_malformed_path(monkeypatch):
    monkeypatch.setenv("EVENTLEX_OUTCOME_SOURCE", "not-a-dotted-path")
    with pytest.raises(ValueError):
        outcome_source_from_env()


class _EchoOutcomeSource(OutcomeSource):
    async def stats(self, consumer_kind, consumer_id, consumer_version, window_days):
        return None


class _NotASource:
    pass


class _FixedOutcomeSource(OutcomeSource):
    """Scripted per-(consumer) answers for feedback.run() integration tests."""

    def __init__(self, by_consumer: dict[tuple[str, str, str], OutcomeStats | None]):
        self.by_consumer = by_consumer
        self.calls: list[tuple[str, str, str, int]] = []

    async def stats(self, consumer_kind, consumer_id, consumer_version, window_days):
        self.calls.append((consumer_kind, consumer_id, consumer_version, window_days))
        return self.by_consumer.get((consumer_kind, consumer_id, consumer_version))


# ── run(): usage → consumer stats → scored bindings ───────────────────────────

_USAGE_ROW = {
    "binding_table": "event_bindings",
    "binding_id": "eb-1",
    "consumer_kind": "detector",
    "consumer_id": "impossible_travel",
    "consumer_version": "v3",
    "asset_id": "fake:idp",
}


async def _fake_fetchval(query: str, *args: Any) -> Any:
    if "INSERT INTO ontology.discovery_runs" in query:
        return "run-1"
    if "UPDATE ontology.event_bindings" in query or "UPDATE ontology.field_bindings" in query:
        return 1
    if "INSERT INTO ontology.change_proposals" in query:
        return 1
    return None


def _run_feedback(monkeypatch, source: OutcomeSource, usage_rows: list[dict]):
    monkeypatch.setattr(feedback, "fetch", AsyncMock(return_value=usage_rows))
    monkeypatch.setattr(feedback, "fetchval", AsyncMock(side_effect=_fake_fetchval))
    monkeypatch.setattr(feedback, "execute", AsyncMock(return_value="UPDATE 1"))
    return asyncio.run(feedback.run({}, source=source))


def test_run_scores_a_binding_from_its_single_using_consumer(monkeypatch):
    source = _FixedOutcomeSource(
        {
            ("detector", "impossible_travel", "v3"): OutcomeStats(
                runs=10, zero_candidate_runs=10, findings=0, non_benign=0, confirmed_tp=0
            )
        }
    )
    summary = _run_feedback(monkeypatch, source, [_USAGE_ROW])
    assert summary["bindings_seen"] == 1
    assert summary["scores_updated"] == 1
    assert summary["outcome_low_flagged"] == 1  # score 0.25 <= LOW_WATER
    assert "note" not in summary
    assert source.calls == [("detector", "impossible_travel", "v3", feedback.WINDOW_DAYS)]


def test_run_takes_the_max_score_across_using_consumers(monkeypatch):
    other_row = {**_USAGE_ROW, "consumer_id": "banking_v3", "consumer_version": "v9"}
    source = _FixedOutcomeSource(
        {
            ("detector", "impossible_travel", "v3"): OutcomeStats(
                runs=10, zero_candidate_runs=10, findings=0, non_benign=0, confirmed_tp=0
            ),  # 0.25
            ("detector", "banking_v3", "v9"): OutcomeStats(
                runs=10, zero_candidate_runs=0, findings=8, non_benign=3, confirmed_tp=1
            ),  # 0.90
        }
    )
    fetchval_mock = AsyncMock(side_effect=_fake_fetchval)
    monkeypatch.setattr(feedback, "fetch", AsyncMock(return_value=[_USAGE_ROW, other_row]))
    monkeypatch.setattr(feedback, "fetchval", fetchval_mock)
    monkeypatch.setattr(feedback, "execute", AsyncMock(return_value="UPDATE 1"))
    summary = asyncio.run(feedback.run({}, source=source))
    assert summary["bindings_seen"] == 1  # same binding, two using consumers
    assert summary["outcome_low_flagged"] == 0  # the max (0.90) wins, not the min
    update_calls = [c for c in fetchval_mock.await_args_list if "UPDATE ontology.event_bindings" in c.args[0]]
    assert update_calls and update_calls[0].args[1] == "eb-1" and update_calls[0].args[2] == 0.90


def test_run_with_no_history_leaves_the_score_untouched(monkeypatch):
    source = _FixedOutcomeSource({})  # every consumer version: None (not enough history)
    fetchval_mock = AsyncMock(side_effect=_fake_fetchval)
    monkeypatch.setattr(feedback, "fetch", AsyncMock(return_value=[_USAGE_ROW]))
    monkeypatch.setattr(feedback, "fetchval", fetchval_mock)
    monkeypatch.setattr(feedback, "execute", AsyncMock(return_value="UPDATE 1"))
    summary = asyncio.run(feedback.run({}, source=source))
    assert summary["scores_updated"] == 0
    assert summary["outcome_low_flagged"] == 0
    assert not any("UPDATE ontology.event_bindings" in c.args[0] for c in fetchval_mock.await_args_list)


def test_run_without_a_configured_source_scores_nothing_and_notes_why(monkeypatch):
    summary = _run_feedback(monkeypatch, NullOutcomeSource(), [_USAGE_ROW])
    assert summary["scores_updated"] == 0
    assert summary["outcome_low_flagged"] == 0
    assert "note" in summary and "no outcome source" in summary["note"]


def test_run_default_source_is_null_when_unconfigured(monkeypatch):
    monkeypatch.delenv("EVENTLEX_OUTCOME_SOURCE", raising=False)
    monkeypatch.setattr(feedback, "fetch", AsyncMock(return_value=[_USAGE_ROW]))
    monkeypatch.setattr(feedback, "fetchval", AsyncMock(side_effect=_fake_fetchval))
    monkeypatch.setattr(feedback, "execute", AsyncMock(return_value="UPDATE 1"))
    summary = asyncio.run(feedback.run({}))
    assert "note" in summary
