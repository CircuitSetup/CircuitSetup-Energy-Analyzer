"""Offline Watch replay: python -m scripts.benchmark_appliance_watch.

Timing and tracemalloc runs are separate. Memory uses hydrated closed-day
snapshots, not a claim that 180 days of raw ingestion were timed. No HA access.
"""

from __future__ import annotations

import argparse
import copy
import gc
import json
import platform
import sys
import tracemalloc
from datetime import UTC, datetime, timedelta
from math import ceil, sin
from statistics import median
from time import perf_counter

from custom_components.circuitsetup_energy_analyzer.appliance_watch import StageTracker
from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitMode,
    RetentionMode,
    SensorRef,
    SensorRole,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)
from custom_components.circuitsetup_energy_analyzer.watch_baseline import evaluate_watch
from custom_components.circuitsetup_energy_analyzer.watch_runtime import _checkpoint

BASE = datetime(2026, 1, 1, tzinfo=UTC)
ROLES = (
    SensorRole.REAL_POWER,
    SensorRole.REACTIVE_POWER,
    SensorRole.APPARENT_POWER,
    SensorRole.POWER_FACTOR,
    SensorRole.CURRENT,
    SensorRole.VOLTAGE,
    SensorRole.PEAK_CURRENT,
)


def pump_watts(second: int) -> float:
    """Identical deterministic 20-minute trace at every sampling cadence.

    Three speeds, 14-second bursts and 7-second pauses deliberately expose
    aliasing. A tiny deterministic ripple prevents an unrealistically constant
    arithmetic hot path. These are synthetic loads, not device measurements.
    """
    phase = second % 1200
    if phase < 240:
        watts = 4
    elif phase < 540:
        watts = 180
    elif phase < 780:
        watts = 390
    elif phase < 1020:
        watts = 720
    else:
        watts = 390 if phase % 21 < 14 else 4
    return watts + (0.8 * sin(second / 7) if watts > 10 else 0)


def config(channel: int) -> CircuitConfig:
    return CircuitConfig(
        circuit_id=f"pump_{channel}",
        name=f"Pump {channel}",
        appliance_profile=ApplianceProfile.WATER_PUMP,
        mode=CircuitMode.SINGLE_PHASE,
        retention_mode=RetentionMode.DIAGNOSTIC,
        sensors=tuple(SensorRef(f"sensor.pump_{channel}_{r.value}", r) for r in ROLES),
    )


def sample(channel: int, second: int) -> NormalizedCircuitSample:
    stamp = BASE + timedelta(seconds=second)
    watts = pump_watts(second)
    va = watts / 0.82
    return NormalizedCircuitSample(
        timestamp=stamp,
        circuit_id=f"pump_{channel}",
        real_power=watts,
        reactive_power=(va * va - watts * watts) ** 0.5,
        apparent_power=va,
        power_factor=0.82,
        current=va / 120,
        voltage=120,
        peak_current=va / 120 * 1.5,
        frequency=60,
        energy=None,
        source_updated_at_by_role=tuple((r, stamp) for r in ROLES),
    )


def replay(
    channels: int, seconds: int, cadence: int, *, timed: bool
) -> tuple[list, list]:
    trackers = [StageTracker(config(i)) for i in range(channels)]
    elapsed = []
    for second in range(0, seconds, cadence):
        # Sample construction is excluded: this measures Watch ingestion only.
        samples = [sample(i, second) for i in range(channels)]
        start = perf_counter() if timed else 0
        for tracker, reading in zip(trackers, samples, strict=True):
            tracker.observe(reading, {}, "UTC", maintenance=False)
        if timed:
            elapsed.append((perf_counter() - start) * 1000)
    return trackers, elapsed


def percentile(values: list[float], fraction: float) -> float:
    return sorted(values)[max(0, ceil(len(values) * fraction) - 1)]


def daily_rows(days: int, *, drift: bool) -> list[dict]:
    """Closed summaries with fixed duty; gradual change begins after day 20."""
    rows = []
    for index in range(days):
        noise = ((index * 17) % 7 - 3) * 0.15
        change = min(0.25, max(0, index - 20) * 0.012) if drift else 0
        watts = 390 * (1 + change) + noise
        rows.append(
            {
                "date": (BASE + timedelta(days=index)).date().isoformat(),
                "covered_s": 86400,
                "span_s": 86400,
                "unknown_s": 0,
                "samples": 8640,
                "stages": {
                    "1": {
                        "w": watts,
                        "va": watts / 0.82,
                        "var": watts * 0.7,
                        "pf": 0.82,
                        "a": watts / 98.4,
                        "v": 120,
                        "seconds": 36000,
                        "visits": 12,
                        "pressure_kpa": 300,
                    }
                },
            }
        )
    return rows


