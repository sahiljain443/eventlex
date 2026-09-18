"""Pure drift arithmetic for re-verification — no I/O, unit-tested.

Naive day-over-day drift checks are dominated by sampling artifacts:
comparing today's coverage against yesterday's stored number, over a small
fixed-size sample of recent events, uses a denominator whose event-type mix
can change minute to minute on a busy source. Many sources also vary by day
of week by design — weekly seasonality, e.g. workforce tools going quiet on
weekends — so comparing a weekend measurement against a weekday one can look
like a collapse when nothing actually changed.

The rules here fix that at the arithmetic level:

  expected_value()   same-weekday median over recent weeks, then recent
                     median, then the publish-time baseline — never
                     "yesterday's number".
  evaluate_field()   drift needs a real denominator AND both an absolute and
                     a relative collapse against the expectation.
  js_distance()      Jensen–Shannon distance between two shape compositions;
                     a sample whose event-type mix differs materially from the
                     previous sweep's cannot be judged for field coverage on
                     an asset that has no event-binding families.
  STREAK_TO_FLAG     one drifted sweep is a suspicion; two in a row is a flag.
"""

from __future__ import annotations

import math
import re
from statistics import median
from typing import Any

# History windows
WEEKDAY_HISTORY_WEEKS = 5  # same-weekday points considered
MIN_SAME_WEEKDAY_POINTS = 2  # need ≥2 same-weekday points to trust them
MIN_RECENT_POINTS = 3  # else need ≥3 recent points for a plain median
RECENT_POINTS = 7

# Field-coverage drift
MIN_DENOMINATOR = 20  # fewer events than this → inconclusive
DRIFT_ABS_DROP = 0.20  # absolute coverage points below expectation
DRIFT_REL_FLOOR = 0.70  # AND below 70% of expectation
STREAK_TO_FLAG = 2  # consecutive drifted sweeps before a proposal
SUSPECT_DAYS = 3  # daily re-sweeps after a first drift

# Asset volume / composition gates
LOW_VOLUME_RATIO = 0.25  # today < 25% of same-weekday expectation
COMPOSITION_MAX_JS = 0.30  # JS distance above this = different population
COMPOSITION_TOP_N = 10

# Rare fields (for example, a threat-intel match present on a small fraction
# of a percent of a high-volume feed) cannot be measured from a small
# fixed-size sample — expected presence rounds to a couple of events, so a
# sample reads 0% most days. Below this baseline the sweep measures presence
# with a server-side count probe (`field=*` / `@field:*`) over the whole
# window instead of the sample.
RARE_FIELD_FLOOR = 0.05


def is_rare(baseline: float | None, expected: float | None) -> bool:
    ref = expected if expected is not None else baseline
    return ref is not None and 0 < ref < RARE_FIELD_FLOOR


# Hostname / address shapes that must never be persisted as a "shape" value.
# Dotted tokens are NOT rejected wholesale — event types are dotted too
# (app.oauth2.as.token.grant) — only EC2-style names, domain suffixes, IPv4.
_HOSTISH_RE = re.compile(
    r"^(ip-\d|\d{1,3}(\.\d{1,3}){3}$)"
    r"|\.(internal|local|localdomain|com|net|org|io|co|dev|cloud|aws)$",
    re.IGNORECASE,
)
_UUIDISH_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.IGNORECASE)


def expected_with_basis(
    history: list[dict[str, Any]], weekday: int, fallback: float | None
) -> tuple[float | None, str]:
    """Expected coverage/volume for `weekday` given measurement history, plus
    a basis label the plain-language explanation can name:
      'same_weekday:N' | 'recent:N' | 'baseline' | 'none'.

    history: [{weekday: int, value: float}] newest first (any order works).
      1. median of same-weekday values (≥ MIN_SAME_WEEKDAY_POINTS)
      2. median of the RECENT_POINTS most recent values (≥ MIN_RECENT_POINTS)
      3. fallback (publish-time baseline), possibly None
    """
    pts = [h for h in history if h.get("value") is not None]
    same_day = [float(h["value"]) for h in pts if h.get("weekday") == weekday][:WEEKDAY_HISTORY_WEEKS]
    if len(same_day) >= MIN_SAME_WEEKDAY_POINTS:
        return float(median(same_day)), f"same_weekday:{len(same_day)}"
    recent = [float(h["value"]) for h in pts[:RECENT_POINTS]]
    if len(recent) >= MIN_RECENT_POINTS:
        return float(median(recent)), f"recent:{len(recent)}"
    if fallback is not None:
        return float(fallback), "baseline"
    return None, "none"


