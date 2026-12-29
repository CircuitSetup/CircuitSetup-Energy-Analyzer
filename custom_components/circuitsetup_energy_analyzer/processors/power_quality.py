"""Power quality baseline and alert processor."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import sha256
from math import isfinite
from typing import Any

from ..alerting import Observation
from ..baseline import build_baseline
from ..local_time import mapping_datetime
from ..models import (
    AlertEvidence,
    ApplianceProfile,
    BaselineStats,
    CircuitConfig,
    CircuitMode,
    SensorRole,
)
from ..normalize import NormalizedCircuitSample
from ..operating_detection import resolve_operating_detection
from ..power_quality import (
    MAX_QUALITY_AGE_SECONDS,
    QUALITY_ALIGNMENT_SECONDS,
    QUALITY_SECONDARY_ROLES,
    PowerQualityEvidence,
    comparable_watts,
    extract_power_quality_features,
    relationship_rms_score,
    score_power_quality_features,
    select_power_quality_evidence,
)
from ..profiles import supports_power_quality_analysis
from ..state import circuit_is_learning
from .base import AlertPolicy, FeatureResult, ProcessingContext, StateUpdate

type PowerQualityAlertPolicyProvider = Callable[[str], AlertPolicy]
type LearningMaturePredicate = Callable[[CircuitConfig, Any], bool]

_MAX_RANGES = 32
_LEARNING_SAMPLES = 15


@dataclass(slots=True)
class _CircuitHistory:
    config: CircuitConfig
    prefix: str
    centers: dict[str, float] = field(default_factory=dict)
    current: str = ""
    last_at: datetime | None = None
    waiting_since: datetime | None = None
    last_times: dict[SensorRole, tuple[datetime, ...]] = field(default_factory=dict)
    recent_watts: deque[float] = field(default_factory=lambda: deque(maxlen=3))
    episode: tuple[str, str, bool, float] | None = None
    active: AlertEvidence | None = None
    acknowledged: bool = False
    recovered_key: str | None = None

    def interrupt(self, policy: AlertPolicy) -> None:
        if self.episode:
            policy.reset_episode(self.config.circuit_id, self.episode[0])
        self.episode = None
        self.active = None
        self.acknowledged = False

    def match(
        self, mode: str, watts: float, stored: Mapping[str, BaselineStats]
    ) -> str:
        prefix = f"{self.prefix}{mode}:"
        nearest = min(
            (
                key
                for key, center in self.centers.items()
                if key.startswith(prefix) and comparable_watts(watts, center)
            ),
            key=lambda key: (
                key + "real_power" not in stored,
                abs(watts - self.centers[key]),
            ),
            default=None,
        )
        if nearest is not None:
            # A provisional range must never take samples from a learned one.
            if (
                self.current.startswith(prefix)
                and comparable_watts(watts, self.centers[self.current])
                and (
                    nearest + "real_power" not in stored
                    or (
                        self.current + "real_power" in stored
                        and 2 * abs(watts - self.centers[nearest])
                        >= abs(watts - self.centers[self.current])
                    )
                )
            ):
                return self.current
            return nearest
        # A range's first wattage can fall outside its final median tolerance.
        key = f"{prefix}{watts}:"
        suffix = 1
        while key in self.centers:
            key = f"{prefix}{watts}_{suffix}:"
            suffix += 1
        return key

    def unstable(self, watts: float) -> bool:
        if self.recent_watts and not comparable_watts(watts, self.recent_watts[-1]):
            self.recent_watts.clear()
        self.recent_watts.append(watts)
        if len(self.recent_watts) < 3:
            return False
        a, b, c = self.recent_watts
        if a == b or b == c:
            return False
        tolerance = max(1.0, abs(b) * 0.01)
        if a < b < c or a > b > c:
            return abs(c - a) >= tolerance
        return max(a, b, c) - min(a, b, c) > 2 * tolerance


def _aligned_sample(
    sample: NormalizedCircuitSample, stamp: datetime, history: _CircuitHistory
) -> tuple[NormalizedCircuitSample, dict[SensorRole, tuple[datetime, ...]]] | None:
    """Only compare measurements from the same meter update, including both legs."""
    accepted: dict[SensorRole, tuple[datetime, ...]] = {}
    times = dict(sample.source_updated_at_by_role)
    pairs = {role: (a, b) for role, a, b in sample.dual_source_times}
    split = bool(pairs) or (
        history.config.mode is CircuitMode.DUAL_PHASE
        and bool(sample.real_power_source_timestamps)
    )

    def aligned(role: SensorRole) -> bool:
        stamps = pairs.get(role, ()) if split else (times.get(role),)
        if not stamps or not all(
            at is not None
            and at.tzinfo is not None
            and abs((at - stamp).total_seconds()) <= QUALITY_ALIGNMENT_SECONDS
            and at <= sample.timestamp
            for at in stamps
        ):
            return False
        previous = history.last_times.get(role)
        if previous and (
            len(previous) != len(stamps)
            or any(at <= old for at, old in zip(stamps, previous, strict=True))
        ):
            return False
        accepted[role] = stamps
        return True

    if not aligned(SensorRole.REAL_POWER):
        return None
    missing = {
        role.value: None
        for role in QUALITY_SECONDARY_ROLES
        if getattr(sample, role.value) is not None and not aligned(role)
    }
    if split and (sample.apparent_power is None or "apparent_power" in missing):
        missing["power_factor"] = None
    return (replace(sample, **missing) if missing else sample), accepted


@dataclass(slots=True)
class PowerQualityResult(FeatureResult):
    """Processor result with optional request to clear power quality state."""

    clear_power_quality_state: str | None = None


class PowerQualityProcessor:
    """Track power quality baselines, runtime evidence, and alerts."""

    name = "power_quality"

    def __init__(
        self,
        *,
        alert_policy_for_circuit: PowerQualityAlertPolicyProvider,
        learning_mature: LearningMaturePredicate,
        baseline_values: defaultdict[str, list[float]] | None = None,
    ) -> None:
        self._alert_policy_for_circuit = alert_policy_for_circuit
        self._learning_mature = learning_mature
        self._baseline_values = (
            baseline_values if baseline_values is not None else defaultdict(list)
        )
        self._history: dict[str, _CircuitHistory] = {}

    def reset(self, circuit_id: str) -> None:
        """Forget volatile range and episode state alongside the stored baselines."""
        if history := self._history.pop(circuit_id, None):
            history.interrupt(self._alert_policy_for_circuit(circuit_id))
        for key in list(self._baseline_values):
            if key.startswith(f"{circuit_id}:pq1:"):
                del self._baseline_values[key]

    def acknowledge(self, alert: AlertEvidence) -> None:
        """Keep a retired episode out of the active list until it ends."""
        history = self._history.get(alert.circuit_id)
        if history and history.active and (
            history.active.features["notification_key"]
            == alert.features.get("notification_key")
        ):
            history.active = None
            history.acknowledged = True

    def confirmed_recovery(self, alert: AlertEvidence) -> bool:
        """Only a comparable, normal reading can establish recovery."""
        history = self._history.get(alert.circuit_id)
        return bool(
            history
            and history.recovered_key
            and history.recovered_key == alert.features.get("notification_key")
        )

    def _restore(
        self, config: CircuitConfig, stored: dict[str, BaselineStats]
    ) -> tuple[_CircuitHistory, bool]:
        circuit_id = config.circuit_id
        self.reset(circuit_id)
        sources = sorted(
            (s.entity_id, s.role.value, s.leg or "", s.unit or "")
            for s in config.sensors
        )
        identity = (config.mode, config.appliance_profile, config.power_flow, sources)
        mapping = sha256(repr(identity).encode()).hexdigest()[:16]
        root = f"{circuit_id}:pq1:"
        history = _CircuitHistory(config, f"{root}{mapping}:")
        dirty = False
        for key in list(stored):
            if not key.startswith(root):
                continue
            if not key.startswith(history.prefix):
                del stored[key]
                dirty = True
            elif key.endswith(":real_power"):
                history.centers[key.removesuffix("real_power")] = stored[key].median
        self._history[circuit_id] = history
        return history, dirty

    def _learn(
        self,
        history: _CircuitHistory,
        key: str,
        features: dict[str, float],
        stored: dict[str, BaselineStats],
    ) -> bool:
        dirty = False
        switched = history.current != key
        if switched:
            history.current = key
            # Keep recency in insertion order, including after a store round trip.
            history.centers[key] = history.centers.pop(key, features["real_power"])
            if key + "real_power" in stored:
                stored[key + "real_power"] = stored.pop(key + "real_power")
                dirty = True
        for feature, value in features.items():
            name = key + feature
            if name in stored:
                continue
            values = self._baseline_values[name]
            values.append(value)
            if len(values) == _LEARNING_SAMPLES:
                stored[name] = build_baseline(feature, values)
                del self._baseline_values[name]
                if feature == "real_power":
                    history.centers[key] = stored[name].median
                dirty = True
        # A transient range must never evict a learned one.
        if (switched or dirty) and len(history.centers) > _MAX_RANGES:
            learned = key + "real_power" in stored
            peers = [
                k for k in history.centers if (k + "real_power" in stored) == learned
            ]
            if len(peers) > _MAX_RANGES:
                oldest = peers[0]
                del history.centers[oldest]
                for mapping in (stored, self._baseline_values):
                    for name in list(mapping):
                        if name.startswith(oldest):
                            del mapping[name]
                dirty |= learned
        return dirty

    def process(
        self,
        sample: NormalizedCircuitSample,
        circuit_config: CircuitConfig,
        context: ProcessingContext,
    ) -> PowerQualityResult:
        """Record power quality state and return repeated anomaly alerts."""
        circuit_id = circuit_config.circuit_id
        if not supports_power_quality_analysis(circuit_config):
            if circuit_id in self._history:
                self.reset(circuit_id)
            return PowerQualityResult(
                state_updates=(
                    [StateUpdate(("learning_by_circuit", circuit_id), False)]
                    if (
                        circuit_config.mode is CircuitMode.MIXED
                        or circuit_config.appliance_profile is ApplianceProfile.MIXED
                    )
                    else []
                ),
                clear_power_quality_state=circuit_id,
            )
        policy = self._alert_policy_for_circuit(circuit_id)
        stored = context.store_data.baselines
        history = self._history.get(circuit_id)
        result = PowerQualityResult()
        if history is None or history.config != circuit_config:
            history, result.store_dirty = self._restore(circuit_config, stored)
        history.recovered_key = None

        mature = self._learning_mature(circuit_config, context.now)
        watts = sample.real_power
        valid_power = watts is not None and isfinite(watts)
        result.state_updates.append(
            StateUpdate(
                ("learning_by_circuit", circuit_id), not mature or not valid_power
            )
        )
        snapshot = context.state.operating_state_snapshot_by_circuit.get(circuit_id, {})
        state = snapshot.get("state")
        maintenance = context.store_data.maintenance_by_circuit.get(circuit_id, {})
        if not isinstance(maintenance, Mapping):
            maintenance = {}
        ended = mapping_datetime(maintenance.get("ended_at"))
        if ended is not None and ended.tzinfo is None:
            ended = None
        stamp = dict(getattr(sample, "source_updated_at_by_role", ())).get(
            SensorRole.REAL_POWER
        )
        if (
            not valid_power
            or state not in ("off", "running")
            or state != snapshot.get("stable_state")
            or maintenance.get("active") is True
            or stamp is None
            or stamp.tzinfo is None
            or (ended is not None and stamp <= ended)
            or not 0 <= (context.now - stamp).total_seconds() <= MAX_QUALITY_AGE_SECONDS
        ):
            history.interrupt(policy)
            history.waiting_since = None
            history.current = ""
            history.recent_watts.clear()
            result.clear_power_quality_state = circuit_id
            return result

        if history.last_at is not None:
            gap = (stamp - history.last_at).total_seconds()
            if gap <= 0:
                if (
                    history.episode
                    and history.episode[1] not in extract_power_quality_features(sample)
                ):
                    history.interrupt(policy)
                    result.clear_power_quality_state = circuit_id
                    return result
                if history.active:
                    result.preserved_alerts.append(history.active)
                return result
            settings = context.store_data.operating_detection_settings_by_circuit
            profile = resolve_operating_detection(
                circuit_config, overrides=settings.get(circuit_id)
            ).profile
            if gap > profile.max_sample_gap_seconds or (
                ended is not None and history.last_at <= ended
            ):
                history.interrupt(policy)
                history.current = ""
                history.recent_watts.clear()
        readings = _aligned_sample(sample, stamp, history)
        if readings is None:
            history.interrupt(policy)
            history.recent_watts.clear()
            result.clear_power_quality_state = circuit_id
            return result
        aligned, accepted = readings
        # Faster watt reports must not restart the wait for a stalled channel.
        waiting_since = history.waiting_since or stamp
        if (
            (context.now - waiting_since).total_seconds() < QUALITY_ALIGNMENT_SECONDS
            and any(
                s.role in QUALITY_SECONDARY_ROLES
                and s.role not in accepted
                and getattr(sample, s.role.value) is not None
                for s in circuit_config.sensors
            )
        ):
            history.waiting_since = waiting_since
            if history.active:
                result.preserved_alerts.append(history.active)
            return result
        history.waiting_since = None
        history.last_times.update(accepted)
        history.last_at = stamp
        mode = (
            f"{state}:{sample.power_flow_direction or circuit_config.power_flow.value}"
        )
        key = history.match(mode, watts, stored)
        if history.current != key:
            history.interrupt(policy)
            if not history.current.startswith(f"{history.prefix}{mode}:"):
                history.recent_watts.clear()
        if history.unstable(watts):
            history.interrupt(policy)
            result.clear_power_quality_state = circuit_id
            return result

        features = extract_power_quality_features(aligned)
        baselines = {
            feature: stored[key + feature]
            for feature in features
            if key + feature in stored
        }
        result.store_dirty |= self._learn(history, key, features, stored)
        if "real_power" not in baselines:
            result.clear_power_quality_state = circuit_id
            return result

        scores = score_power_quality_features(features, baselines)
        evidence = select_power_quality_evidence(
            circuit_config,
            scores,
            min_relationship_score=policy.min_average_score,
        )
        result.state_updates.extend(
            power_quality_state_updates(circuit_id, scores, evidence)
        )
        if not mature or evidence is None:
            if mature and history.active and any(
                score.feature == history.active.value_metric
                and score.score < policy.min_average_score
                for score in scores
            ):
                history.recovered_key = history.active.features["notification_key"]
            history.interrupt(policy)
            return result

        episode = (
            evidence.feature,
            evidence.metric,
            evidence.observed_value > evidence.baseline_value,
            policy.min_average_score,
        )
        if history.episode != episode:
            history.interrupt(policy)
            policy.reset_episode(circuit_id, evidence.feature)
            history.episode = episode
        if history.acknowledged:
            return result

        details = dict(evidence.features)
        reference_w = baselines["real_power"].median
        details.update(
            comparison_basis="contextual",
            baseline_context=key.removeprefix(history.prefix).rstrip(":"),
            operating_state=state,
            observed_power_w=watts,
            baseline_power_w=reference_w,
            sample_count=baselines[evidence.metric].sample_count,
            relationship_threshold=policy.min_average_score,
        )
        # The policy's first_seen slides with its confirmation window.
        details["notification_key"] = (
            history.active.features["notification_key"]
            if history.active
            else sha256(f"{key}{episode}:{stamp.isoformat()}".encode()).hexdigest()[:20]
        )
        if "reactive_power" in baselines:
            details["var_delta"] = (
                features["reactive_power"] - baselines["reactive_power"].median
            )
            limit = details.get("var_threshold")
            if (
                evidence.metric == "reactive_power"
                and limit is not None
                and abs(details["var_delta"]) > limit
            ):
                # The evidence chart plots an absolute, signed value.
                details["threshold"] = evidence.baseline_value + (
                    limit if details["var_delta"] > 0 else -limit
                )

        alert = policy.observe(
            Observation(
                circuit_id=circuit_id,
                feature=evidence.feature,
                score=evidence.score,
                baseline_confidence=evidence.baseline_confidence,
                observed_at=stamp,
                observed_value=evidence.observed_value,
                baseline_value=evidence.baseline_value,
                value_metric=evidence.metric,
                message=evidence.message,
                features=details,
            )
        )
        if alert is not None and not circuit_is_learning(
            context.state, circuit_id, default=False
        ):
            if history.active is not None:
                result.preserved_alerts.append(alert)
            else:
                result.alerts.append(alert)
                result.notifications.append(alert)
            history.active = alert
        return result


def power_quality_state_updates(
    circuit_id: str,
    scores: Iterable[Any],
    evidence: PowerQualityEvidence | None,
) -> list[StateUpdate]:
    """Build analyzer state updates for power quality scores and drifts."""

    def drift(primary: str, fallback: str) -> float:
        candidates = [
            score
            for feature in (primary, fallback)
            if (score := by_feature.get(feature)) is not None
        ]
        if not candidates:
            return 0.0
        score = max(
            candidates,
            key=lambda candidate: (
                abs(candidate.change_ratio),
                candidate.score,
            ),
        )
        return abs(score.change_ratio)

    scores = list(scores)
    by_feature = {score.feature: score for score in scores}
    return [
        StateUpdate(
            ("power_quality_score_by_circuit", circuit_id),
            relationship_rms_score(scores),
        ),
        StateUpdate(
            ("power_quality_evidence_by_circuit", circuit_id),
            evidence.message if evidence is not None else "",
        ),
        StateUpdate(
            ("reactive_power_drift_by_circuit", circuit_id),
            drift("reactive_power", "reactive_to_real_ratio"),
        ),
        StateUpdate(
            ("apparent_power_drift_by_circuit", circuit_id),
            drift("apparent_power", "apparent_to_real_ratio"),
        ),
        StateUpdate(
            ("power_factor_drift_by_circuit", circuit_id),
            drift("power_factor", "power_factor_deficit"),
        ),
    ]
