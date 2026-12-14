"""Robust comparisons of closed, time-weighted operating-stage days."""

from __future__ import annotations

from datetime import date
from math import isfinite
from statistics import median
from typing import Any

from .baseline import build_baseline

REFERENCE_DAYS = 14
RECENT_DAYS = 3
# Absolute noise floors in the displayed units, before the 3-sigma test.
FLOORS = {
    "w": 2.0,
    "var": 3.0,
    "pf": 0.015,
    "a": 0.04,
    "va": 3.0,
    "crest": 0.08,
    "phase_deg": 2.0,
    "harmonic_w": 1.0,
    "q_per_w": 0.03,
    "resistance_ohm": 0.2,
    "displacement_gap": 0.015,
    "seconds": 120.0,
    "visits": 1.0,
    "temperature_c": 0.5,
    "pressure_kpa": 7.0,
    "wh_per_l": 0.02,
    "humidity_pct": 2.0,
}
# VA, PF, current and the ratios are all ONE family of evidence.
_TIMING = {"visits", "seconds"}
_SERVICE = {"temperature_c", "pressure_kpa", "wh_per_l", "humidity_pct"}


def _valid(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


def eligible_day(day: dict) -> bool:
    return (
        not day.get("excluded")
        and day.get("covered_s", 0) >= 0.8 * day.get("span_s", 86400)
        and day.get("unknown_s", 0) <= 0.2 * day.get("covered_s", 0)
    )


def _learn(series: list[tuple[str, dict]], learned: dict) -> dict:
    """Freeze each metric after its own first 14 usable stage-days."""
    stats = dict(learned.get("stats", {}))
    cutoffs = dict(learned.get("cutoffs", {}))
    for metric in (*FLOORS, "v", "door_open", "flow_lpm", "cycle_complete"):
        if metric in stats:
            continue
        observations = [
            (stamp, row[metric]) for stamp, row in series if _valid(row.get(metric))
        ][:REFERENCE_DAYS]
        if len(observations) < REFERENCE_DAYS:
            continue
        base = build_baseline(metric, [value for _, value in observations])
        stats[metric] = [
            round(x, 5) for x in (base.median, base.mad, base.p10, base.p90)
        ]
        cutoffs[metric] = observations[-1][0]
    return {**learned, "through": cutoffs["w"], "stats": stats, "cutoffs": cutoffs}


def _comparable(stats: dict, recent: list[dict]) -> bool:
    # Confounders prevent causal attribution. No context is invented if absent.
    for metric, margin in (
        ("v", 0.05),
        ("door_open", 0.05),
        ("flow_lpm", 0.3),
        ("cycle_complete", 0.2),
    ):
        if metric not in stats:
            continue
        typical, _, low, high = stats[metric]
        tolerance = max(abs(typical) * margin, margin)
        if any(
            not _valid(row.get(metric))
            or not low - tolerance <= row[metric] <= high + tolerance
            for row in recent
        ):
            return False
    return True


def _compare(metric: str, base: list, rows: list[dict]) -> dict | None:
    typical, mad, low, high = base
    # Temperature and signed measurements need an absolute floor near zero.
    spread = max(FLOORS[metric], 1.4826 * mad, abs(typical) * 0.035)
    values = [row.get(metric) for row in rows[-7:]]
    if not all(_valid(value) for value in values[-RECENT_DAYS:]):
        return None
    recent = median(values[-RECENT_DAYS:])
    direction = 1 if recent >= typical else -1
    scores = [(v - typical) * direction / spread if _valid(v) else None for v in values]
    repeated = sum(s >= 3 for s in scores[-RECENT_DAYS:]) >= 2
    ewma = 0.0
    for score in scores:
        ewma = 0 if score is None else 0.7 * ewma + 0.3 * max(-5, min(5, score))
    gradual = (
        len(scores) >= 5
        and ewma >= 2
        and all(s is not None and s >= 1.5 for s in scores[-4:])
    )
    if not (repeated or gradual):
        return None
    if metric in _SERVICE and direction != (-1 if metric == "pressure_kpa" else 1):
        return None
    if metric in _TIMING and direction < 0:
        return None
    active = [
        i
        for i, score in enumerate(scores[-RECENT_DAYS:])
        if score >= (1.5 if gradual else 3)
    ]
    return {
        "metric": metric,
        "typical": typical,
        "low": low,
        "high": high,
        "recent": round(recent, 4),
        "trend": "gradual" if gradual else "step",
        "days": len(active),
        "_active": active,
    }


def _stage_change(days: list[dict], reference: dict) -> dict | None:
    """Flag one clear change of operating mode without conflating two stages."""
    recent = days[-RECENT_DAYS:]
    if (
        len(recent) < RECENT_DAYS
        or (
            date.fromisoformat(recent[-1]["date"])
            - date.fromisoformat(recent[0]["date"])
        ).days
        != RECENT_DAYS - 1
    ):
        return None
    present = [set(day["stages"]) for day in recent]
    appeared = set.intersection(*present) - reference.keys()
    disappeared = reference.keys() - set.union(*present)
    candidates = []
    for old in disappeared:
        learned = reference[old]
        stats = learned["stats"]
        usual = stats["w"][0]
        if usual < 10 or learned["through"] >= recent[0]["date"]:
            continue
        # Anchor the lookback at the old stage's last appearance. If coverage
        # delays confirmation, earlier replacement days are not coexistence.
        end = max(
            (i for i, day in enumerate(days, 1) if old in day["stages"]), default=0
        )
        previous = days[max(0, end - 7) : end]
        for new in appeared:
            if learned.get("replaced_by") != new:
                # Avoid pairing infrequent stages or stages that normally coexist.
                if sum(old in d["stages"] for d in previous) < 5:
                    continue
                if any(new in d["stages"] for d in previous[:-1]):
                    continue
            rows = [day["stages"][new] for day in recent]
            watts = median(row["w"] for row in rows)
            duration = median(row["seconds"] for row in rows)
            if (
                watts >= 10
                and abs(watts - usual) >= max(6, 0.1 * usual)
                and 0.5 * stats["seconds"][0] <= duration <= 2 * stats["seconds"][0]
                and _comparable(stats, rows)
            ):
                candidates.append(
                    {
                        "previous_stage": old,
                        "new_stage": new,
                        "typical_w": usual,
                        "recent_w": watts,
                    }
                )
    return candidates[0] if len(candidates) == 1 else None


def evaluate_watch(days: list[dict], reference: dict | None = None) -> dict:
    """One vote per local date. Keep trained statistics separate from recent data."""
    reference = {stage: dict(base) for stage, base in (reference or {}).items()}
    latest = max((day["date"] for day in days), default=None)
    dates = {day["date"]: day for day in days if eligible_day(day)}
    days = [dates[k] for k in sorted(dates)]
    result: dict[str, Any] = {
        "status": "learning",
        "metrics": [],
        "reference": reference,
        "eligible_days": len(days),
        "notifications_enabled": False,
        "comparisons": [],
    }
    by_stage: dict[str, list[tuple[str, dict]]] = {}
    for day in days:
        for stage, row in day["stages"].items():
            if row.get("seconds", 0) > 0:
                by_stage.setdefault(stage, []).append((day["date"], row))
    # Recovery clears the displayed change, but its days cannot retroactively
    # become a normal reference. Relearn explicitly accepts a new operating mode.
    held = {base.get("replaced_by") for base in reference.values()}
    for stage, series in by_stage.items():
        if stage not in held and (stage in reference or len(series) >= REFERENCE_DAYS):
            reference[stage] = _learn(series, reference.get(stage, {}))
    priority = 0
    if (
        days
        and days[-1]["date"] == latest
        and (change := _stage_change(days, reference))
    ):
        reference[change["previous_stage"]]["replaced_by"] = change["new_stage"]
        result.update(status="watch", stage_change=change, last_day=latest)
        priority = 2
    for stage, series in by_stage.items():
        if stage not in reference:
            continue
        learned = reference[stage]
        stats = learned["stats"]
        recent = [row for stamp, row in series if stamp > learned["through"]]
        if (
            len(recent) < RECENT_DAYS
            or series[-1][0] != latest
            or not _comparable(stats, recent[-RECENT_DAYS:])
        ):
            continue
        watts, duration = stats["w"][0], stats["seconds"][0]
        new_w = median(row["w"] for row in recent[-RECENT_DAYS:])
        new_s = median(row["seconds"] for row in recent[-RECENT_DAYS:])
        changes = []
        for metric in FLOORS:
            if metric not in stats:
                continue
            cutoff = learned["cutoffs"][metric]
            rows = [row for stamp, row in series[-7:] if stamp > cutoff]
            if len(rows) >= RECENT_DAYS:
                change = _compare(metric, stats[metric], rows)
                if change:
                    changes.append(change)
        comparison = {
            "stage": stage,
            "typical_w": watts,
            "recent_w": new_w,
            "typical_seconds": duration,
            "recent_seconds": new_s,
            "power_delta_kwh": round((new_w - watts) * duration / 3_600_000, 4),
            "time_delta_kwh": round((new_s - duration) * new_w / 3_600_000, 4),
            "metrics": changes,
            "last_day": series[-1][0],
        }
        result["comparisons"].append(comparison)
        # Require two shared dates on this same stage. VA and PF are related.
        electrical = [row for row in changes if row["metric"] not in _TIMING | _SERVICE]
        confirmation = [
            row["metric"]
            for row in changes
            if row["metric"] in _TIMING | _SERVICE
            and any(
                len(set(e["_active"]) & set(row["_active"])) >= 2 for e in electrical
            )
        ]
        for change in changes:
            del change["_active"]
        comparison["corroboration"] = confirmation
        rank = 3 if confirmation else 2 if changes else 1
        if rank > priority:
            priority = rank
            result.update(comparison)
            result["status"] = ("learning", "normal", "watch", "possible_issue")[rank]
    return result