def expected_value(history: list[dict[str, Any]], weekday: int, fallback: float | None) -> float | None:
    return expected_with_basis(history, weekday, fallback)[0]


def evaluate_field(expected: float | None, measured: float, denominator: int) -> str:
    """'ok' | 'drift' | 'inconclusive' for one field-binding measurement."""
    if denominator < MIN_DENOMINATOR:
        return "inconclusive"
    if measured <= 0:
        return "drift"
    if expected is None:
        return "ok"  # first measurement establishes the baseline
    if measured < expected - DRIFT_ABS_DROP and measured < expected * DRIFT_REL_FLOOR:
        return "drift"
    return "ok"


def volume_is_low(expected: float | None, measured: int | None) -> bool:
    """True when today's volume is a fraction of the same-weekday expectation
    (a starved feed changes the event mix; field drift must not be judged)."""
    if expected is None or measured is None or expected <= 0:
        return False
    return measured < expected * LOW_VOLUME_RATIO


def next_streak(verdict: str, current: int) -> int:
    if verdict == "drift":
        return int(current) + 1
    if verdict == "ok":
        return 0
    return int(current)  # inconclusive leaves the streak untouched


def js_distance(p: dict[str, float], q: dict[str, float]) -> float:
    """Jensen–Shannon distance (base 2, range 0..1) between two share maps.
    Missing keys count as zero. Empty inputs → 0.0 (no evidence of change)."""
    if not p or not q:
        return 0.0
    keys = set(p) | set(q)
    ps = sum(p.values()) or 1.0
    qs = sum(q.values()) or 1.0

    def _kl(a: dict[str, float], asum: float, m: dict[str, float]) -> float:
        total = 0.0
        for k in keys:
            av = a.get(k, 0.0) / asum
            if av > 0:
                total += av * math.log2(av / m[k])
        return total

    m = {k: 0.5 * (p.get(k, 0.0) / ps + q.get(k, 0.0) / qs) for k in keys}
    div = 0.5 * _kl(p, ps, m) + 0.5 * _kl(q, qs, m)
    return math.sqrt(max(0.0, min(1.0, div)))


def composition_shifted(previous: dict[str, Any] | None, current: dict[str, Any] | None) -> bool:
    """Compare two composition records {field, shares}. Different fields or
    a JS distance above the gate → the sample describes a different mix."""
    if not previous or not current:
        return False
    if previous.get("field") != current.get("field"):
        return True
    return js_distance(previous.get("shares") or {}, current.get("shares") or {}) > COMPOSITION_MAX_JS


def _value_looks_like_event_type(v: str) -> bool:
    if len(v) > 64 or "@" in v or _HOSTISH_RE.search(v) or _UUIDISH_RE.match(v):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9_.:/ -]+", v))


def composition_of(
    stats: dict[str, dict[str, Any]],
    events: list[dict[str, Any]],
    *,
    sensitive: Any,
    shape_of: Any,
    prefer: str | None = None,
) -> dict[str, Any]:
    """Shape composition of a sample: {field, shares:{value: share}} over the
    most enum-like, non-sensitive field (or `prefer` when present). Values
    that don't look like event-type tokens are excluded so no PII-shaped
    value is ever persisted in asset_measurements.

    `sensitive(path) -> bool` and `shape_of(event, field) -> str|None` are
    injected (redactor / profiling) to keep this module I/O- and import-free.
    """
    field = None
    if prefer and prefer in stats:
        field = prefer
    else:
        best: tuple[float, str] | None = None
        for path, st in stats.items():
            if st.get("high_cardinality") or st.get("type") != "string" or sensitive(path):
                continue
            distinct = st.get("distinct")
            if not isinstance(distinct, int) or not (2 <= distinct <= 50):
                continue
            if float(st.get("coverage") or 0) < 0.5:
                continue
            score = float(st["coverage"]) * 10 - distinct * 0.05
            if best is None or score > best[0]:
                best = (score, path)
        field = best[1] if best else None
    if not field or not events:
        return {}
    tally: dict[str, int] = {}
    for ev in events:
        v = shape_of(ev, field)
        if v is not None and _value_looks_like_event_type(str(v)):
            tally[str(v)] = tally.get(str(v), 0) + 1
    if not tally:
        return {}
    total = sum(tally.values())
    top = sorted(tally.items(), key=lambda kv: -kv[1])[:COMPOSITION_TOP_N]
    return {"field": field, "shares": {k: round(n / total, 4) for k, n in top}}
