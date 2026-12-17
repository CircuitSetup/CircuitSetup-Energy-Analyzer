from __future__ import annotations

import hashlib
import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from statistics import median
from typing import Any

from .baseline import build_baseline
from .models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitEvent,
    CircuitMode,
    EventType,
    SensorRole,
)
from .normalize import NormalizedCircuitSample
from .profiles import WATER_PUMP_PROFILES, supports_direct_appliance_analysis

OPERATING_ON_THRESHOLD_W = "operating_on_threshold_w"
DEFAULT_BLOWER_ON_THRESHOLD_W = 80.0
DEFAULT_BLOWER_OFF_THRESHOLD_W = 30.0
DEFAULT_PRESSURE_RECOVERY_KPA = 14.0
OPERATING_OFF_THRESHOLD_W = "operating_off_threshold_w"
OPERATING_ON_DWELL_SECONDS = "operating_on_dwell_seconds"
OPERATING_OFF_DWELL_SECONDS = "operating_off_dwell_seconds"
OPERATING_MERGE_GAP_SECONDS = "operating_merge_gap_seconds"
OPERATING_MAX_SAMPLE_GAP_SECONDS = "operating_max_sample_gap_seconds"
OPERATING_DETECTION_SOURCE = "operating_detection_source"
OPERATING_IDLE_UPPER_W = "operating_idle_upper_w"
OPERATING_RUNNING_LOWER_W = "operating_running_lower_w"
OPERATING_IDLE_SAMPLE_COUNT = "operating_idle_sample_count"
OPERATING_RUNNING_SAMPLE_COUNT = "operating_running_sample_count"
OPERATING_DETECTION_OVERRIDE_FIELDS = (
    OPERATING_ON_THRESHOLD_W,
    OPERATING_OFF_THRESHOLD_W,
    OPERATING_ON_DWELL_SECONDS,
    OPERATING_OFF_DWELL_SECONDS,
    OPERATING_MERGE_GAP_SECONDS,
)
_OPERATING_LEARNING_SAMPLE_LIMIT = 512
_OPERATING_LEARNING_MIN_SAMPLES = 3
_TRANSITION_CONTEXT_SAMPLE_LIMIT = 12
_TRANSITION_CONTEXT_MAX_AGE_SECONDS = 60.0
_RUNNING_STEP_MATERIAL_FLOOR_W = 100.0
_RUNNING_STEP_POST_SAMPLE_COUNT = 3
_RUNNING_STEP_MAX_POST_SPREAD_W = 25.0
_RUNNING_STEP_COOLDOWN_SECONDS = 60.0
_TRANSITION_ELECTRICAL_ALIGNMENT_SECONDS = 15.0
_TRANSITION_ELECTRICAL_EVIDENCE_VERSION = 1
_TRANSITION_VAR_CONVENTION = "signed_var_v1"
_TRANSITION_LEG_W_CONVENTION = "signed_real_power_w_v1"

PUMP_EVIDENCE_MESSAGES = {
    "background": "Power is present on the circuit. Pump operation is uncertain.",
    "matched": "The electrical readings match the pump's running pattern.",
    "water_pattern": (
        "The electrical readings match past pump runs supported by pressure or flow."
    ),
    "power_only": "Wattage suggests pump activity. Other loads may contribute.",
}

_GENERIC_PROFILE = {
    "on_threshold_w": 80.0,
    "off_threshold_w": 30.0,
    "on_dwell_seconds": 10.0,
    "off_dwell_seconds": 30.0,
    "merge_gap_seconds": 60.0,
    "max_sample_gap_seconds": 600.0,
}

