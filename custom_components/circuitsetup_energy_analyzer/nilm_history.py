"""Bounded historical NILM evaluation against independently metered circuits."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import isfinite
from statistics import median
from typing import Any

from .nilm import (
    NilmEdge,
    NilmEdgeDetector,
    nilm_signature_fingerprint,
    pair_nilm_sessions_for_signatures,
    recurring_signature_groups,
    retain_established_patterns,
)
from .normalize import NormalizedCircuitSample

Step = tuple[datetime, str, float]
Power = tuple[datetime, float]
_WINDOW = timedelta(seconds=15)
_SYNC = timedelta(seconds=6)


@dataclass(frozen=True)
class ScalePeriod:
    """Independent high-load observations supporting one approximate CT ratio."""

    first: datetime
    last: datetime
    ratio: float
    observed: float
    count: int


def stable_steps(rows: list[Power], *, minimum_w: float = 50) -> list[Power]:
    """Require two stable readings on either side, excluding stale gaps."""
    result = []
    for i in range(2, len(rows) - 1):
        before, prev, now, after = rows[i - 2 : i + 2]
        if any(
            not 0 < (b[0] - a[0]).total_seconds() <= 17
            for a, b in ((before, prev), (prev, now), (now, after))
        ):
            continue
        low, left, right, high = before[1], prev[1], now[1], after[1]
        change = (right + high - low - left) / 2
        if (
            change >= minimum_w
            and right - left >= 0.55 * change
            and min(right, high) - max(low, left) >= 0.5 * change
            and max(abs(left - low), abs(high - right)) <= max(30, 0.35 * change)
        ):
            result.append((now[0], change))
    return result


def _isolated(steps: list[Step]) -> dict[int, Step]:
    return {
        i: step
        for i, step in enumerate(steps)
        if (not i or step[0] - steps[i - 1][0] > _WINDOW)
        and (i + 1 == len(steps) or steps[i + 1][0] - step[0] > _WINDOW)
    }


def scale_periods(steps: list[Step], mains: list[Power]) -> list[ScalePeriod]:
    """Require six consecutive isolated high-power changes near a known ratio.

    This is a diagnostic, not proof of CT calibration. Never change meter gains.
    """
    times = [t for t, _ in mains]
    runs: list[list[tuple[datetime, float, float]]] = []
    for t, _, watts in _isolated(steps).values():
        if watts < 500:
            continue
        lo = bisect_left(times, t - _SYNC)
        if bisect_right(times, t + _SYNC) - lo != 1:
            continue
        observed = mains[lo][1] / watts
        ratio = min((0.5, 1.0, 2.0), key=lambda x: abs(observed - x))
        if not isfinite(observed) or abs(observed / ratio - 1) > 0.15:
            continue
        if not runs or runs[-1][-1][1] != ratio:
            runs.append([])
        runs[-1].append((t, ratio, observed))
    confirmed = []
    for run in runs:
        if len(run) < 6:
            continue
        if confirmed and confirmed[-1][0][1] == run[0][1]:
            confirmed[-1].extend(run)
        else:
            confirmed.append(run)
    return [
        ScalePeriod(
            run[0][0], run[-1][0], run[0][1], median(r[2] for r in run), len(run)
        )
        for run in confirmed
    ]


def scale_at(t: datetime, periods: list[ScalePeriod]) -> float | None:
    """Quarantine the uncertain interval between incompatible observations."""
    if not periods:
        return 1.0
    for i, period in enumerate(periods):
        if i and t < period.first:
            return None
        if t <= period.last:
            return period.ratio
    return periods[-1].ratio


def correct_sample(
    sample: NormalizedCircuitSample, ratio: float
) -> NormalizedCircuitSample:
    """Reproduce gain corrections where harmonic watts already had the right scale."""
    if ratio == 1:
        return sample
    fields = (
        "real_power",
        "raw_real_power",
        "current",
        "apparent_power",
        "reactive_power",
        "leg_a_real_power",
        "leg_b_real_power",
        "leg_a_current",
        "leg_b_current",
        "max_leg_current",
        "peak_current",
    )
    changes = {
        k: value / ratio for k in fields if (value := getattr(sample, k)) is not None
    }
    return replace(
        sample,
        **changes,
        refinement_readings=tuple(
            (key, entity, value / ratio if key.endswith("current") else value, stamp)
            for key, entity, value, stamp in sample.refinement_readings
        ),
    )


def detect(
    samples: list[NormalizedCircuitSample], periods: list[ScalePeriod], floor: float
) -> list[NilmEdge]:
    detector = None
    previous = None
    edges = []
    for sample in samples:
        ratio = scale_at(sample.timestamp, periods)
        if ratio is None or sample.real_power is None:
            detector = None
            continue
        if detector is None or previous != ratio:
            detector = NilmEdgeDetector(
                min_delta_w=floor,
                confirmation_samples=2,
                confirmation_max_interval=_WINDOW,
            )
        edges.extend(detector.process(correct_sample(sample, ratio)))
        previous = ratio
    return edges


def _references(edges: list[NilmEdge], steps: list[Step]) -> dict[datetime, int]:
    times = [s[0] for s in steps]
    candidates = {}
    for edge in edges:
        if edge.direction != "on":
            continue
        t = edge.timestamp
        i = bisect_left(times, t - _WINDOW)
        if bisect_right(times, t + _WINDOW) - i != 1:
            continue
        stamp, _, watts = steps[i]
        if abs(t - stamp) <= _SYNC and abs(edge.delta_w - watts) <= max(
            17.5, 0.25 * watts
        ):
            candidates[t] = i
    counts = Counter(candidates.values())
    return {t: i for t, i in candidates.items() if counts[i] == 1}


def _training(
    edges: list[NilmEdge],
    links: dict[datetime, int],
    steps: list[Step],
    prior: dict[str, dict[str, Any]],
    labels: dict[str, str],
    now: datetime,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    specs = {}
    names = {}
    for signature, members in recurring_signature_groups(edges):
        if signature.median_delta_w <= 0:
            continue
        key = nilm_signature_fingerprint(signature)
        specs[key] = {
            **{
                k: getattr(signature, k)
                for k in (
                    "signature_id",
                    "median_delta_w",
                    "median_delta_va",
                    "median_delta_pf",
                    "median_delta_var",
                    "dominant_leg",
                    "split_phase_type",
                    "occurrence_count",
                    "median_leg_a_delta_w",
                    "median_leg_b_delta_w",
                    "leg_balance_ratio",
                )
            },
            "feedback_fingerprint": key,
            "refinement_profile": {
                k: [v, m] for k, v, m in signature.refinement_profile
            },
            "last_observed_at": max(e.timestamp for e in members).isoformat(),
        }
        # Votes annotate training groups only. The matcher never sees circuit labels.
        votes = Counter(
            steps[links[e.timestamp]][1] for e in members if e.timestamp in links
        )
        names.pop(key, None)
        if votes:
            label, n = votes.most_common(1)[0]
            if n >= 2 and 3 * n >= 2 * sum(votes.values()) and 2 * n >= len(members):
                names[key] = label
    for saved in retain_established_patterns(prior.values(), specs.values(), now):
        key = saved["feedback_fingerprint"]
        specs[key] = saved
        if key in labels:
            names[key] = labels[key]
    return specs, names


def evaluate(
    edges: list[NilmEdge], steps: list[Step], test_start: datetime
) -> dict[str, Any]:
    """Score disjoint start batches against a fixed independent denominator."""
    links = _references(edges, steps)
    eligible = {i: s for i, s in _isolated(steps).items() if s[0] >= test_start}
    reasons = dict.fromkeys(eligible, "unmatched")
    specs, labels = {}, {}
    outside = 0
    first = bisect_left(edges, test_start, key=lambda e: e.timestamp)
    for i in range(first, len(edges), 60):
        cut = bisect_left(
            edges, edges[i].timestamp - timedelta(minutes=1), key=lambda e: e.timestamp
        )
        train = edges[max(0, cut - 512) : cut]
        specs, labels = _training(
            train, links, steps, specs, labels, edges[i].timestamp
        )
        batch = [e for e in edges[i : i + 60] if e.direction == "on"]
        matches = {
            r.start: r
            for r in pair_nilm_sessions_for_signatures(
                batch, mains_circuit_id="history", signature_specs=list(specs.values())
            )
        }
        for e in batch:
            match = matches.get(e.timestamp)
            key = links.get(e.timestamp)
            label = (
                labels.get(match.signature_fingerprint)
                if match and not match.ambiguous
                else None
            )
            if key not in eligible:
                outside += int(bool(label))
                continue
            if match is None:
                reason = "no_match"
            elif match.ambiguous:
                reason = "ambiguous"
            elif not label:
                reason = "unlabelled"
            else:
                reason = "correct" if label == eligible[key][1] else "wrong"
            reasons[key] = reason
    by_circuit = defaultdict(Counter)
    for key, reason in reasons.items():
        by_circuit[eligible[key][1]][reason] += 1
    counts = Counter(reasons.values())
    correct, wrong = counts["correct"], counts["wrong"]
    return {
        "references": len(eligible),
        "correct": correct,
        "wrong": wrong,
        "unidentified": len(eligible) - correct - wrong,
        "correct_pct": round(100 * correct / len(eligible), 2) if eligible else None,
        "precision_pct": round(100 * correct / (correct + wrong), 2)
        if correct + wrong
        else None,
        "outside": outside,
        "by_circuit": dict(by_circuit),
        "reasons": dict(counts),
    }


def recommend(results: dict[str, dict[str, Any]], current: str) -> str | None:
    """Suggest a preset only with repeatable support and no extra known errors."""
    base = results[current]
    options = [
        k
        for k, v in results.items()
        if v["references"] >= 30
        and v["correct"] >= max(5, base["correct"] + 3)
        and v["wrong"] <= base["wrong"]
    ]
    return max(
        options,
        key=lambda k: (results[k]["correct"], -results[k]["wrong"]),
        default=None,
    )


def rebuild_edges(
    retained: list[NilmEdge],
    samples: list[NormalizedCircuitSample],
    periods: list[ScalePeriod],
) -> tuple[list[NilmEdge], int] | None:
    """Propose a one-time repair of verified, unmasked learning events only."""
    if len(periods) != 2 or periods[1].ratio != 1 or periods[0].ratio == 1:
        return None
    times = [s.timestamp for s in samples]
    detector = NilmEdgeDetector(confirmation_max_interval=_WINDOW)
    result = []
    dropped = changed = 0
    for edge in retained:
        t = edge.timestamp
        if t < periods[0].first:
            # An even earlier gain is unknown. Never rewrite or drop those events.
            return None
        ratio = scale_at(t, periods)
        if ratio == 1:
            result.append(edge)
            continue
        if (
            edge.origin != "aggregate"
            or edge.parent_edge_id
            or edge.explained_known_circuit_ids
        ):
            return None
        if ratio is None:
            dropped += 1
            continue
        # Require a unique aligned pair on BOTH legs. This also prevents
        # applying the same factor again to an already corrected event.
        lo = bisect_left(times, t - timedelta(minutes=3))
        hi = bisect_right(
            times, min(t + timedelta(seconds=32), periods[0].last + _SYNC)
        )
        candidates = []
        for i in range(lo, hi):
            before = samples[i]
            if before.timestamp > t + _SYNC:
                break
            for j in range(i + 1, hi):
                after = samples[j]
                if times[j] - times[j - 1] > timedelta(seconds=22):
                    break
                if after.timestamp < t - _SYNC:
                    continue
                if all(
                    a is not None
                    and b is not None
                    and d is not None
                    and abs(b - a - d) < 0.003
                    for a, b, d in (
                        (before.real_power, after.real_power, edge.delta_w),
                        (
                            before.leg_a_real_power,
                            after.leg_a_real_power,
                            edge.leg_a_delta_w,
                        ),
                        (
                            before.leg_b_real_power,
                            after.leg_b_real_power,
                            edge.leg_b_delta_w,
                        ),
                    )
                ):
                    candidates.append((before, after))
        if len(candidates) != 1:
            return None
        a, b = candidates[0]
        new = detector._edge_between(
            correct_sample(a, ratio),
            correct_sample(b, ratio),
            transition_kind=edge.transition_kind,
            learned_small_load=True,
        )
        if new is None:
            return None
        changed += 1
        result.append(replace(new, timestamp=t))
    return (result, dropped) if changed else None
