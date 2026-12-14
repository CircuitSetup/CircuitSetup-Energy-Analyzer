"""Bounded operating-stage evidence from measured circuit states."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, time, timedelta
from math import cos, isfinite, radians
from statistics import median
from typing import Any

from .local_time import TimeZone, local_date, local_day_time
from .models import ApplianceProfile, CircuitConfig, CircuitMode, SensorRole
from .normalize import NormalizedCircuitSample
from .profiles import supports_direct_appliance_analysis
from .storage import RETENTION_WINDOWS
from .watch_baseline import evaluate_watch

MAX_STAGES = 5
BLOCK_SIZE = 6
MAX_SKEW_S = 2
COLD = {ApplianceProfile.REFRIGERATOR, ApplianceProfile.FREEZER}
PUMPS = {
    ApplianceProfile.WATER_PUMP,
    ApplianceProfile.WELL_PUMP,
    ApplianceProfile.SUMP_PUMP,
    ApplianceProfile.POOL_PUMP,
}
HEATERS = {
    ApplianceProfile.WATER_HEATER,
    ApplianceProfile.ELECTRIC_HEAT,
    ApplianceProfile.RESISTIVE_LOAD,
    ApplianceProfile.OVEN,
}
HVAC = {
    ApplianceProfile.HVAC,
    ApplianceProfile.HEAT_PUMP,
    ApplianceProfile.MINI_SPLIT,
    ApplianceProfile.HVAC_BLOWER,
    ApplianceProfile.HVAC_COMPRESSOR,
}
SUPPORTED = (
    COLD
    | PUMPS
    | HEATERS
    | HVAC
    | {
        ApplianceProfile.DRYER,
        ApplianceProfile.WASHER,
        ApplianceProfile.DISHWASHER,
        ApplianceProfile.EV_CHARGER,
        ApplianceProfile.MOTOR_LOAD,
    }
)


def supports_watch(config: CircuitConfig) -> bool:
    return (
        supports_direct_appliance_analysis(config)
        and config.appliance_profile in SUPPORTED
    )


def aligned_reading(
    sample: NormalizedCircuitSample,
    config: CircuitConfig,
    auxiliary: Mapping[str, float] | None = None,
) -> tuple[datetime | None, dict[str, float]]:
    """Pair distinct source updates with the watt timestamp. Never use receipt time."""
    times = dict(sample.source_updated_at_by_role)
    stamp = times.get(SensorRole.REAL_POWER)
    w = sample.real_power
    if (
        stamp is None
        or stamp.tzinfo is None
        or w is None
        or not isfinite(w)
        or w < 0
        or not 0 <= (sample.timestamp - stamp).total_seconds() <= 60
    ):
        return None, {}
    dual = config.mode == CircuitMode.DUAL_PHASE
    if dual and (
        len(sample.real_power_source_timestamps) != 2
        or sample.leg_a_real_power is None
        or sample.leg_b_real_power is None
        or any(
            abs((t - stamp).total_seconds()) > MAX_SKEW_S
            for t in sample.real_power_source_timestamps
        )
    ):
        return None, {}
    if dual:
        times = {
            role: left
            for role, left, right in sample.dual_source_times
            if abs((right - stamp).total_seconds()) <= MAX_SKEW_S
        }
    values = {"w": w}
    for role, key, value in (
        (SensorRole.APPARENT_POWER, "va", sample.apparent_power),
        (SensorRole.REACTIVE_POWER, "var", sample.reactive_power),
        (SensorRole.POWER_FACTOR, "pf", sample.power_factor),
        (SensorRole.CURRENT, "a", sample.current),
        (SensorRole.VOLTAGE, "v", sample.voltage),
        (SensorRole.PEAK_CURRENT, "peak", sample.peak_current),
        (SensorRole.PHASE_ANGLE, "phase_deg", sample.phase_angle),
        (SensorRole.HARMONIC_ACTIVE_POWER, "harmonic_w", sample.harmonic_active_power),
    ):
        ts = times.get(role)
        if (
            value is not None
            and isfinite(value)
            and ts is not None
            and abs((ts - stamp).total_seconds()) <= MAX_SKEW_S
        ):
            values[key] = value
    if not dual and auxiliary:
        values.update(auxiliary)
    if dual and "va" not in values:
        # The aggregate PF calculation also depends on both apparent readings.
        values.pop("pf", None)
    va = values.get("va")
    if va is not None and (va < 0 or w > va * 1.05 + 2):
        return stamp, {}
    if w < 10:
        return stamp, {"w": w}
    if "pf" in values and abs(values["pf"]) > 1:
        values.pop("pf")
    if va and va > 0:
        if "pf" not in values:
            values["pf"] = min(1.0, w / va)
            values["derived_pf"] = 1
        elif abs(abs(values["pf"]) - w / va) > 0.12:
            return stamp, {}
    if "var" in values:
        values["q_per_w"] = values["var"] / w
    if "phase_deg" in values and "pf" in values:
        values["displacement_gap"] = abs(cos(radians(values["phase_deg"]))) - abs(
            values["pf"]
        )
    peak = values.pop("peak", None)
    if not dual and peak is not None and values.get("a", 0) > 0.05:
        values["crest"] = abs(peak) / values["a"]
    if config.appliance_profile in HEATERS and not dual and values.get("v", 0) > 0:
        if abs(values.get("pf", 0)) >= 0.96:
            values["resistance_ohm"] = values["v"] ** 2 / w
    return stamp.astimezone(UTC), values


def _distance(point: dict, anchor: dict) -> float:
    """Coarse separation, leaving room for within-stage drift."""
    w = max(10, anchor["w"])
    dist = abs(point["w"] - anchor["w"]) / max(5, w * 0.35)
    if "var" in point and "var" in anchor:
        dist = max(dist, abs(point["var"] - anchor["var"]) / max(25, w * 0.45))
    if "pf" in point and "pf" in anchor:
        dist = max(dist, abs(point["pf"] - anchor["pf"]) / 0.2)
    return dist


def _stage_key(anchors: dict, point: dict) -> str | None:
    distances = sorted((_distance(point, a), k) for k, a in anchors.items())
    if distances and distances[0][0] <= 1:
        best, key = distances[0]
        if len(distances) > 1 and distances[1][0] - best < 0.2:
            return None
        # A meter may start reporting watts before its secondary channels.
        for metric in ("var", "pf"):
            if metric in point:
                anchors[key].setdefault(metric, point[metric])
        return key
    if len(anchors) == MAX_STAGES:
        return None
    key = str(len(anchors) + 1)
    anchors[key] = {k: point[k] for k in ("w", "var", "pf") if k in point}
    return key


def _block_summary(frames: list[dict]) -> dict:
    summary = {}
    for key in set().union(*frames):
        values = [p[key] for p in frames if key in p]
        if len(values) >= 4:
            summary[key] = median(values)
    return summary


class StageTracker:
    """At most six in-flight samples, fixed stage count and local-day retention."""

    def __init__(self, config: CircuitConfig) -> None:
        self.config = config
        self.anchors: dict[str, dict] = {}
        self.days: dict[str, str] = {}
        self.today: dict[str, Any] = {}
        self.result = evaluate_watch([])
        self.pending = False
        self.last: datetime | None = None
        self.last_metrics: tuple[str, ...] = ()
        self._frames: list[dict] = []
        self._intervals: list[float] = []
        self._previous: str | None = None
        self._last_volume: float | None = None
        self._cadence: float | None = None
        self._slower: list[float] = []
        self._weights: dict[str, dict[str, float]] = {}

    def _reset_block(self) -> None:
        self._frames.clear()
        self._intervals.clear()
        self._previous = None
        self._last_volume = None

    def retain(self, day: dict, weights: dict | None = None) -> None:
        """Closed days never change. Avoid thousands of nested Python objects."""

        def stable_row(stage: str, row: dict) -> dict:
            # A few coincident readings cannot represent the whole stage.
            observed = (weights or {}).get(stage, {})
            return {
                k: round(v, 5)
                for k, v in row.items()
                if k not in {"delivery_wh", "litres"}
                and (k not in observed or observed[k] >= 0.8 * row["seconds"])
            }

        summary = {
            **day,
            "stages": {
                stage: stable_row(stage, row) for stage, row in day["stages"].items()
            },
        }
        self.days[day["date"]] = json.dumps(
            summary, separators=(",", ":"), allow_nan=False
        )

    def evaluate(self, reference: dict) -> dict:
        """Unpack on the worker only at rollover or hydration."""
        return evaluate_watch([json.loads(v) for v in self.days.values()], reference)

    def _open_day(self, stamp: datetime, zone: TimeZone) -> None:
        day = local_date(stamp, zone)
        if self.today:
            self.retain(self.today, self._weights)
        limit = RETENTION_WINDOWS[self.config.retention_mode]
        cutoff = (day - limit).isoformat()
        self.days = {
            k: v for k, v in self.days.items() if cutoff <= k < day.isoformat()
        }
        self.pending = True
        span = (
            local_day_time(day + timedelta(days=1), time.min, zone)
            - local_day_time(day, time.min, zone)
        ).total_seconds()
        self.today = {
            "date": day.isoformat(),
            "covered_s": 0,
            "span_s": span,
            "unknown_s": 0,
            "samples": 0,
            "stages": {},
        }
        self._weights.clear()
        self._reset_block()

    def exclude_date(self, stamp: datetime, zone: TimeZone) -> None:
        """Pause even when maintenance starts or ends between meter reports."""
        if self.today.get("date", "") < local_date(stamp, zone).isoformat():
            self._open_day(stamp, zone)
        self.today["excluded"] = True
        self._reset_block()

    def _elapsed(self, seconds: float) -> float:
        if seconds > min(120, max(3, 2.2 * (self._cadence or 30))):
            self._reset_block()
            # A change in reporting interval should not lock out coverage.
            if self._slower and abs(seconds - self._slower[-1]) > 0.1 * seconds:
                self._slower.clear()
            if seconds <= 120:
                self._slower.append(seconds)
            if len(self._slower) == 3:
                self._cadence = median(self._slower)
                self._slower.clear()
            return 0
        self._slower.clear()
        if seconds:
            self._cadence = (
                0.9 * self._cadence + 0.1 * seconds if self._cadence else seconds
            )
        return seconds

    def observe(
        self,
        sample: NormalizedCircuitSample,
        context: Mapping[str, float],
        zone: TimeZone,
        *,
        maintenance: bool,
        auxiliary: Mapping[str, float] | None = None,
    ) -> bool:
        if maintenance:
            self.exclude_date(sample.timestamp, zone)
            return True
        stamp, point = aligned_reading(sample, self.config, auxiliary)
        if stamp is None:
            self._reset_block()
            self.last_metrics = ()
            return False
        if self.last is not None and stamp <= self.last:
            return False
        day = local_date(stamp, zone).isoformat()
        new_day = self.today.get("date") != day
        if new_day:
            if self.today and self.today["date"] > day:
                return False
            self._open_day(stamp, zone)
        seconds = self._elapsed(
            (stamp - self.last).total_seconds() if self.last and not new_day else 0
        )
        self.last = stamp
        self.last_metrics = tuple(sorted(point))
        if not point:
            self._reset_block()
            self.today["unknown_s"] += seconds
            return True
        self.today["covered_s"] += seconds
        self.today["samples"] += 1
        point.update(context)
        volume = point.pop("volume_l", None)
        if volume is not None and self._last_volume is not None:
            change = volume - self._last_volume
            if change >= 0:
                point["litres"] = change
        self._last_volume = volume
        self._frames.append(point)
        self._intervals.append(seconds)
        if len(self._frames) < BLOCK_SIZE:
            return True
        center = _block_summary(self._frames)
        if any(_distance(frame, center) > 0.6 for frame in self._frames):
            # Slide through a transition without averaging two loads together.
            self.today["unknown_s"] += self._intervals.pop(0)
            self._frames.pop(0)
            return True
        duration = sum(self._intervals)
        key = _stage_key(self.anchors, center)
        if key is None:
            self.today["unknown_s"] += duration
            self._reset_block()
            return True
        self._add_block(key, center, duration)
        self._frames.clear()
        self._intervals.clear()
        self._previous = key
        return True

    def _add_block(self, key: str, summary: dict, duration: float) -> None:
        row = self.today["stages"].setdefault(key, {"visits": 0, "seconds": 0})
        if key != self._previous:
            row["visits"] += 1
            if self._previous:
                transitions = self.today.setdefault("transitions", {})
                edge = f"{self._previous}>{key}"
                transitions[edge] = transitions.get(edge, 0) + 1
        weights = self._weights.setdefault(key, {})
        row["seconds"] += duration
        summary.pop("litres", None)
        if key == self._previous and all("litres" in f for f in self._frames):
            litres = sum(f["litres"] for f in self._frames)
            row["litres"] = row.get("litres", 0) + litres
            row["delivery_wh"] = row.get("delivery_wh", 0) + (
                summary["w"] * duration / 3600
            )
            weights["wh_per_l"] = weights.get("wh_per_l", 0) + duration
            if row["litres"] > 0:
                row["wh_per_l"] = row["delivery_wh"] / row["litres"]
        for k, value in summary.items():
            old_weight = weights.get(k, 0)
            weight = old_weight + duration
            if weight > 0:
                row[k] = (row.get(k, 0) * old_weight + value * duration) / weight
                weights[k] = weight

    def payload(self) -> dict:
        result = {k: v for k, v in self.result.items() if k != "reference"}
        result.update(
            observed_at=self.last.isoformat() if self.last else None,
            cadence_s=round(self._cadence, 2) if self._cadence else None,
            stage_count=len(self.anchors),
            metrics_available=self.last_metrics,
            samples_today=self.today.get("samples", 0),
            covered_s=round(self.today.get("covered_s", 0)),
            unknown_s=round(self.today.get("unknown_s", 0)),
            stages_today=self.today.get("stages", {}),
            transitions_today=self.today.get("transitions", {}),
        )
        return result
