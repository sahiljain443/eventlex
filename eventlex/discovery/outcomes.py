"""Pluggable link between a binding and how the consumers built on it performed in production.

``eventlex`` records *usage* itself (``ontology.binding_usage``, written whenever a consumer pins
the ontology) but does not own a detection-run or finding store — that lives in whatever
application consumes the ontology. :mod:`eventlex.discovery.feedback` asks an :class:`OutcomeSource`
for aggregate outcome facts per consumer version and scores bindings from the answer.

The default, :class:`NullOutcomeSource`, answers "no history" for everything: without a real
backing store there is nothing honest to report, and the feedback job must never fabricate a
score. Point ``EVENTLEX_OUTCOME_SOURCE`` at your own implementation to turn scoring on.
"""

from __future__ import annotations

import importlib
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class OutcomeStats:
    """Aggregate outcome facts for one (consumer_kind, consumer_id, consumer_version) over a
    window.

    ``runs`` / ``zero_candidate_runs`` describe how often the consumer ran and how often that run
    matched nothing at all; ``findings`` / ``non_benign`` / ``confirmed_tp`` describe what came out
    the other end of whatever triage the consumer's findings went through.
    """

    runs: int
    zero_candidate_runs: int
    findings: int
    non_benign: int
    confirmed_tp: int


class OutcomeSource(ABC):
    """Implement this against your own detection-run / finding store and register it via
    ``EVENTLEX_OUTCOME_SOURCE``, or pass an instance directly to ``feedback.run(source=...)``."""

    @abstractmethod
    async def stats(
        self,
        consumer_kind: str,
        consumer_id: str,
        consumer_version: str | None,
        window_days: int,
    ) -> OutcomeStats | None:
        """Outcome facts for this consumer version over the last ``window_days``, or ``None`` when
        there is not enough history to judge it yet. ``None`` must never be read as zero — the
        caller treats it as "no opinion", not as "never matched"."""


class NullOutcomeSource(OutcomeSource):
    """No backing store configured: every consumer version is "no opinion yet"."""

    async def stats(
        self,
        consumer_kind: str,
        consumer_id: str,
        consumer_version: str | None,
        window_days: int,
    ) -> OutcomeStats | None:
        return None


def outcome_source_from_env() -> OutcomeSource:
    """Build the ``OutcomeSource`` named by ``EVENTLEX_OUTCOME_SOURCE``.

    ``"null"`` (the default, also used when the variable is unset) selects :class:`NullOutcomeSource`.
    Anything else must be a dotted ``package.module:ClassName`` path to a zero-argument
    ``OutcomeSource`` subclass constructor.
    """
    raw = (os.environ.get("EVENTLEX_OUTCOME_SOURCE") or "null").strip()
    if raw.lower() == "null":
        return NullOutcomeSource()
    module_path, _, class_name = raw.partition(":")
    if not module_path or not class_name:
        raise ValueError(f"EVENTLEX_OUTCOME_SOURCE={raw!r} must be 'null' or 'package.module:ClassName'")
    module = importlib.import_module(module_path)
    cls = getattr(module, class_name)
    instance = cls()
    if not isinstance(instance, OutcomeSource):
        raise TypeError(f"EVENTLEX_OUTCOME_SOURCE={raw!r} is not an OutcomeSource")
    return instance
