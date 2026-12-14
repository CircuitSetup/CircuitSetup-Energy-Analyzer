"""Daily energy usage processor."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

from ..alert_feedback import mapping_datetime
from ..alerting import Observation
from ..baseline import build_baseline
from ..contextual_baseline import (
    DAILY_ENERGY_FEATURE,
    ContextKey,
    ContextualBaselineSample,
    build_context_for_sample,
    context_allows_baseline_learning,
    contextual_stats_storage_key,
    contextual_stats_to_dict,
    daily_energy_fallback_contexts,
    remove_contextual_samples_for_dates,
    select_contextual_baseline,
    stored_contextual_samples,
    upsert_contextual_sample,
)
from ..local_time import TimeZone, as_ha_local, local_date
from ..models import CircuitConfig, SensorRole
from ..normalize import NormalizedCircuitSample
from ..usage import (
    EnergyUsageSettings,
    EnergyUsageSpike,
    comparable_energy_days,
    record_energy_usage,
)
from .base import AlertPolicy, FeatureResult, ProcessingContext, StateUpdate

type EnergyUsageSettingsProvider = Callable[
    [CircuitConfig | None, str],
    EnergyUsageSettings,
]
type RetentionDaysProvider = Callable[[str], int]
type UsageAlertPolicyProvider = Callable[[str], AlertPolicy]


class EnergyUsageProcessor:
    """Track daily kWh usage and produce spike alerts for one circuit."""

    name = "energy_usage"

    def __init__(
        self,
        *,
        settings_for_config: EnergyUsageSettingsProvider,
        retention_days_for_circuit: RetentionDaysProvider,
        alert_policy_for_circuit: UsageAlertPolicyProvider,
    ) -> None:
        self._settings_for_config = settings_for_config
        self._retention_days_for_circuit = retention_days_for_circuit
        self._alert_policy_for_circuit = alert_policy_for_circuit

    def process(
        self,
        sample: NormalizedCircuitSample,
        circuit_config: CircuitConfig,
        context: ProcessingContext,
    ) -> FeatureResult:
        """Record daily usage, update analyzer state, and return spike alerts."""
        circuit_id = circuit_config.circuit_id
        settings = self._settings_for_config(circuit_config, circuit_id)
        context_key = build_context_for_sample(
            circuit_config=circuit_config,
            sample=sample,
            state=context.state,
            store_data=context.store_data,
            now=context.now,
            feature=DAILY_ENERGY_FEATURE,
            time_zone=context.time_zone,
            calendar_timestamp=context.now,
        )
        history = context.store_data.energy_usage_by_circuit.setdefault(circuit_id, {})
        retention_days = self._retention_days_for_circuit(circuit_id)
        maintenance = context.store_data.maintenance_by_circuit.get(circuit_id, {})
        maintenance_dates = _maintenance_ineligible_dates(
            maintenance,
            context.now,
            time_zone=context.time_zone,
            retention_days=retention_days,
        )
        baseline_eligible = context_allows_baseline_learning(
            context_key
        ) and _energy_interval_allows_baseline_learning(
            history,
            maintenance,
            context.now,
        )
        result = record_energy_usage(
            history,
            circuit_id=circuit_id,
            timestamp=context.now,
            energy_kwh=sample.energy,
            settings=EnergyUsageSettings(
                window_days=settings.window_days,
                daily_spike_ratio=settings.daily_spike_ratio,
            ),
            retention_days=retention_days,
            time_zone=context.time_zone,
            baseline_eligible=baseline_eligible,
            ineligible_dates=maintenance_dates,
        )
        if result is None:
            return FeatureResult()

        ineligible_dates = _energy_ineligible_dates(history) | maintenance_dates
        raw_contextual_samples = (
            context.store_data.contextual_baseline_samples_by_circuit.get(
                circuit_id,
                [],
            )
        )
        if remove_contextual_samples_for_dates(
            raw_contextual_samples,
            circuit_id=circuit_id,
            dates=ineligible_dates,
            time_zone=context.time_zone,
            cache=context.contextual_samples_cache,
        ):
            if not raw_contextual_samples:
                context.store_data.contextual_baseline_samples_by_circuit.pop(
                    circuit_id,
                    None,
                )
            context.store_data.contextual_baselines_by_circuit.pop(circuit_id, None)
        contextual_comparison = _contextual_daily_energy_comparison(
            result,
            context,
            context_key,
            baseline_eligible=(
                baseline_eligible
                and date.fromisoformat(result.date) not in ineligible_dates
            ),
        )
        for day in history.get("days", ()):
            if isinstance(day, dict) and day.get("date") == result.date:
                if contextual_comparison.get("status_override") == "context_explained":
                    day["expected_context"] = True
                else:
                    day.pop("expected_context", None)
                break
        energy_source = str(history.get("energy_source") or "")
        evidence = energy_usage_evidence_payload(
            result,
            contextual_comparison,
            energy_source=energy_source,
        )
        if energy_source:
            evidence["energy_source"] = energy_source
        feature_result = FeatureResult(
            state_updates=[
                StateUpdate(
                    ("daily_energy_usage_by_circuit", circuit_id),
                    result.daily_usage_kwh,
                ),
                StateUpdate(
                    ("average_kwh_per_day_by_circuit", circuit_id),
                    result.average_kwh_per_day,
                ),
                StateUpdate(
                    ("energy_usage_share_by_circuit", circuit_id),
                    round(result.daily_usage_share * 100, 1),
                ),
                StateUpdate(
                    ("energy_usage_evidence_by_circuit", circuit_id),
                    evidence,
                ),
            ],
            store_dirty=True,
        )

        if result.spike is None:
            return feature_result
        if contextual_comparison.get("status_override") == "context_explained":
            return feature_result

        spike = result.spike
        alert_baseline_value = float(
            contextual_comparison.get("alert_baseline_value", spike.threshold_kwh)
        )
        score = (
            spike.daily_usage_kwh / alert_baseline_value
            if alert_baseline_value > 0.0
            else 0.0
        )
        baseline_confidence = float(
            contextual_comparison.get(
                "alert_baseline_confidence",
                min(spike.baseline_day_count / spike.window_days, 1.0),
            )
        )
        alert_features = dict(spike.features)
        alert_features.update(_contextual_alert_features(contextual_comparison))
        source_times = dict(getattr(sample, "source_updated_at_by_role", ()))
        meter_time = source_times.get(SensorRole.ENERGY)
        observation_key = f"{result.date}:{sample.energy}"
        if meter_time is not None:
            observation_key = (
                meter_time.isoformat() if energy_source == "derived_from_power"
                else f"{meter_time.isoformat()}:{sample.energy}"
            )
        alert = self._alert_policy_for_circuit(circuit_id).observe(
            Observation(
                circuit_id=circuit_id,
                feature="daily_energy_usage_spike",
                score=score,
                baseline_confidence=baseline_confidence,
                observed_at=context.now,
                observation_key=observation_key,
                observed_value=spike.daily_usage_kwh,
                baseline_value=alert_baseline_value,
                message=energy_usage_spike_message(circuit_config, spike),
                features=alert_features,
            )
        )
        if alert is not None:
            feature_result.alerts.append(alert)
            feature_result.notifications.append(alert)
        return feature_result


def energy_usage_spike_message(
    config: CircuitConfig,
    spike: EnergyUsageSpike,
) -> str:
    """Build the user-facing daily usage spike message."""
    share_percent = round(spike.daily_usage_share * 100, 1)
    threshold_percent = round(spike.threshold_ratio * 100)
    return (
        f"Possible issue: {config.name} used {_format_kwh(spike.daily_usage_kwh)} "
        f"kWh today, which is {share_percent}% of its last {spike.window_days} "
        f"days of usage ({_format_kwh(spike.baseline_total_kwh)} kWh). This is "
        f"above the configured {threshold_percent}% daily usage threshold."
    )


def energy_usage_evidence_payload(
    result: Any,
    contextual_comparison: dict[str, Any] | None = None,
    *,
    energy_source: str = "",
) -> dict[str, Any]:
    """Build the analyzer state payload for daily usage tracking."""
    status = "over_threshold" if result.spike is not None else result.tracking_status
    if contextual_comparison and contextual_comparison.get("status_override"):
        status = str(contextual_comparison["status_override"])
    payload = {
        "date": result.date,
        "daily_usage_kwh": result.daily_usage_kwh,
        "baseline_total_kwh": result.baseline_total_kwh,
        "baseline_window_days": result.window_days,
        "baseline_day_count": result.baseline_day_count,
        "learning_complete": result.learning_complete,
        "threshold_ratio": result.threshold_ratio,
        "threshold_kwh": result.threshold_kwh,
        "daily_usage_share_percent": round(result.daily_usage_share * 100, 1),
        "status": status,
        "raw_status": status,
        "status_label": _status_label_for_evidence(status),
        "status_explanation": _status_explanation_for_evidence(
            status,
            energy_source=energy_source,
        ),
        "status_reason": result.status_reason,
        "suggested_next_check": _energy_usage_next_check(
            status,
            energy_source=energy_source,
        ),
    }
    if contextual_comparison:
        payload.update(
            {
                key: value
                for key, value in contextual_comparison.items()
                if not key.startswith("alert_") and key != "status_override"
            }
        )
    return payload


def _contextual_daily_energy_comparison(
    result: Any,
    context: ProcessingContext,
    context_key: ContextKey,
    *,
    baseline_eligible: bool,
) -> dict[str, Any]:
    """Record and compare daily energy against contextual history."""
    circuit_id = result.circuit_id
    raw_samples = context.store_data.contextual_baseline_samples_by_circuit.get(
        circuit_id,
        [],
    )
    current_local_date = local_date(context.now, context.time_zone)
    history = context.store_data.energy_usage_by_circuit.get(circuit_id, {})
    cutoff = str(history.get("energy_baseline_started_on") or "")
    historical_samples = [
        item
        for item in stored_contextual_samples(
            circuit_id,
            raw_samples,
            cache=context.contextual_samples_cache,
        )
        if local_date(item.timestamp, context.time_zone) < current_local_date
        and local_date(item.timestamp, context.time_zone).isoformat() > cutoff
    ]
    selected = select_contextual_baseline(
        circuit_id=circuit_id,
        feature=DAILY_ENERGY_FEATURE,
        samples=historical_samples,
        fallback_contexts=daily_energy_fallback_contexts(context_key),
    )

    if (
        result.daily_usage_kwh > 0.0
        and baseline_eligible
        and current_local_date.isoformat() > cutoff
    ):
        samples = context.store_data.contextual_baseline_samples_by_circuit.setdefault(
            circuit_id,
            [],
        )
        upsert_contextual_sample(
            samples,
            ContextualBaselineSample(
                timestamp=context.now,
                circuit_id=circuit_id,
                feature=DAILY_ENERGY_FEATURE,
                value=result.daily_usage_kwh,
                context=context_key,
                source="energy_usage",
            ),
            time_zone=context.time_zone,
            cache=context.contextual_samples_cache,
        )
        updated_samples = stored_contextual_samples(
            circuit_id,
            samples,
            cache=context.contextual_samples_cache,
        )
        exact = select_contextual_baseline(
            circuit_id=circuit_id,
            feature=DAILY_ENERGY_FEATURE,
            samples=updated_samples,
            fallback_contexts=[("exact_context", context_key, 7)],
        )
        if exact is not None:
            context.store_data.contextual_baselines_by_circuit.setdefault(
                circuit_id,
                {},
            )[contextual_stats_storage_key(exact)] = contextual_stats_to_dict(exact)

    if selected is None:
        return {
            # Today's measured total has a time even while normal use is learning.
            "as_of": as_ha_local(context.now, context.time_zone).isoformat(),
            "comparison_basis": "rolling",
            "baseline_fallback_level": "not_enough_data",
            "global_baseline_used": True,
        }

    attrs: dict[str, Any] = {
        "comparison_mode": "same_time_of_day",
        "as_of": as_ha_local(context.now, context.time_zone).isoformat(),
        "comparison_basis": "contextual",
        "baseline_context": ", ".join(selected.context.values()),
        "baseline_fallback_level": selected.fallback_level,
        "baseline_sample_count": selected.sample_count,
        "contextual_baseline_median_kwh": round(selected.median, 3),
        "contextual_baseline_p90_kwh": round(selected.p90, 3),
        "contextual_baseline_confidence": selected.confidence,
        "contextual_expected_range": [round(selected.p10, 3), round(selected.p90, 3)],
        "global_baseline_used": False,
        "alert_baseline_value": selected.p90,
        "alert_baseline_confidence": selected.confidence,
    }
    attrs.update(_daily_energy_projection(result, selected, context))
    if result.spike is not None and result.daily_usage_kwh <= selected.p90:
        attrs["status_override"] = "context_explained"
    return attrs


def _energy_interval_allows_baseline_learning(
    history: Mapping[str, Any],
    maintenance: Any,
    timestamp: datetime,
) -> bool:
    if not isinstance(maintenance, Mapping):
        return True
    if maintenance.get("active") is True:
        return False

    sample_start = mapping_datetime(history.get("last_sample_at"))
    maintenance_start = mapping_datetime(maintenance.get("started_at"))
    maintenance_end = mapping_datetime(maintenance.get("ended_at"))
    if sample_start is None or maintenance_start is None or maintenance_end is None:
        return True

    sample_end = timestamp
    if maintenance_start.tzinfo is None:
        sample_start = sample_start.replace(tzinfo=None)
        sample_end = sample_end.replace(tzinfo=None)
        maintenance_end = maintenance_end.replace(tzinfo=None)
    elif sample_start.tzinfo is None or sample_end.tzinfo is None:
        sample_start = sample_start.replace(tzinfo=None)
        sample_end = sample_end.replace(tzinfo=None)
        maintenance_start = maintenance_start.replace(tzinfo=None)
        maintenance_end = maintenance_end.replace(tzinfo=None)
    return not (sample_start < maintenance_end and sample_end > maintenance_start)


def _maintenance_ineligible_dates(
    maintenance: Any,
    timestamp: datetime,
    *,
    time_zone: TimeZone,
    retention_days: int,
) -> set[date]:
    if not isinstance(maintenance, Mapping):
        return set()
    started_at = mapping_datetime(maintenance.get("started_at"))
    ended_at = (
        timestamp
        if maintenance.get("active") is True
        else mapping_datetime(maintenance.get("ended_at"))
    )
    if started_at is None or ended_at is None:
        if maintenance.get("active"):
            return {local_date(timestamp, time_zone)}
        return set()

    today = local_date(timestamp, time_zone)
    first = max(
        local_date(started_at, time_zone),
        today - timedelta(days=max(int(retention_days), 1)),
    )
    last = min(local_date(ended_at, time_zone), today)
    if last < first:
        return set()
    return {first + timedelta(days=offset) for offset in range((last - first).days + 1)}


def _energy_ineligible_dates(
    history: Mapping[str, Any],
) -> set[date]:
    days = history.get("days")
    if not isinstance(days, list):
        return set()
    ineligible: set[date] = set()
    for day in days:
        if not isinstance(day, Mapping) or day.get("baseline_eligible") is not False:
            continue
        try:
            ineligible.add(date.fromisoformat(str(day.get("date") or "")))
        except ValueError:
            continue
    return ineligible


def _daily_energy_projection(
    result: Any,
    selected: Any,
    context: ProcessingContext,
) -> dict[str, Any]:
    history = context.store_data.energy_usage_by_circuit.get(result.circuit_id, {})
    raw_days = comparable_energy_days(history) if isinstance(history, dict) else None
    if not isinstance(raw_days, list) or selected.median <= 0.0:
        return {}
    today = local_date(context.now, context.time_zone).isoformat()
    values = []
    for item in raw_days:
        if (
            not isinstance(item, dict)
            or item.get("complete") is not True
            or item.get("baseline_eligible") is False
            or str(item.get("date")) >= today
        ):
            continue
        try:
            value = float(item["usage_kwh"])
        except (KeyError, TypeError, ValueError):
            continue
        if value >= 0.0:
            values.append(value)
    required_days = max(int(result.window_days), 1)
    if len(values) < required_days:
        return {}
    full_period = build_baseline(DAILY_ENERGY_FEATURE, values[-required_days:])
    observed_ratio = max(float(result.daily_usage_kwh), 0.0) / selected.median
    confidence = round(min(selected.confidence, full_period.confidence) * 0.66, 3)
    return {
        "projection_value": round(full_period.median * observed_ratio, 3),
        "projection_low": round(full_period.p10 * observed_ratio, 3),
        "projection_high": round(full_period.p90 * observed_ratio, 3),
        "projection_confidence": confidence,
        "full_period_normal_low": round(full_period.p10, 3),
        "full_period_normal_high": round(full_period.p90, 3),
        "full_period_normal_median": round(full_period.median, 3),
    }


def _contextual_alert_features(
    contextual_comparison: dict[str, Any],
) -> dict[str, Any]:
    features: dict[str, Any] = {}
    for key in (
        "comparison_basis",
        "baseline_context",
        "baseline_fallback_level",
    ):
        value = contextual_comparison.get(key)
        if value is not None:
            features[key] = value
    for source, target in (
        ("baseline_sample_count", "baseline_sample_count"),
        ("contextual_baseline_median_kwh", "contextual_baseline_median_kwh"),
        ("contextual_baseline_p90_kwh", "contextual_baseline_p90_kwh"),
        ("contextual_baseline_confidence", "contextual_baseline_confidence"),
    ):
        value = contextual_comparison.get(source)
        if value is not None:
            features[target] = float(value)
    return features


def _status_label_for_evidence(status: str) -> str:
    overrides = {"waiting_for_delta": "Waiting For Energy Change"}
    if status in overrides:
        return overrides[status]
    return " ".join(part.capitalize() for part in status.split("_"))


def _status_explanation_for_evidence(status: str, *, energy_source: str = "") -> str:
    if status == "waiting_for_delta":
        if energy_source == "derived_from_power":
            return (
                "The automatic kWh helper needs consecutive power samples before "
                "it can calculate an energy change."
            )
        return (
            "A cumulative kWh source is present, but the analyzer has not "
            "observed it increase since tracking started."
        )
    if status == "learning":
        return "The analyzer is still collecting the rolling daily kWh baseline."
    if status == "tracking":
        return "The analyzer is tracking daily usage from cumulative kWh changes."
    if status == "over_threshold":
        return "Today usage is above the configured rolling-window threshold."
    return f"{_status_label_for_evidence(status)} status reported by the analyzer."


def _energy_usage_next_check(status: str, *, energy_source: str = "") -> str:
    if status == "waiting_for_delta":
        if energy_source == "derived_from_power":
            return "Let the analyzer collect another usable power sample."
        return (
            "Let the analyzer see the energy sensor increase, or confirm the "
            "circuit has a cumulative kWh source."
        )
    if status == "learning":
        return "Let the analyzer retain enough full days for the rolling baseline."
    if status == "tracking":
        return "No action is needed unless the usage looks wrong for the appliance."
    if status == "over_threshold":
        return "Review recent appliance runtime and confirm the mapped kWh source."
    return "Review the sensor attributes for the observed evidence."


def _format_kwh(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")