_PROFILE_DEFAULTS: dict[ApplianceProfile, dict[str, float]] = {
    ApplianceProfile.REFRIGERATOR: {
        "on_threshold_w": 25.0,
        "off_threshold_w": 10.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 90.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.FREEZER: {
        "on_threshold_w": 25.0,
        "off_threshold_w": 10.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 90.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.HVAC: {
        "on_threshold_w": 250.0,
        "off_threshold_w": 100.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 60.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.HVAC_COMPRESSOR: {
        "on_threshold_w": 500.0,
        "off_threshold_w": 200.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 60.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.HEAT_PUMP: {
        "on_threshold_w": 500.0,
        "off_threshold_w": 200.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 60.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.MINI_SPLIT: {
        "on_threshold_w": 100.0,
        "off_threshold_w": 40.0,
        "on_dwell_seconds": 30.0,
        "off_dwell_seconds": 180.0,
        "merge_gap_seconds": 300.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.HVAC_BLOWER: {
        "on_threshold_w": DEFAULT_BLOWER_ON_THRESHOLD_W,
        "off_threshold_w": DEFAULT_BLOWER_OFF_THRESHOLD_W,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 60.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.ELECTRIC_HEAT: {
        "on_threshold_w": 500.0,
        "off_threshold_w": 200.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.WATER_HEATER: {
        "on_threshold_w": 500.0,
        "off_threshold_w": 200.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.OVEN: {
        "on_threshold_w": 500.0,
        "off_threshold_w": 200.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.MICROWAVE: {
        "on_threshold_w": 500.0,
        "off_threshold_w": 200.0,
        "on_dwell_seconds": 2.0,
        "off_dwell_seconds": 5.0,
        "merge_gap_seconds": 10.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.DISHWASHER: {
        "on_threshold_w": 20.0,
        "off_threshold_w": 8.0,
        "on_dwell_seconds": 15.0,
        "off_dwell_seconds": 90.0,
        "merge_gap_seconds": 300.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.THREE_D_PRINTER: {
        "on_threshold_w": 35.0,
        "off_threshold_w": 20.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 90.0,
        "merge_gap_seconds": 180.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.WASHER: {
        "on_threshold_w": 20.0,
        "off_threshold_w": 8.0,
        "on_dwell_seconds": 15.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 180.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.DRYER: {
        "on_threshold_w": 100.0,
        "off_threshold_w": 40.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.POOL_PUMP: {
        "on_threshold_w": 100.0,
        "off_threshold_w": 40.0,
        "on_dwell_seconds": 5.0,
        "off_dwell_seconds": 30.0,
        "merge_gap_seconds": 60.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.WATER_PUMP: {
        "on_threshold_w": 100.0,
        "off_threshold_w": 40.0,
        "on_dwell_seconds": 5.0,
        "off_dwell_seconds": 30.0,
        "merge_gap_seconds": 60.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.WELL_PUMP: {
        "on_threshold_w": 100.0,
        "off_threshold_w": 40.0,
        "on_dwell_seconds": 5.0,
        "off_dwell_seconds": 30.0,
        "merge_gap_seconds": 60.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.SUMP_PUMP: {
        "on_threshold_w": 80.0,
        "off_threshold_w": 30.0,
        "on_dwell_seconds": 5.0,
        "off_dwell_seconds": 30.0,
        "merge_gap_seconds": 60.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.EV_CHARGER: {
        "on_threshold_w": 500.0,
        "off_threshold_w": 200.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 60.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.SOLAR_INVERTER: {
        "on_threshold_w": 80.0,
        "off_threshold_w": 30.0,
        "on_dwell_seconds": 15.0,
        "off_dwell_seconds": 60.0,
        "merge_gap_seconds": 120.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.MOTOR_LOAD: {
        "on_threshold_w": 80.0,
        "off_threshold_w": 30.0,
        "on_dwell_seconds": 5.0,
        "off_dwell_seconds": 30.0,
        "merge_gap_seconds": 60.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.RESISTIVE_LOAD: {
        "on_threshold_w": 100.0,
        "off_threshold_w": 40.0,
        "on_dwell_seconds": 10.0,
        "off_dwell_seconds": 45.0,
        "merge_gap_seconds": 90.0,
        "max_sample_gap_seconds": 600.0,
    },
    ApplianceProfile.MIXED: _GENERIC_PROFILE,
    ApplianceProfile.MAINS_NILM: _GENERIC_PROFILE,
}

class OperatingThresholdSource(StrEnum):
    PROFILE_DEFAULT = "profile_default"
    USER_OVERRIDE = "user_override"
    LEARNED_RECOMMENDATION = "learned_recommendation"


@dataclass(frozen=True, slots=True)
class OperatingDetectionProfile:
    on_threshold_w: float
    off_threshold_w: float
    on_dwell_seconds: float
    off_dwell_seconds: float
    merge_gap_seconds: float
    max_sample_gap_seconds: float
    emit_initial_transition: bool = False

    def __post_init__(self) -> None:
        values = (
            self.on_threshold_w,
            self.off_threshold_w,
            self.on_dwell_seconds,
            self.off_dwell_seconds,
            self.merge_gap_seconds,
            self.max_sample_gap_seconds,
        )
        if any(not math.isfinite(value) for value in values):
            raise ValueError("Operating detection values must be finite.")
        if self.on_threshold_w <= self.off_threshold_w or self.off_threshold_w < 0.0:
            raise ValueError(
                "on_threshold_w must be greater than off_threshold_w >= 0."
            )
        if self.on_dwell_seconds < 0.0 or self.off_dwell_seconds < 0.0:
            raise ValueError("Dwell values must be nonnegative.")
        if self.merge_gap_seconds < 0.0:
            raise ValueError("merge_gap_seconds must be nonnegative.")
        if self.max_sample_gap_seconds <= 0.0:
            raise ValueError("max_sample_gap_seconds must be positive.")


@dataclass(frozen=True, slots=True)
class ResolvedOperatingDetection:
    profile: OperatingDetectionProfile
    source: OperatingThresholdSource
    appliance_profile: ApplianceProfile
    circuit_mode: CircuitMode


class OperatingState(StrEnum):
    UNKNOWN = "unknown"
    OFF = "off"
    PENDING_ON = "pending_on"
    RUNNING = "running"
    PENDING_OFF = "pending_off"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class OperatingStateSnapshot:
    state: OperatingState
    stable_state: OperatingState
    state_since: datetime | None
    candidate_since: datetime | None
    last_sample_at: datetime | None
    last_power_w: float | None
    on_threshold_w: float
    off_threshold_w: float
    threshold_source: OperatingThresholdSource
    transition_reason: str
    pump_evidence: str | None = None
    operating_match: str | None = None


@dataclass(frozen=True, slots=True)
class OperatingDetectionResult:
    snapshot: OperatingStateSnapshot
    events: tuple[CircuitEvent, ...] = ()


@dataclass(frozen=True, slots=True)
class _TransitionSample:
    timestamp: datetime
    power_w: float
    reactive_power: float | None = None
    leg_a_power_w: float | None = None
    leg_b_power_w: float | None = None
    real_power_updated_at: datetime | None = None
    reactive_power_updated_at: datetime | None = None
    leg_a_power_updated_at: datetime | None = None
    leg_b_power_updated_at: datetime | None = None


def _transition_features(
    pre_samples: tuple[_TransitionSample, ...],
    post_samples: tuple[_TransitionSample, ...],
    *,
    transition_timestamp: datetime | None,
) -> dict[str, Any]:
    pre = tuple(sample for sample in pre_samples if math.isfinite(sample.power_w))
    post = tuple(sample for sample in post_samples if math.isfinite(sample.power_w))
    features: dict[str, Any] = {
        "pre_sample_count": len(pre),
        "post_sample_count": len(post),
        "transition_pre_sample_count": len(pre),
        "transition_post_sample_count": len(post),
        "transition_evidence_version": 1,
    }
    if transition_timestamp is not None:
        features["transition_timestamp"] = transition_timestamp.isoformat()
    if pre:
        pre_values = [sample.power_w for sample in pre]
        pre_median = float(median(pre_values))
        features["pre_power_median_w"] = pre_median
        features["pre_power_spread_w"] = float(
            median([abs(value - pre_median) for value in pre_values])
        )
        features["transition_window_start"] = pre[-1].timestamp.isoformat()
    if post:
        post_values = [sample.power_w for sample in post]
        post_median = float(median(post_values))
        features["post_power_median_w"] = post_median
        features["post_plateau_power_w"] = post_median
        features["post_power_spread_w"] = float(
            median([abs(value - post_median) for value in post_values])
        )
        features["transition_window_end"] = (
            transition_timestamp or post[0].timestamp
        ).isoformat()
    if pre and post:
        features["transition_delta_w"] = post_median - pre_median
        features["transition_spread_w"] = (
            features["pre_power_spread_w"] + features["post_power_spread_w"]
        )
        features["transition_timing_uncertainty_s"] = (
            (transition_timestamp or post[0].timestamp) - pre[-1].timestamp
        ).total_seconds()
        features["transition_quality"] = "measured"
    elif post:
        features["transition_quality"] = "partial"
    else:
        features["transition_quality"] = "legacy_fallback"
    electrical_dimension_features = (
        _transition_dimension_features(
            pre_samples,
            post_samples,
            dimension="var",
            value_attribute="reactive_power",
            updated_at_attribute="reactive_power_updated_at",
            convention=_TRANSITION_VAR_CONVENTION,
        ),
        _transition_dimension_features(
            pre_samples,
            post_samples,
            dimension="leg_a_w",
            value_attribute="leg_a_power_w",
            updated_at_attribute="leg_a_power_updated_at",
            convention=_TRANSITION_LEG_W_CONVENTION,
        ),
        _transition_dimension_features(
            pre_samples,
            post_samples,
            dimension="leg_b_w",
            value_attribute="leg_b_power_w",
            updated_at_attribute="leg_b_power_updated_at",
            convention=_TRANSITION_LEG_W_CONVENTION,
        ),
    )
    if any(
        dimension_features.get(f"transition_{dimension}_alignment_status")
        != "missing"
        for dimension_features, dimension in zip(
            electrical_dimension_features,
            ("var", "leg_a_w", "leg_b_w"),
            strict=True,
        )
    ):
        features["transition_electrical_evidence_version"] = (
            _TRANSITION_ELECTRICAL_EVIDENCE_VERSION
        )
        for dimension_features in electrical_dimension_features:
            features.update(dimension_features)
    return features


def _transition_dimension_features(
    pre_samples: tuple[_TransitionSample, ...],
    post_samples: tuple[_TransitionSample, ...],
    *,
    dimension: str,
    value_attribute: str,
    updated_at_attribute: str,
    convention: str,
) -> dict[str, Any]:
    """Return explicit, complete evidence for one optional transition dimension."""

    all_samples = (*pre_samples, *post_samples)
    values_by_sample = [
        (
            _finite_or_none(getattr(sample, value_attribute)),
            _transition_dimension_alignment_status(sample, updated_at_attribute),
        )
        for sample in all_samples
    ]
    valid_count = sum(
        value is not None and status == "aligned"
        for value, status in values_by_sample
    )
    coverage = valid_count / len(all_samples) if all_samples else 0.0
    statuses = [status for _value, status in values_by_sample]
    has_missing_values = any(value is None for value, _status in values_by_sample)
    status = (
        "missing"
        if not all_samples
        else "stale"
        if "stale" in statuses
        else "misaligned"
        if "misaligned" in statuses
        else "missing"
        if has_missing_values or "missing" in statuses
        else "partial"
        if coverage < 1.0 or not pre_samples or not post_samples
        else "aligned"
    )
    features: dict[str, Any] = {
        f"transition_{dimension}_coverage": coverage,
        f"transition_{dimension}_alignment_status": status,
    }
    if status != "aligned" or not pre_samples or not post_samples:
        return features

    pre_values = [
        float(getattr(sample, value_attribute)) for sample in pre_samples
    ]
    post_values = [
        float(getattr(sample, value_attribute)) for sample in post_samples
    ]
    pre_median = float(median(pre_values))
    post_median = float(median(post_values))
    support = (*pre_samples, *post_samples)
    features.update(
        {
            f"transition_{dimension}_pre_median": pre_median,
            f"transition_{dimension}_post_median": post_median,
            f"transition_delta_{dimension}": post_median - pre_median,
            f"transition_{dimension}_spread": float(
                median([abs(value - pre_median) for value in pre_values])
                + median([abs(value - post_median) for value in post_values])
            ),
            f"transition_{dimension}_support_oldest": min(
                sample.timestamp for sample in support
            ).isoformat(),
            f"transition_{dimension}_support_newest": max(
                sample.timestamp for sample in support
            ).isoformat(),
            f"transition_{dimension}_window_start": (
                pre_samples[-1].timestamp.isoformat()
            ),
            f"transition_{dimension}_window_end": (
                post_samples[0].timestamp.isoformat()
            ),
            f"transition_{dimension}_convention": convention,
        }
    )
    return features


def _transition_dimension_alignment_status(
    sample: _TransitionSample,
    updated_at_attribute: str,
) -> str:
    """Classify a transition sample without allowing stale evidence to pass."""

    updated_at = getattr(sample, updated_at_attribute)
    if updated_at is None:
        return "missing"
    real_updated_at = sample.real_power_updated_at
    if real_updated_at is None:
        return "missing"
    try:
        if abs((sample.timestamp - updated_at).total_seconds()) > (
            _TRANSITION_ELECTRICAL_ALIGNMENT_SECONDS
        ):
            return "stale"
        if abs((real_updated_at - updated_at).total_seconds()) > (
            _TRANSITION_ELECTRICAL_ALIGNMENT_SECONDS
        ):
            return "misaligned"
    except TypeError:
        return "misaligned"
    return "aligned"


def _transition_sample(
    sample: NormalizedCircuitSample,
    watts: float,
) -> _TransitionSample:
    """Capture only direct, timestamp-aligned values already on a sample."""

    real_updated_at = _sample_source_updated_at(sample, SensorRole.REAL_POWER)
    # Aggregated leg samples retain the oldest real-power source timestamp, so
    # this is evidence for both legs only when both underlying legs are fresh.
    return _TransitionSample(
        timestamp=sample.timestamp,
        power_w=watts,
        reactive_power=_finite_or_none(getattr(sample, "reactive_power", None)),
        leg_a_power_w=_finite_or_none(getattr(sample, "leg_a_real_power", None)),
        leg_b_power_w=_finite_or_none(getattr(sample, "leg_b_real_power", None)),
        real_power_updated_at=real_updated_at,
        reactive_power_updated_at=_sample_source_updated_at(
            sample, SensorRole.REACTIVE_POWER
        ),
        leg_a_power_updated_at=real_updated_at,
        leg_b_power_updated_at=real_updated_at,
    )


def _sample_source_updated_at(
    sample: NormalizedCircuitSample,
    role: SensorRole,
) -> datetime | None:
    for source_role, timestamp in getattr(sample, "source_updated_at_by_role", ()):
        if source_role is role or str(source_role) == role.value:
            return timestamp if isinstance(timestamp, datetime) else None
    return None


def _pump_reading(sample: NormalizedCircuitSample, watts: float) -> dict[str, float]:
    """Use only electrical readings taken with this power measurement."""
    times = dict(getattr(sample, "source_updated_at_by_role", ()))
    real_at = times.get(SensorRole.REAL_POWER)
    point = {"w": watts}
    for role, key, value in (
        (SensorRole.POWER_FACTOR, "pf", sample.power_factor),
        (SensorRole.REACTIVE_POWER, "var", sample.reactive_power),
    ):
        if value is None or not math.isfinite(value):
            continue
        if times:
            stamp = times.get(role)
            if stamp is None or real_at is None:
                continue
            try:
                if any(
                    not 0
                    <= (sample.timestamp - at).total_seconds()
                    <= _TRANSITION_ELECTRICAL_ALIGNMENT_SECONDS
                    for at in (stamp, real_at)
                ):
                    continue
            except TypeError:
                continue
        if role is SensorRole.POWER_FACTOR:
            if abs(value) > 1:
                continue
            value = abs(value)
        point[key] = value
    return point


def _pump_medians(points: deque[dict[str, float]], minimum: int) -> dict[str, float]:
    result = {}
    for key in ("w", "pf", "var"):
        values = [point[key] for point in points if key in point]
        if len(values) >= minimum:
            result[key] = median(values)
    return result


@dataclass(frozen=True, slots=True)
class PumpWater:
    """Optional observations used to learn from completed runs only."""

    flow: bool | None = None
    pressure_kpa: float | None = None
    recovery_kpa: float = DEFAULT_PRESSURE_RECOVERY_KPA
    pressure_entity: str = ""
    learning_enabled: bool = True
    flow_at: datetime | None = None
    pressure_at: datetime | None = None
    flow_entity: str = ""

    @property
    def source_key(self) -> str | None:
        """Keep retained signatures scoped to the same selected water sources."""
        if not self.learning_enabled:
            return None
        source = (self.pressure_entity, self.flow_entity)
        return hashlib.sha256(repr(source).encode()).hexdigest()[:16]


def _same_pump_load(point: dict[str, float], known: dict[str, float]) -> bool:
    if abs(point["w"] - known["w"]) > known["w"] * 0.075:
        return False
    shared = (point.keys() & known.keys()) - {"w"}
    return bool(shared) and all(
        abs(point[key] - known[key])
        <= (0.05 if key == "pf" else max(6, 0.12 * known["w"]))
        for key in shared
    )


class _PumpSignature:
    """Compare with the current run and recent eligible stops on this circuit."""

    def __init__(self) -> None:
        self.run: deque[dict[str, float]] = deque(maxlen=12)
        self.cycles: deque[dict[str, float]] = deque(maxlen=9)
        self.residual: dict[str, float] = {}
        self.stop_water: PumpWater | None = None
        self.water_source: str | None = None
        self.water_runs: deque[tuple[str, dict[str, float]]] = deque(maxlen=48)
        self.water_backgrounds: deque[tuple[str, dict[str, float]]] = deque(maxlen=48)
        self.recoveries: deque[tuple[str, float, bool]] = deque(maxlen=16)
        self.point: dict[str, float] = {}
        self.last_at: datetime | None = None

    def set_water_source(self, water: PumpWater | None) -> None:
        source = water.source_key if water else None
        if source != self.water_source:
            self.water_source = source
            self.residual = {}
            self.run.clear()
            self.stop_water = None

    def _water_match(self, history: deque[tuple[str, dict[str, float]]]) -> bool:
        return (
            sum(
                _same_pump_load(self.point, point)
                for source, point in history
                if source == self.water_source
            )
            >= 2
        )

    def classify(self, sample: NormalizedCircuitSample, watts: float) -> str:
        point = self.point = _pump_reading(sample, watts)
        if len(point) == 1:
            self.residual = {}
            return "power_only"
        # A repeated post-stop load is stronger evidence than incidental overlap.
        if self._water_match(self.water_backgrounds):
            return "background"
        supported = self._water_match(self.water_runs)
        ref = _pump_medians(self.run, _OPERATING_LEARNING_MIN_SAMPLES)
        if not ref and supported:
            return "water_pattern"
        # Follow a continuous residual through additional loads switching off.
        # A changed load breaks continuity even if the circuit never reaches zero.
        previous = self.residual
        if previous:
            if _same_pump_load(point, previous):
                return "background"
            self.residual = {}
            ref = previous
        can_stop = bool(ref)
        if not ref:
            ref = _pump_medians(self.cycles, 1)
        shared = (point.keys() & ref.keys()) - {"w"}
        if not shared:
            return "power_only"
        expected = ref["w"]
        changed = "pf" in shared and abs(point["pf"] - ref["pf"]) >= 0.1
        if "var" in shared:
            # A speed change can reduce watts and VAR in the same proportion.
            ratio_change = abs(point["var"] / watts - ref["var"] / expected)
            changed |= ratio_change >= 0.25 or (
                ratio_change >= 0.1
                and abs(point["var"] - ref["var"]) >= 0.45 * expected
            )
        if can_stop and watts <= 0.7 * expected and changed:
            if previous:
                self.residual = point
            return "background"
        if supported:
            return "water_pattern"
        if changed or not 0.7 * expected <= watts <= 1.3 * expected:
            return "power_only"
        return "matched"

    def record_running(
        self, sample: NormalizedCircuitSample, water: PumpWater | None
    ) -> None:
        at = (
            _sample_source_updated_at(sample, SensorRole.REAL_POWER) or sample.timestamp
        )
        if len(self.point) > 1 and at != self.last_at:
            if water and water.learning_enabled:
                if water.flow is True:
                    self.point["flow"] = 1.0
                    self.point["flow_at"] = (water.flow_at or at).timestamp()
                if water.pressure_kpa is not None:
                    self.point["pressure"] = water.pressure_kpa
                    self.point["pressure_at"] = (water.pressure_at or at).timestamp()
            self.run.append(self.point)
            self.last_at = at

    def _recovery_threshold(self, source: str, fallback: float) -> float:
        """Use only earlier stops from this meter, including weak recoveries."""
        # Prefer stops independently confirmed by flow. Pressure-only installations
        # can still learn, without selecting just rises that passed the old cutoff.
        recent = [(v, flow) for key, v, flow in self.recoveries if key == source]
        values = [v for v, flow in recent if flow]
        if len(values) < 5:
            values = [v for v, _ in recent]
        if len(values) < 5:
            return fallback
        typical = median(values)
        spread = median(abs(value - typical) for value in values)
        if typical <= 3 * spread:
            return fallback
        # Keep a margin below a typical recovery and bound adaptation on noisy lines.
        return min(4 * fallback, max(fallback / 4, typical / 2))

    def _before_stop(self, key: str) -> list[float]:
        """Require distinct water reports, even when power updates more often."""
        readings = {}
        for point in reversed(self.run):
            if key not in point:
                break
            readings[point[f"{key}_at"]] = point[key]
            if len(readings) == _OPERATING_LEARNING_MIN_SAMPLES:
                return list(readings.values())
        return []

    def stop_features(
        self, background: bool, water: PumpWater | None
    ) -> dict[str, Any]:
        running = _pump_medians(self.run, _OPERATING_LEARNING_MIN_SAMPLES)
        features: dict[str, Any] = {
            f"pump_running_{key}": value for key, value in running.items()
        }
        if background:
            features.update({f"pump_idle_{k}": v for k, v in self.point.items()})
        # Pressure can fluctuate during continuing water use on a shared supply.
        edge = self.stop_water
        if (
            water
            and edge
            and self.water_source is not None
            and edge.source_key == self.water_source
            and water.flow is not True
            and edge.flow is not True
            and len(running) > 1
        ):
            flow = (
                water.flow is False
                and edge.flow is False
                and bool(self._before_stop("flow"))
            )
            before = self._before_stop("pressure")
            recovery = False
            if edge.pressure_kpa is not None and before:
                threshold = self._recovery_threshold(
                    self.water_source, water.recovery_kpa
                )
                rise = edge.pressure_kpa - max(before)
                features.update(
                    pump_pressure_rise_kpa=rise,
                    pump_pressure_threshold_kpa=threshold,
                )
                recovery = rise >= threshold
            if flow or "pump_pressure_rise_kpa" in features:
                features["pump_water_source"] = self.water_source
            if flow or recovery:
                features["pump_water_support"] = (
                    "both" if flow and recovery else "flow" if flow else "pressure"
                )
        return features

    def learn(self, event: CircuitEvent) -> None:
        if event.event_type is not EventType.STOP:
            return
        self.run.clear()
        self.residual = {}
        if not event.features.get("baseline_eligible", True):
            return
        rise = event.features.get("pump_pressure_rise_kpa")
        source = event.features.get("pump_water_source")
        support = event.features.get("pump_water_support")
        if (
            isinstance(source, str)
            and isinstance(rise, (int, float))
            and math.isfinite(rise)
        ):
            self.recoveries.append((source, rise, support in ("flow", "both")))
        supported = isinstance(source, str) and support in ("flow", "pressure", "both")
        if supported and self.last_at is None:
            self.water_source = source
        for stage, history, water_history in (
            ("running", self.cycles, self.water_runs),
            ("idle", None, self.water_backgrounds),
        ):
            point = {
                key: value
                for key in ("w", "pf", "var")
                if isinstance(
                    value := event.features.get(f"pump_{stage}_{key}"), (int, float)
                )
                and math.isfinite(value)
            }
            if point.get("w", 0) > 0 and len(point) > 1:
                if history is not None:
                    history.append(point)
                elif self.last_at is not None or supported:
                    self.residual = point
                if supported:
                    water_history.append((source, point))


def resolve_operating_detection(
    config: CircuitConfig,
    overrides: dict[str, Any] | None = None,
    recommendation: dict[str, Any] | None = None,
    source_hint: OperatingThresholdSource | str | None = None,
) -> ResolvedOperatingDetection:
    defaults = dict(
        _PROFILE_DEFAULTS.get(config.appliance_profile, _GENERIC_PROFILE)
        if supports_direct_appliance_analysis(config)
        else _GENERIC_PROFILE
    )
    source = OperatingThresholdSource.PROFILE_DEFAULT
    raw = recommendation or {}
    if raw:
        source = OperatingThresholdSource.LEARNED_RECOMMENDATION
    if overrides:
        raw = overrides
        source = (
            _coerce_operating_threshold_source(source_hint)
            or OperatingThresholdSource.USER_OVERRIDE
        )
    values = {
        "on_threshold_w": _float_value(
            raw.get(OPERATING_ON_THRESHOLD_W),
            defaults["on_threshold_w"],
        ),
        "off_threshold_w": _float_value(
            raw.get(OPERATING_OFF_THRESHOLD_W),
            defaults["off_threshold_w"],
        ),
        "on_dwell_seconds": _float_value(
            raw.get(OPERATING_ON_DWELL_SECONDS),
            defaults["on_dwell_seconds"],
        ),
        "off_dwell_seconds": _float_value(
            raw.get(OPERATING_OFF_DWELL_SECONDS),
            defaults["off_dwell_seconds"],
        ),
        "merge_gap_seconds": _float_value(
            raw.get(OPERATING_MERGE_GAP_SECONDS),
            defaults["merge_gap_seconds"],
        ),
        "max_sample_gap_seconds": _float_value(
            raw.get(OPERATING_MAX_SAMPLE_GAP_SECONDS),
            defaults["max_sample_gap_seconds"],
        ),
    }
    profile = OperatingDetectionProfile(**values)
    return ResolvedOperatingDetection(
        profile=profile,
        source=source,
        appliance_profile=config.appliance_profile,
        circuit_mode=config.mode,
    )


def operating_detection_override_settings(
    settings: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(settings, Mapping):
        return {}
    return {
        key: settings[key]
        for key in OPERATING_DETECTION_OVERRIDE_FIELDS
        if key in settings
    }


def operating_detection_source_hint(
    settings: Mapping[str, Any] | None,
) -> OperatingThresholdSource | None:
    if not isinstance(settings, Mapping):
        return None
    return _coerce_operating_threshold_source(
        settings.get(OPERATING_DETECTION_SOURCE),
    )


def resolve_operating_detection_from_settings(
    config: CircuitConfig,
    settings: Mapping[str, Any] | None,
) -> ResolvedOperatingDetection:
    return resolve_operating_detection(
        config,
        overrides=operating_detection_override_settings(settings),
        source_hint=operating_detection_source_hint(settings),
    )


def operating_snapshot_to_dict(snapshot: OperatingStateSnapshot) -> dict[str, Any]:
    return {
        **({"pump_evidence": snapshot.pump_evidence} if snapshot.pump_evidence else {}),
        **(
            {"operating_match": snapshot.operating_match}
            if snapshot.operating_match
            else {}
        ),
        "state": snapshot.state.value,
        "stable_state": snapshot.stable_state.value,
        "state_since": _isoformat_or_none(snapshot.state_since),
        "candidate_since": _isoformat_or_none(snapshot.candidate_since),
        "last_sample_at": _isoformat_or_none(snapshot.last_sample_at),
        "last_power_w": snapshot.last_power_w,
        "on_threshold_w": snapshot.on_threshold_w,
        "off_threshold_w": snapshot.off_threshold_w,
        "threshold_source": snapshot.threshold_source.value,
        "transition_reason": snapshot.transition_reason,
    }


def operating_state_is_running(
    snapshot: OperatingStateSnapshot | Mapping[str, Any] | None,
) -> bool | None:
    if snapshot is None:
        return None
    if isinstance(snapshot, Mapping):
        state_value = str(snapshot.get("state", "")).strip().lower()
        stable_state_value = str(
            snapshot.get("stable_state", state_value)
        ).strip().lower()
    else:
        state_value = snapshot.state.value
        stable_state_value = snapshot.stable_state.value
    if state_value in {
        OperatingState.UNKNOWN.value,
        OperatingState.UNAVAILABLE.value,
    }:
        return None
    return stable_state_value == OperatingState.RUNNING.value


class OperatingStateMachine:
    def __init__(
        self,
        resolved: ResolvedOperatingDetection,
        *,
        voltage_sag_ratio: float = 0.08,
        retained_run_start: datetime | None = None,
    ) -> None:
        self._resolved = resolved
        self._profile = resolved.profile
        self._voltage_sag_ratio = voltage_sag_ratio
        self._state = OperatingState.UNKNOWN
        self._stable_state = OperatingState.UNKNOWN
        self._state_since: datetime | None = None
        self._candidate_since: datetime | None = None
        self._last_sample_at: datetime | None = None
        self._last_valid_power_at: datetime | None = None
        self._last_power_w: float | None = None
        self._last_on_power_w: float | None = None
        self._run_started_at: datetime | None = None
        self._retained_run_start = retained_run_start
        self.pump = (
            _PumpSignature() if resolved.appliance_profile in WATER_PUMP_PROFILES
            else None
        )
        self._pump_evidence: str | None = None
        self._operating_match: str | None = None
        self._water_cycle = False
        self._stable_off_power_w: deque[float] = deque(
            maxlen=_OPERATING_LEARNING_SAMPLE_LIMIT
        )
        self._stable_running_power_w: deque[float] = deque(
            maxlen=_OPERATING_LEARNING_SAMPLE_LIMIT
        )
        self._off_transition_context: deque[_TransitionSample] = deque(
            maxlen=_TRANSITION_CONTEXT_SAMPLE_LIMIT
        )
        self._running_transition_context: deque[_TransitionSample] = deque(
            maxlen=_TRANSITION_CONTEXT_SAMPLE_LIMIT
        )
        self._pending_transition_kind: str | None = None
        self._pending_transition_pre: tuple[_TransitionSample, ...] = ()
        self._pending_transition_post: deque[_TransitionSample] = deque(
            maxlen=_TRANSITION_CONTEXT_SAMPLE_LIMIT
        )
        self._pending_transition_first_post_at: datetime | None = None
        self._pending_running_step_pre: tuple[_TransitionSample, ...] = ()
        self._pending_running_step_post: deque[_TransitionSample] = deque(
            maxlen=_TRANSITION_CONTEXT_SAMPLE_LIMIT
        )
        self._pending_running_step_first_post_at: datetime | None = None
        self._last_running_step_at: datetime | None = None
        self._run_idle_upper_w: float | None = None
        self._run_idle_sample_count = 0
        self._nominal_voltage: float | None = None
        self._sag_emitted_for_run = False
        self._transition_reason = "startup"

    def process(
        self, sample: NormalizedCircuitSample, *, pump_water: PumpWater | None = None
    ) -> OperatingDetectionResult:
        if self._last_sample_at is not None:
            if sample.timestamp < self._last_sample_at:
                return self._result("out_of_order_sample_ignored")
            if sample.timestamp == self._last_sample_at:
                return self._result("duplicate_timestamp_ignored")

        if (
            self._last_sample_at is not None
            and (sample.timestamp - self._last_sample_at).total_seconds()
            > self._profile.max_sample_gap_seconds
        ):
            self._clear_learning_state()
            self._clear_transition_context()
            self._reset_pending_state(sample.timestamp)

        self._last_sample_at = sample.timestamp
        watts = _finite_or_none(sample.real_power)
        self._last_power_w = watts
        self._pump_evidence = None
        self._operating_match = getattr(sample, "operating_match", None)

        if watts is None:
            return self._handle_invalid_or_missing_power(sample)

        if self._last_valid_power_at is None and self._retained_run_start is not None:
            self._run_started_at = self._retained_run_start
            self._state_since = self._retained_run_start
            self._state = self._stable_state = OperatingState.RUNNING

        self._last_valid_power_at = sample.timestamp
        if self.pump:
            self.pump.set_water_source(pump_water)
        if self.pump and watts > self._profile.off_threshold_w:
            self._pump_evidence = self.pump.classify(sample, watts)
        elif self.pump and self._stable_state is not OperatingState.RUNNING:
            self.pump.residual = {}
            self.pump.run.clear()
        if self._pump_evidence != "background":
            self._record_stable_learning_sample(sample, watts)

        if self._state is OperatingState.UNKNOWN:
            return self._initialize_from_first_valid_sample(sample, watts)

        if self._stable_state in {
            OperatingState.UNKNOWN,
            OperatingState.UNAVAILABLE,
        }:
            result = self._process_from_unknown(sample, watts)
        elif self._stable_state is OperatingState.OFF:
            result = self._process_from_off(sample, watts)
        else:
            result = self._process_from_running(sample, watts, pump_water)

        if (
            self._state is OperatingState.RUNNING
            and self._stable_state is OperatingState.RUNNING
        ):
            if self.pump:
                self.pump.record_running(sample, pump_water)
            step_event = self._detect_running_power_step(sample, watts)
            if step_event is not None:
                result = OperatingDetectionResult(
                    snapshot=result.snapshot,
                    events=(*result.events, step_event),
                )

        if (
            self._stable_state is OperatingState.RUNNING
            and watts is not None
            and self._state is not OperatingState.PENDING_OFF
        ):
            self._last_on_power_w = watts
            if not self._sag_emitted_for_run:
                sag_event = self._detect_voltage_sag(sample)
                if sag_event is not None:
                    result = OperatingDetectionResult(
                        snapshot=result.snapshot,
                        events=(*result.events, sag_event),
                    )
                    self._sag_emitted_for_run = True

        return result

    def _can_start(self, watts: float) -> bool:
        return (
            watts >= self._profile.on_threshold_w
            or (
                self._operating_match == "active"
                and watts > self._profile.off_threshold_w
            )
        ) and self._pump_evidence != "background"

    def _initialize_from_first_valid_sample(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> OperatingDetectionResult:
        if self._can_start(watts):
            if self._profile.on_dwell_seconds <= 0.0:
                self._set_running(sample.timestamp, emit_event=False, start_known=False)
                return self._result("initial_running_without_event")
            self._state = OperatingState.PENDING_ON
            self._stable_state = OperatingState.UNKNOWN
            self._candidate_since = sample.timestamp
            self._transition_reason = "initial_above_on_threshold"
            return self._result(self._transition_reason)

        self._state = OperatingState.OFF
        self._stable_state = OperatingState.OFF
        self._state_since = sample.timestamp
        self._candidate_since = None
        self._transition_reason = "initial_below_on_threshold"
        self._append_transition_context(self._off_transition_context, sample, watts)
        if sample.voltage is not None:
            self._nominal_voltage = sample.voltage
        return self._result(self._transition_reason)

    def _process_from_off(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> OperatingDetectionResult:
        if self._can_start(watts):
            if self._state is not OperatingState.PENDING_ON:
                self._state = OperatingState.PENDING_ON
                self._candidate_since = sample.timestamp
                self._begin_pending_transition(
                    "start", sample, watts, self._off_transition_context
                )
                self._transition_reason = "pending_on"
                return self._result(self._transition_reason)
            self._append_pending_transition_sample(sample, watts)
            if self._candidate_since is not None and (
                sample.timestamp - self._candidate_since
            ).total_seconds() >= self._profile.on_dwell_seconds:
                event_timestamp = self._candidate_since
                features = _power_features(sample, "startup_power_w", watts)
                features.update(self._pending_transition_features(event_timestamp))
                self._set_running(
                    sample.timestamp,
                    emit_event=True,
                    start_known=True,
                )
                return OperatingDetectionResult(
                    snapshot=self._snapshot("confirmed_start"),
                    events=(
                        CircuitEvent(
                            timestamp=event_timestamp,
                            circuit_id=sample.circuit_id,
                            event_type=EventType.START,
                            features=features,
                        ),
                    ),
                )
            return self._result("pending_on")

        return self._set_off_without_event(
            sample,
            reason=(
                "pending_on_cancelled"
                if watts > self._profile.off_threshold_w
                else "off_below_threshold"
            ),
        )

    def _process_from_running(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
        pump_water: PumpWater | None,
    ) -> OperatingDetectionResult:
        if (
            self._operating_match == "water_cycle"
            and watts >= self._profile.on_threshold_w
        ):
            self._water_cycle = True
        if (
            watts <= self._profile.off_threshold_w
            or self._pump_evidence == "background"
            or (
                self._operating_match == "idle" and watts < self._profile.on_threshold_w
            )
        ):
            if self._state is not OperatingState.PENDING_OFF:
                if self.pump:
                    self.pump.stop_water = pump_water
                self._clear_pending_running_step()
                self._state = OperatingState.PENDING_OFF
                self._candidate_since = sample.timestamp
                self._begin_pending_transition(
                    "stop", sample, watts, self._running_transition_context
                )
                self._transition_reason = "pending_off"
                return self._result(self._transition_reason)
            self._append_pending_transition_sample(sample, watts)
            # Only accept a delayed meter report near the electrical edge.
            # An unrelated change late in the stop dwell cannot label the run.
            if (
                self.pump
                and self._candidate_since is not None
                and (sample.timestamp - self._candidate_since).total_seconds()
                <= _TRANSITION_ELECTRICAL_ALIGNMENT_SECONDS
            ):
                self.pump.stop_water = pump_water
            dwell = self._profile.off_dwell_seconds
            # Bridge a low-power wash step only while above the learned idle level.
            if self._water_cycle and self._operating_match in {
                "above_standby",
                "water_cycle",
            }:
                dwell = max(dwell, self._profile.merge_gap_seconds)
            if (
                self._candidate_since is not None
                and (sample.timestamp - self._candidate_since).total_seconds() >= dwell
            ):
                event_timestamp = self._candidate_since
                run_started_at = self._run_started_at
                features = _power_features(
                    sample,
                    "stop_power_w",
                    self._last_on_power_w or watts,
                )
                features.update(self._pending_transition_features(event_timestamp))
                if self.pump:
                    features.update(
                        self.pump.stop_features(
                            self._pump_evidence == "background", pump_water
                        )
                    )
                if run_started_at is not None and event_timestamp is not None:
                    features["run_duration_s"] = (
                        event_timestamp - run_started_at
                    ).total_seconds()
                    if run_started_at == self._retained_run_start:
                        # The detector could not observe the full run across restart.
                        features["baseline_eligible"] = False
                        if self._last_on_power_w is None:
                            features["transition_reason"] = "source_data_unavailable"
                running_values = list(self._stable_running_power_w)
                if (
                    self._run_idle_upper_w is not None
                    and self._run_idle_sample_count
                    >= _OPERATING_LEARNING_MIN_SAMPLES
                    and len(running_values) >= _OPERATING_LEARNING_MIN_SAMPLES
                ):
                    features.update(
                        {
                            OPERATING_IDLE_UPPER_W: self._run_idle_upper_w,
                            OPERATING_RUNNING_LOWER_W: build_baseline(
                                "operating_running_power_w",
                                running_values,
                            ).p10,
                            OPERATING_IDLE_SAMPLE_COUNT: self._run_idle_sample_count,
                            OPERATING_RUNNING_SAMPLE_COUNT: len(running_values),
                        }
                    )
                self._set_off(sample.timestamp)
                if run_started_at is None:
                    return self._result("unknown_start_ended")
                return OperatingDetectionResult(
                    snapshot=self._snapshot("confirmed_stop"),
                    events=(
                        CircuitEvent(
                            timestamp=event_timestamp,
                            circuit_id=sample.circuit_id,
                            event_type=EventType.STOP,
                            features=features,
                        ),
                    ),
                )
            return self._result("pending_off")

        pending_off_cancelled = self._state is OperatingState.PENDING_OFF
        self._state = OperatingState.RUNNING
        self._stable_state = OperatingState.RUNNING
        self._candidate_since = None
        self._clear_pending_transition()
        if pending_off_cancelled:
            self._clear_pending_running_step()
            self._running_transition_context.clear()
        self._transition_reason = (
            "pending_off_cancelled"
            if watts < self._profile.on_threshold_w
            else "running_above_threshold"
        )
        return self._result(self._transition_reason)

    def _process_from_unknown(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> OperatingDetectionResult:
        if self._can_start(watts):
            if self._candidate_since is not None and (
                sample.timestamp - self._candidate_since
            ).total_seconds() >= self._profile.on_dwell_seconds:
                self._set_running(
                    sample.timestamp,
                    emit_event=False,
                    start_known=False,
                )
                return self._result("initial_running_without_event")
            self._state = OperatingState.PENDING_ON
            self._stable_state = OperatingState.UNKNOWN
            self._candidate_since = self._candidate_since or sample.timestamp
            self._transition_reason = "initial_above_on_threshold"
            return self._result(self._transition_reason)

        return self._set_off_without_event(
            sample,
            reason="initial_above_threshold_cancelled",
        )

    def _set_running(
        self,
        timestamp: datetime,
        *,
        emit_event: bool,
        start_known: bool,
    ) -> None:
        self._state = OperatingState.RUNNING
        self._stable_state = OperatingState.RUNNING
        effective_timestamp = self._candidate_since or timestamp
        self._state_since = effective_timestamp
        self._candidate_since = None
        self._transition_reason = "confirmed_start"
        self._run_started_at = (
            effective_timestamp if emit_event and start_known else None
        )
        self._water_cycle = self._operating_match == "water_cycle"
        if len(self._stable_off_power_w) >= _OPERATING_LEARNING_MIN_SAMPLES:
            self._run_idle_upper_w = build_baseline(
                "operating_idle_power_w",
                list(self._stable_off_power_w),
            ).p90
            self._run_idle_sample_count = len(self._stable_off_power_w)
        else:
            self._run_idle_upper_w = None
            self._run_idle_sample_count = 0
        self._stable_off_power_w.clear()
        self._stable_running_power_w.clear()
        if self.pump:
            self.pump.run.clear()
            self.pump.residual = {}
        self._sag_emitted_for_run = False
        self._clear_transition_context()

    def _set_off(self, timestamp: datetime) -> None:
        self._state = OperatingState.OFF
        self._stable_state = OperatingState.OFF
        self._state_since = self._candidate_since or timestamp
        self._candidate_since = None
        self._transition_reason = "confirmed_stop"
        self._run_started_at = None
        self._run_idle_upper_w = None
        self._run_idle_sample_count = 0
        self._last_on_power_w = None
        self._sag_emitted_for_run = False
        self._clear_transition_context()

    def _set_unavailable(self, timestamp: datetime, *, reason: str) -> None:
        self._state = OperatingState.UNAVAILABLE
        self._stable_state = OperatingState.UNAVAILABLE
        self._state_since = timestamp
        self._candidate_since = None
        self._transition_reason = reason
        self._run_started_at = None
        self._clear_learning_state()
        self._clear_transition_context()
        self._last_on_power_w = None
        self._sag_emitted_for_run = False

    def _reset_pending_state(self, timestamp: datetime) -> None:
        if self._state is OperatingState.PENDING_ON:
            self._state = (
                OperatingState.OFF
                if self._stable_state is OperatingState.OFF
                else self._stable_state
            )
            self._candidate_since = None
            self._transition_reason = "pending_on_reset_after_gap"
        elif self._state is OperatingState.PENDING_OFF:
            self._state = OperatingState.RUNNING
            self._stable_state = OperatingState.RUNNING
            self._candidate_since = None
            self._transition_reason = "pending_off_reset_after_gap"
        self._clear_pending_transition()

    def _record_stable_learning_sample(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> None:
        if (
            self._state is OperatingState.OFF
            and self._stable_state is OperatingState.OFF
            and watts < self._profile.on_threshold_w
        ):
            self._stable_off_power_w.append(watts)
            self._append_transition_context(self._off_transition_context, sample, watts)
        elif (
            self._state is OperatingState.RUNNING
            and self._stable_state is OperatingState.RUNNING
            and watts > self._profile.off_threshold_w
        ):
            self._stable_running_power_w.append(watts)
            self._append_transition_context(
                self._running_transition_context, sample, watts
            )

    def _append_transition_context(
        self,
        context: deque[_TransitionSample],
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> None:
        self._prune_transition_buffer(context, sample.timestamp)
        context.append(_transition_sample(sample, watts))

    def _prune_transition_buffer(
        self,
        buffer: deque[_TransitionSample],
        timestamp: datetime,
    ) -> None:
        while buffer and (
            timestamp - buffer[0].timestamp
        ).total_seconds() > _TRANSITION_CONTEXT_MAX_AGE_SECONDS:
            buffer.popleft()

    def _begin_pending_transition(
        self,
        kind: str,
        sample: NormalizedCircuitSample,
        watts: float,
        context: deque[_TransitionSample],
    ) -> None:
        self._prune_transition_buffer(context, sample.timestamp)
        self._pending_transition_kind = kind
        self._pending_transition_pre = tuple(context)
        self._pending_transition_post.clear()
        self._pending_transition_first_post_at = sample.timestamp
        self._pending_transition_post.append(_transition_sample(sample, watts))

    def _append_pending_transition_sample(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> None:
        if self._pending_transition_kind is not None:
            self._prune_transition_buffer(
                self._pending_transition_post, sample.timestamp
            )
            self._pending_transition_post.append(_transition_sample(sample, watts))

    def _pending_transition_features(
        self,
        transition_timestamp: datetime | None,
    ) -> dict[str, Any]:
        return _transition_features(
            self._pending_transition_pre,
            tuple(self._pending_transition_post),
            transition_timestamp=(
                self._pending_transition_first_post_at or transition_timestamp
            ),
        )

    def _clear_pending_transition(self) -> None:
        self._pending_transition_kind = None
        self._pending_transition_pre = ()
        self._pending_transition_post.clear()
        self._pending_transition_first_post_at = None

    def _clear_transition_context(self) -> None:
        self._off_transition_context.clear()
        self._running_transition_context.clear()
        self._clear_pending_transition()
        self._clear_pending_running_step()

    def _detect_running_power_step(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> CircuitEvent | None:
        if self._pending_running_step_pre:
            if self._running_step_candidate_expired(sample.timestamp):
                self._clear_pending_running_step()
            else:
                self._append_running_step_post(sample, watts)
                post = tuple(self._pending_running_step_post)
                if len(post) < _RUNNING_STEP_POST_SAMPLE_COUNT:
                    return None
                features = _transition_features(
                    self._pending_running_step_pre,
                    post,
                    transition_timestamp=post[0].timestamp,
                )
                spread = float(features.get("post_power_spread_w", math.inf))
                delta = _finite_or_none(features.get("transition_delta_w"))
                post_range = max(item.power_w for item in post) - min(
                    item.power_w for item in post
                )
                if (
                    delta is None
                    or abs(delta) < _RUNNING_STEP_MATERIAL_FLOOR_W
                    or spread > _RUNNING_STEP_MAX_POST_SPREAD_W
                    or post_range > _RUNNING_STEP_MAX_POST_SPREAD_W
                ):
                    self._clear_pending_running_step()
                    return None
                event_timestamp = (
                    self._pending_running_step_first_post_at or post[0].timestamp
                )
                self._last_running_step_at = event_timestamp
                self._clear_pending_running_step()
                features.update(
                    {
                        "transition_kind": "step",
                        "lifecycle_state_before": OperatingState.RUNNING.value,
                        "lifecycle_state_after": OperatingState.RUNNING.value,
                    }
                )
                return CircuitEvent(
                    timestamp=event_timestamp,
                    circuit_id=sample.circuit_id,
                    event_type=EventType.POWER_TRANSITION,
                    features=features,
                )

        if not self._running_step_cooldown_elapsed(sample.timestamp):
            return None
        pre = tuple(self._running_transition_context)[:-1]
        if len(pre) < 2:
            return None
        pre_median = float(median([item.power_w for item in pre]))
        pre_range = max(item.power_w for item in pre) - min(
            item.power_w for item in pre
        )
        if (
            pre_range > _RUNNING_STEP_MAX_POST_SPREAD_W
            or abs(watts - pre_median) < _RUNNING_STEP_MATERIAL_FLOOR_W
        ):
            return None
        self._pending_running_step_pre = pre
        self._pending_running_step_first_post_at = sample.timestamp
        self._pending_running_step_post.append(_transition_sample(sample, watts))
        return None

    def _append_running_step_post(
        self,
        sample: NormalizedCircuitSample,
        watts: float,
    ) -> None:
        self._prune_transition_buffer(self._pending_running_step_post, sample.timestamp)
        self._pending_running_step_post.append(_transition_sample(sample, watts))

    def _running_step_cooldown_elapsed(self, timestamp: datetime) -> bool:
        return self._last_running_step_at is None or (
            timestamp - self._last_running_step_at
        ).total_seconds() >= _RUNNING_STEP_COOLDOWN_SECONDS

    def _running_step_candidate_expired(self, timestamp: datetime) -> bool:
        return (
            timestamp - self._pending_running_step_pre[-1].timestamp
        ).total_seconds() > _TRANSITION_CONTEXT_MAX_AGE_SECONDS

    def _clear_pending_running_step(self) -> None:
        self._pending_running_step_pre = ()
        self._pending_running_step_post.clear()
        self._pending_running_step_first_post_at = None

    def _clear_learning_state(self) -> None:
        if self.pump:
            self.pump.run.clear()
            self.pump.residual = {}
        self._stable_off_power_w.clear()
        self._stable_running_power_w.clear()
        self._run_idle_upper_w = None
        self._run_idle_sample_count = 0

    def _handle_invalid_or_missing_power(
        self,
        sample: NormalizedCircuitSample,
    ) -> OperatingDetectionResult:
        if (
            sample.voltage is not None
            and self._stable_state is not OperatingState.RUNNING
        ):
            self._nominal_voltage = sample.voltage

        if self._should_mark_unavailable(sample):
            self._clear_transition_context()
            stop_event = self._unavailable_stop_event(sample)
            self._set_unavailable(sample.timestamp, reason="source_data_unavailable")
            if stop_event is not None:
                return OperatingDetectionResult(
                    snapshot=self._snapshot("source_data_unavailable"),
                    events=(stop_event,),
                )
            return self._result("source_data_unavailable")

        self._clear_transition_context()
        if self._state in {OperatingState.PENDING_ON, OperatingState.PENDING_OFF}:
            self._reset_pending_state(sample.timestamp)

        return self._result("invalid_or_missing_power")

    def _should_mark_unavailable(self, sample: NormalizedCircuitSample) -> bool:
        if self._last_valid_power_at is None:
            return True
        return (
            sample.timestamp - self._last_valid_power_at
        ).total_seconds() > self._profile.max_sample_gap_seconds

    def _set_off_without_event(
        self,
        sample: NormalizedCircuitSample,
        *,
        reason: str,
    ) -> OperatingDetectionResult:
        self._state = OperatingState.OFF
        previous_stable_state = self._stable_state
        self._stable_state = OperatingState.OFF
        if previous_stable_state is not OperatingState.OFF or self._state_since is None:
            self._state_since = sample.timestamp
        self._candidate_since = None
        self._clear_pending_transition()
        self._transition_reason = reason
        if sample.voltage is not None:
            self._nominal_voltage = sample.voltage
        return self._result(reason)

    def _unavailable_stop_event(
        self,
        sample: NormalizedCircuitSample,
    ) -> CircuitEvent | None:
        if (
            self._stable_state is not OperatingState.RUNNING
            or self._run_started_at is None
            or self._last_valid_power_at is None
        ):
            return None

        stop_timestamp = min(
            sample.timestamp,
            self._last_valid_power_at
            + timedelta(seconds=self._profile.max_sample_gap_seconds),
        )
        features = {
            "stop_power_w": float(
                self._last_on_power_w
                if self._last_on_power_w is not None
                else 0.0
            ),
            "run_duration_s": (stop_timestamp - self._run_started_at).total_seconds(),
            "transition_reason": "source_data_unavailable",
        }
        if self._run_started_at == self._retained_run_start:
            features["baseline_eligible"] = False
        features.update(self._pending_transition_features(self._candidate_since))
        return CircuitEvent(
            timestamp=stop_timestamp,
            circuit_id=sample.circuit_id,
            event_type=EventType.STOP,
            features=features,
        )

    def _detect_voltage_sag(
        self,
        sample: NormalizedCircuitSample,
    ) -> CircuitEvent | None:
        if (
            self._nominal_voltage is None
            or sample.voltage is None
            or sample.real_power is None
            or self._nominal_voltage <= 0.0
        ):
            return None

        sag_ratio = (self._nominal_voltage - sample.voltage) / self._nominal_voltage
        if sag_ratio < self._voltage_sag_ratio:
            return None

        return CircuitEvent(
            timestamp=sample.timestamp,
            circuit_id=sample.circuit_id,
            event_type=EventType.VOLTAGE_SAG,
            features={
                "voltage": sample.voltage,
                "nominal_voltage": self._nominal_voltage,
                "sag_ratio": sag_ratio,
                "real_power_w": sample.real_power,
            },
        )

    def _result(self, reason: str) -> OperatingDetectionResult:
        return OperatingDetectionResult(snapshot=self._snapshot(reason))

    def _snapshot(self, reason: str) -> OperatingStateSnapshot:
        self._transition_reason = reason
        return OperatingStateSnapshot(
            state=self._state,
            stable_state=self._stable_state,
            state_since=self._state_since,
            candidate_since=self._candidate_since,
            last_sample_at=self._last_sample_at,
            last_power_w=self._last_power_w,
            on_threshold_w=self._profile.on_threshold_w,
            off_threshold_w=self._profile.off_threshold_w,
            threshold_source=self._resolved.source,
            transition_reason=reason,
            pump_evidence=self._pump_evidence,
            operating_match=self._operating_match,
        )


def _power_features(
    sample: NormalizedCircuitSample,
    primary_key: str,
    watts: float,
) -> dict[str, float | str]:
    features: dict[str, float | str] = {primary_key: watts}
    raw_real_power = getattr(sample, "raw_real_power", None)
    if raw_real_power is not None:
        features["raw_real_power_w"] = float(raw_real_power)
    power_flow_direction = getattr(sample, "power_flow_direction", None)
    if power_flow_direction:
        features["power_flow_direction"] = str(power_flow_direction)
    return features


def _float_value(value: Any, default: float) -> float:
    if value is None or value == "":
        return float(default)
    return float(value)


def _finite_or_none(value: float | None) -> float | None:
    if value is None:
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _coerce_operating_threshold_source(
    value: OperatingThresholdSource | str | None,
) -> OperatingThresholdSource | None:
    if isinstance(value, OperatingThresholdSource):
        return value
    normalized = str(value or "").strip().lower()
    if not normalized:
        return None
    try:
        return OperatingThresholdSource(normalized)
    except ValueError:
        return None


def _isoformat_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
