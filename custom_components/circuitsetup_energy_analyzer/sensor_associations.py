"""Bounded, independent evidence from device transitions and measured loads."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from dataclasses import astuple, dataclass
from math import isfinite
from statistics import median
from typing import Any

from .const import DOMAIN
from .nilm import score_nilm_helper_candidate
from .watch_context import _RUNNING, STATUS_OPTIONS, status_value

MAX_ENTITIES = 1024
MAX_PAIRS = 1024
MAX_DELAY = 300
RETENTION = 30 * 86400
DOMAINS = {
    "switch",
    "binary_sensor",
    "light",
    "fan",
    "cover",
    "climate",
    "input_boolean",
    "input_select",
    "sensor",
}


def discover(states, registry, excluded):
    """Take one inventory at startup. Never subscribe to the global event stream."""
    ids = []
    for state in states:
        entity = state.entity_id
        domain = entity.partition(".")[0]
        if domain not in DOMAINS or entity in excluded:
            continue
        entry = registry.get(entity)
        attrs = state.attributes
        if (
            getattr(entry, "entity_category", None)
            or getattr(entry, "disabled_by", None)
            or getattr(entry, "platform", None)
            in {DOMAIN, "template", "group", "threshold", "trend", "derivative"}
            or attrs.get("entity_id")
            or attrs.get("unit_of_measurement")
            or attrs.get("device_class")
            in {
                "power",
                "energy",
                "current",
                "voltage",
                "connectivity",
                "battery",
                "problem",
            }
        ):
            continue
        if domain in {"sensor", "input_select"} and not (
            status_value(state.state) in STATUS_OPTIONS
            or any(
                status_value(str(v)) in STATUS_OPTIONS
                for v in attrs.get("options") or ()
            )
        ):
            continue
        ids.append(entity)
    ids.sort()
    return tuple(ids[:MAX_ENTITIES]), max(0, len(ids) - MAX_ENTITIES)


def activity(state) -> bool | None:
    if (
        state is None
        or state.attributes.get("restored")
        or state.state in {"unavailable", "unknown", ""}
    ):
        return None
    domain = state.entity_id.partition(".")[0]
    if domain == "cover":
        if state.state in {"opening", "closing"}:
            return True
        return False if state.state in {"open", "closed"} else None
    raw = state.attributes.get("hvac_action") if domain == "climate" else state.state
    value = status_value(str(raw))
    if domain == "climate" and value in {"fan", "defrosting", "drying"}:
        return True
    return value in _RUNNING if value in STATUS_OPTIONS else None


def transition(old, new) -> bool | None:
    before, after = activity(old), activity(new)
    return after if before is not None and before != after else None


@dataclass(slots=True)
class Run:
    start: float
    before: float
    delta: float
    window: float
    var: float | None
    end: float | None = None
    since: float = 0
    until: float | None = None


def compatible(a: float, b: float) -> bool:
    return abs(a - b) <= max(2, 0.15 * max(a, b))


def _spread(values, center):
    return median(abs(v - center) for v in values)


def _score(key, entity, events, runs, now):
    """Match each physical start at most once per proposed relationship."""
    if len(events) < 5 or len(runs) < 5:
        return []
    times = [t for t, _ in events]
    groups = []
    for run in runs:
        left = bisect_left(times, max(run.since, run.start - MAX_DELAY))
        right = bisect_right(times, run.start + run.window)
        if run.until is not None:
            right = min(right, bisect_left(times, run.until))
        for stamp, active in events[left:right]:
            lag = run.start - stamp
            delayed = lag > run.window
            for group in groups:
                first, initial, direction = group[0]
                if (
                    active == direction
                    and compatible(run.delta, first.delta)
                    and delayed == (first.start - initial > first.window)
                    and abs(lag - (first.start - initial)) <= max(5, run.window)
                ):
                    if group[-1][0] is not run and group[-1][1] < stamp:
                        group.append((run, stamp, active))
                    break
            else:
                if len(groups) < 64:
                    groups.append([(run, stamp, active)])
    candidates = []
    for group in groups:
        if len(group) < 5:
            continue
        last, stamp, active = group[-1]
        watts = median(r.delta for r, _, _ in group)
        lags = [r.start - t for r, t, _ in group]
        lag = median(lags)
        # Compare only the time span retained on both sides of the match.
        since = max(times[0] + lag, runs[0].start) - last.window
        attempts = sum(on == active and t + lag >= since for t, on in events)
        similar = [r for r in runs if r.start >= since and compatible(r.delta, watts)]
        matched = len(group)
        precision = matched / max(matched, attempts)
        coverage = matched / max(matched, len(similar))
        if min(coverage, precision) < 0.6:
            continue
        durations = [r.end - r.start for r, _, _ in group if r.end]
        # Only the transition immediately following this signal can close it.
        # An earlier OFF or one belonging to another cycle proves nothing.
        stops = 0
        for run, signal, _ in group:
            index = bisect_right(times, signal)
            if not run.end or index == len(events):
                continue
            stop, state = events[index]
            if (
                state != active
                and (run.until is None or stop < run.until)
                and abs(stop + lag - run.end) <= run.window
            ):
                stops += 1
        # An unrelated time window catches periodic coincidences on busy circuits.
        lag_spread = _spread(lags, lag)
        tolerance = min(10, max(1, 2 * lag_spread))
        controls = sum(
            any(abs(r.start - t - lag - 45) <= tolerance for r in similar)
            for _, t, _ in group
        )
        confidence = score_nilm_helper_candidate(coverage, precision, lag_spread)
        confidence *= 1 - controls / matched
        confidence *= 1 - _spread([r.delta for r, _, _ in group], watts) / watts
        reactive = [r.var for r, _, _ in group if r.var is not None]
        if len(reactive) >= 5 and _spread(reactive, median(reactive)) > max(
            10, watts / 3
        ):
            confidence *= 0.8
        if confidence < 0.70 or now - last.start > RETENTION:
            continue
        sustained = stops >= 0.8 * matched
        if not active:
            kind = "inverse"
        elif lag > last.window:
            kind = "delayed"
        elif sustained:
            kind = "momentary" if entity.startswith("cover.") else "sustained"
        else:
            kind = "associated"
        candidates.append(
            {
                "circuit_id": key,
                "entity_id": entity,
                "matches": matched,
                "observations": max(attempts, matched),
                "relationship": kind,
                "watts": round(watts, 2),
                "lag": round(lag, 2),
                "duration": round(median(durations), 1) if durations else None,
                "confidence": round(confidence, 3),
                "assist": matched >= 10 and confidence >= 0.9 and sustained and active,
                "evidence": {
                    "signal": stamp,
                    "start": last.start,
                    "end": last.end,
                    "before": last.before,
                    "after": last.before + last.delta,
                },
            }
        )
    # Do not interpret the opposite half of the same cycle as another appliance.
    selected = []
    for item in sorted(
        candidates,
        key=lambda c: (
            c["relationship"] in {"associated", "inverse"},
            -c["confidence"],
            abs(c["lag"]),
        ),
    ):
        if not any(compatible(row["watts"], item["watts"]) for row in selected):
            selected.append(item)
    return selected


class Learner:
    """Owned by one serialized worker. No HA objects or existing NILM state."""

    def __init__(self):
        self.signals = defaultdict(lambda: deque(maxlen=64))
        self.runs = defaultdict(lambda: deque(maxlen=256))
        self.recent_signals = deque(maxlen=512)
        self.recent_runs = deque(maxlen=512)
        self.pairs = {}
        self._saturated = False
        self.dirty = set()
        self.evaluations = 0
        self.busy_skipped = 0

    def _pair(self, key, entity, now):
        pair = (key, entity)
        if pair not in self.pairs and len(self.pairs) >= MAX_PAIRS:
            # No slots can free up until the current batch is scored.
            if self._saturated:
                return
            victim = next((p for p, rows in self.pairs.items() if not rows), None)
            if victim is None:
                victim = next(
                    (
                        p
                        for p, rows in self.pairs.items()
                        if all(r["evidence"]["start"] < now - RETENTION for r in rows)
                    ),
                    None,
                )
            if victim is None:
                self._saturated = True
                return
            self.pairs.pop(victim)
            self.dirty.discard(victim)
        self.pairs.setdefault(pair, [])
        self.dirty.add(pair)

    def signal(self, entity, stamp, active):
        events = self.signals[entity]
        if events and stamp <= events[-1][0]:
            return
        events.append((stamp, active))
        self.recent_signals.append((stamp, entity))
        for start, key, window in reversed(self.recent_runs):
            if stamp - start > 30:
                break
            if -MAX_DELAY <= stamp - start <= window:
                self._pair(key, entity, stamp)
        self.dirty.update(pair for pair in self.pairs if pair[1] == entity)

    def step(self, key, stamp, before, delta, window=10, var=None, since=0):
        runs = self.runs[key]
        if delta > 0:
            runs.append(Run(stamp, before, delta, window, var, since=since))
            self.recent_runs.append((stamp, key, window))
            for signal, entity in reversed(self.recent_signals):
                if stamp - signal > MAX_DELAY:
                    break
                if signal >= since and signal - stamp <= window:
                    self._pair(key, entity, stamp)
        else:
            for run in reversed(runs):
                if (
                    run.end is None
                    and run.start < stamp
                    and compatible(-delta, run.delta)
                ):
                    run.end = stamp
                    break
        self.dirty.update(pair for pair in self.pairs if pair[0] == key)

    def gap(self, key, until=None):
        # Do not pair a stop across an outage.
        for run in self.runs[key]:
            if run.end is None:
                run.end = 0
            if until is not None and run.until is None:
                run.until = until
        self.recent_runs = deque(
            (r for r in self.recent_runs if r[1] != key), maxlen=512
        )

    def forget(self, key):
        self.gap(key)
        self.runs.pop(key, None)
        for pair in tuple(self.pairs):
            if pair[0] == key:
                del self.pairs[pair]
                self.dirty.discard(pair)

    def candidates(self, now):
        for key, entity in self.dirty:
            signals, starts = self.signals[entity], self.runs[key]
            # A dense five-minute window is both ambiguous and expensive to
            # cross-match. Abstain until the input quiets down.
            if (len(starts) > 20 and starts[-21].start >= now - MAX_DELAY) or (
                len(signals) > 40 and signals[-41][0] >= now - MAX_DELAY
            ):
                self.pairs[key, entity] = []
                self.busy_skipped += 1
                continue
            events = [e for e in signals if e[0] >= now - RETENTION]
            runs = [r for r in starts if r.start >= now - RETENTION]
            self.pairs[key, entity] = _score(key, entity, events, runs, now)
            self.evaluations += 1
        self.dirty.clear()
        self._saturated = False
        return [
            r
            for group in self.pairs.values()
            for r in group
            if now - r["evidence"]["start"] <= RETENTION
        ]

    def results(self, now, mains=frozenset()):
        return self.rank(self.candidates(now), mains)

    @staticmethod
    def rank(candidates, mains):
        """Rank only eligible matches, keeping cached evidence immutable."""
        rows = [dict(r) for r in candidates]
        # Stable, staggered schedules can give every appliance the same score.
        # Prefer a close on/off match. Preserve near ties as review-only evidence.
        rows.sort(
            key=lambda r: (
                r["circuit_id"] in mains,
                -r["confidence"],
                abs(r["lag"]),
                -r["matches"],
                r["entity_id"],
            )
        )
        by_circuit = defaultdict(list)
        branches = defaultdict(list)
        for row in rows:
            key, entity = row["circuit_id"], row["entity_id"]
            if key in mains and any(
                compatible(r["watts"], row["watts"])
                and abs(r["evidence"]["start"] - row["evidence"]["start"]) <= 10
                for r in branches[entity]
            ):
                continue
            candidates = by_circuit[key]
            if len(candidates) >= 16:
                continue
            other = next(
                (r for r in candidates if compatible(r["watts"], row["watts"])), None
            )
            if other:
                if other["confidence"] - row["confidence"] >= 0.1 or abs(
                    other["lag"]
                ) + 5 <= abs(row["lag"]):
                    continue
                other["assist"] = row["assist"] = False
            candidates.append(row)
            if key not in mains:
                branches[entity].append(row)
        return [r for group in by_circuit.values() for r in group]

    def snapshot(self, now):
        """Persist bounded transition evidence only for participating pairs."""
        cutoff = now - RETENTION
        pairs = [
            (key, entity)
            for key, entity in self.pairs
            if self.signals[entity]
            and self.signals[entity][-1][0] >= cutoff
            and self.runs[key]
            and self.runs[key][-1].start >= cutoff
        ]
        return {
            "signals": {
                entity: [e for e in self.signals[entity] if e[0] >= cutoff]
                for entity in {entity for _, entity in pairs}
            },
            "runs": {
                key: [astuple(r) for r in self.runs[key] if r.start >= cutoff]
                for key in {key for key, _ in pairs}
            },
            "pairs": pairs,
        }

    def restore(self, data: dict[str, Any], keys, entities, now):
        for key, entity in data.get("pairs", [])[:MAX_PAIRS]:
            if key not in keys or entity not in entities:
                continue
            if entity not in self.signals:
                for t, active in data["signals"][entity][-64:]:
                    if type(active) is bool and now - RETENTION <= t <= now:
                        self.signals[entity].append((t, active))
            if key not in self.runs:
                for values in data["runs"][key][-256:]:
                    if not all(v is None or isfinite(v) for v in values):
                        continue
                    run = Run(*values)
                    if now - RETENTION <= run.start <= now and run.delta > 0:
                        self.runs[key].append(run)
                self.gap(key, now)
            self._pair(key, entity, now)