def memory_case(channels: int, days: int) -> dict:
    gc.collect()
    tracemalloc.start()
    start, _ = tracemalloc.get_traced_memory()
    trackers, _ = replay(channels, 1200, 10, timed=False)
    for tracker in trackers:
        for day in daily_rows(days, drift=False):
            template = day["stages"]["1"]
            day["stages"] = {
                str(index + 1): {
                    **copy.deepcopy(template),
                    "w": watts,
                    "va": watts / 0.82,
                    "var": watts * 0.7,
                    "seconds": 86400 / 5,
                }
                for index, watts in enumerate((4, 180, 390, 720, 1100))
            }
            day["transitions"] = {
                f"{a}>{b}": 3 for a in range(1, 6) for b in range(1, 6) if a != b
            }
            tracker.retain(day)
        tracker.result = tracker.evaluate({})
    gc.collect()
    retained, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    # Serialization is measured after tracing, avoiding temporary JSON copies
    # contaminating retained tracker memory.
    serialized = json.dumps(
        {t.config.circuit_id: _checkpoint(t, "a" * 64) for t in trackers},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return {
        "channels": channels,
        "closed_days_per_channel": days,
        "stages_per_closed_day": 5,
        "retained_tracker_bytes": retained - start,
        "peak_construction_bytes": peak - start,
        "watch_snapshot_json_bytes": len(serialized),
        "method": "short replay plus independently hydrated closed-day snapshots",
    }


def cadence_case(seconds: int, cadence: int) -> dict:
    trackers, _ = replay(1, seconds, cadence, timed=False)
    tracker = trackers[0]
    truth_wh = sum(pump_watts(s) for s in range(seconds)) / 3600
    observed_wh = (
        sum(
            pump_watts(s) * min(cadence, seconds - s)
            for s in range(0, seconds, cadence)
        )
        / 3600
    )
    return {
        "cadence_s": cadence,
        "input_samples": tracker.today.get("samples", 0),
        "stage_count": len(tracker.anchors),
        "recognized_stage_seconds": round(
            sum(row["seconds"] for row in tracker.today.get("stages", {}).values()), 2
        ),
        "unknown_seconds": round(tracker.today.get("unknown_s", 0), 2),
        "stage_visits": sum(
            row["visits"] for row in tracker.today.get("stages", {}).values()
        ),
        "sample_hold_energy_error_pct": round(100 * (observed_wh / truth_wh - 1), 4),
    }


def monthly_controls(days: int) -> dict:
    results = {}
    for name, drift in (("quiet", False), ("gradual_drift", True)):
        rows = daily_rows(days, drift=drift)
        final = evaluate_watch(copy.deepcopy(rows))
        first_signal = next(
            (
                i
                for i in range(17, days + 1)
                if evaluate_watch(copy.deepcopy(rows[:i]))["status"]
                in {"watch", "possible_issue"}
            ),
            None,
        )
        results[name] = {
            "days": days,
            "status": final["status"],
            "first_signal_day": first_signal,
            "metrics": [m["metric"] for m in final.get("metrics", [])],
        }
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=3600)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--control-days", type=int, default=45)
    args = parser.parse_args()
    if args.seconds < 1200 or args.repeats < 1 or args.control_days < 30:
        parser.error("require seconds >=1200, repeats >=1, control-days >=30")
    timing = []
    for channels in (14, 24, 48):
        trials = [
            replay(channels, args.seconds, 1, timed=True)[1]
            for _ in range(args.repeats)
        ]
        pooled = [value for trial in trials for value in trial]
        timing.append(
            {
                "channels": channels,
                "cadence_s": 1,
                "p95_batch_ms": round(percentile(pooled, 0.95), 4),
                "median_batch_ms": round(median(pooled), 4),
                "p95_trial_batch_ms": [round(percentile(t, 0.95), 4) for t in trials],
            }
        )
    print(  # noqa: T201 - standalone benchmark JSON is the intended output
        json.dumps(
            {
                "environment": {"python": sys.version, "platform": platform.platform()},
                "parameters": vars(args),
                "ingestion": timing,
                "memory": [
                    memory_case(c, d) for c in (14, 24, 48) for d in (18, 45, 180)
                ],
                "cadence_replay": [
                    cadence_case(args.seconds, c) for c in (1, 5, 10, 30)
                ],
                "monthly_controls": monthly_controls(args.control_days),
                "scope": (
                    "synthetic Watch ingestion only; excludes HA, networking, "
                    "recorder and full feature store"
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
