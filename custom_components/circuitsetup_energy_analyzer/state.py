"""Analyzer runtime state and event reduction."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .alerting import alert_anomaly_score
from .models import AlertEvidence, CircuitEvent, EventType


@dataclass(frozen=True, slots=True)
class LatestCircuitPowerObservation:
    """Latest source-aware real-power evidence for one configured circuit."""

    power_w: float | None
    observed_at: datetime
    source_updated_at: datetime | None
    available: bool
    expected_cadence_s: float | None
    quality_flags: tuple[str, ...] = ()


@dataclass(slots=True)
class AnalyzerState:
    """Runtime state exposed by the energy analyzer coordinator."""

    last_event_by_circuit: dict[str, CircuitEvent] = field(default_factory=dict)
    active_alerts_by_circuit: dict[str, list[AlertEvidence]] = field(
        default_factory=dict
    )
    anomaly_score_by_circuit: dict[str, float] = field(default_factory=dict)
    learning_by_circuit: dict[str, bool] = field(default_factory=dict)
    data_quality_by_circuit: dict[str, str] = field(default_factory=dict)
    power_quality_score_by_circuit: dict[str, float] = field(default_factory=dict)
    power_quality_evidence_by_circuit: dict[str, str] = field(default_factory=dict)
    reactive_power_drift_by_circuit: dict[str, float] = field(default_factory=dict)
    apparent_power_drift_by_circuit: dict[str, float] = field(default_factory=dict)
    power_factor_drift_by_circuit: dict[str, float] = field(default_factory=dict)
    nilm_signature_count_by_circuit: dict[str, int] = field(default_factory=dict)
    nilm_unmatched_load_percentage_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    nilm_topology_status_by_circuit: dict[str, str] = field(default_factory=dict)
    nilm_topology_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    health_status_by_circuit: dict[str, str] = field(default_factory=dict)
    health_summary_by_circuit: dict[str, str] = field(default_factory=dict)
    readiness_by_circuit: dict[str, dict[str, Any]] = field(default_factory=dict)
    learning_progress_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    data_quality_checklist_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    energy_dashboard_status_by_circuit: dict[str, str] = field(default_factory=dict)
    energy_dashboard_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    alert_evidence_by_circuit: dict[str, dict[str, Any]] = field(default_factory=dict)
    recent_activity_by_circuit: dict[str, str] = field(default_factory=dict)
    recent_activity_count_by_circuit: dict[str, int] = field(default_factory=dict)
    recent_activity_timeline_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    recent_observations_by_circuit: dict[str, list[dict[str, Any]]] = field(
        default_factory=dict
    )
    sensitivity_by_circuit: dict[str, str] = field(default_factory=dict)
    circuit_mode_by_circuit: dict[str, str] = field(default_factory=dict)
    power_flow_by_circuit: dict[str, str] = field(default_factory=dict)
    maintenance_by_circuit: dict[str, dict[str, Any]] = field(default_factory=dict)
    latest_real_power_w_by_circuit: dict[str, float] = field(default_factory=dict)
    latest_real_power_observation_by_circuit: dict[
        str, LatestCircuitPowerObservation
    ] = field(default_factory=dict)
    operating_state_by_circuit: dict[str, str] = field(default_factory=dict)
    operating_state_snapshot_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    expected_schedule_by_appliance: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    nilm_review_by_circuit: dict[str, list[dict[str, Any]]] = field(
        default_factory=dict
    )
    nilm_unknown_loads_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    nilm_component_runtime_by_circuit: dict[
        str, dict[str, dict[str, Any]]
    ] = field(default_factory=dict)
    nilm_reconciliation_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    weather_context_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    rain_pump_context_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    water_flow_context_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    water_context_history_by_circuit: dict[str, list[dict[str, Any]]] = field(
        default_factory=dict
    )
    hvac_current_episode_by_stream: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    hvac_correlation_active_by_pair: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    hvac_efficiency_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    hvac_association_revision_by_circuit: dict[str, int] = field(
        default_factory=dict
    )
    hvac_thermostat_setup_issues_by_circuit: dict[str, list[dict[str, Any]]] = field(
        default_factory=dict
    )
    daily_energy_usage_by_circuit: dict[str, float] = field(default_factory=dict)
    average_kwh_per_day_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    energy_usage_share_by_circuit: dict[str, float] = field(default_factory=dict)
    energy_usage_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    energy_goal_usage_by_circuit: dict[str, float] = field(default_factory=dict)
    energy_goal_status_by_circuit: dict[str, str] = field(default_factory=dict)
    energy_goal_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    run_cycle_count_by_circuit: dict[str, int] = field(default_factory=dict)
    run_cycle_runtime_seconds_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    run_cycle_duty_cycle_by_circuit: dict[str, float] = field(default_factory=dict)
    run_cycle_status_by_circuit: dict[str, str] = field(default_factory=dict)
    run_cycle_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    appliance_health_status_by_circuit: dict[str, str] = field(default_factory=dict)
    appliance_health_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    billing_cycle_usage_kwh_by_circuit: dict[str, float] = field(default_factory=dict)
    billing_cycle_forecast_kwh_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    billing_cycle_budget_usage_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    billing_cycle_status_by_circuit: dict[str, str] = field(default_factory=dict)
    billing_cycle_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    cost_current_rate_by_circuit: dict[str, float] = field(default_factory=dict)
    cost_today_by_circuit: dict[str, float | None] = field(default_factory=dict)
    cost_today_status_by_circuit: dict[str, str] = field(default_factory=dict)
    cost_cycle_by_circuit: dict[str, float] = field(default_factory=dict)
    cost_cycle_status_by_circuit: dict[str, str] = field(default_factory=dict)
    cost_cycle_forecast_by_circuit: dict[str, float] = field(default_factory=dict)
    cost_status_by_circuit: dict[str, str] = field(default_factory=dict)
    cost_evidence_by_circuit: dict[str, dict[str, Any]] = field(default_factory=dict)
    effective_electricity_rate_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    estimated_cost_today_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    average_cost_per_day_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    utility_cost_rate_by_circuit: dict[str, float] = field(default_factory=dict)
    current_demand_w_by_circuit: dict[str, float] = field(default_factory=dict)
    peak_demand_w_by_circuit: dict[str, float] = field(default_factory=dict)
    demand_limit_usage_by_circuit: dict[str, float] = field(default_factory=dict)
    demand_peak_rank_by_circuit: dict[str, int] = field(default_factory=dict)
    demand_peak_status_by_circuit: dict[str, str] = field(default_factory=dict)
    demand_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    capacity_usage_by_circuit: dict[str, float] = field(default_factory=dict)
    capacity_status_by_circuit: dict[str, str] = field(default_factory=dict)
    capacity_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    leg_imbalance_percent_by_circuit: dict[str, float] = field(default_factory=dict)
    leg_imbalance_status_by_circuit: dict[str, str] = field(default_factory=dict)
    leg_imbalance_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    metric_consistency_score_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    metric_consistency_status_by_circuit: dict[str, str] = field(default_factory=dict)
    metric_consistency_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    balance_power_w_by_circuit: dict[str, float] = field(default_factory=dict)
    monitored_power_w_by_circuit: dict[str, float] = field(default_factory=dict)
    monitored_coverage_percent_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    balance_status_by_circuit: dict[str, str] = field(default_factory=dict)
    balance_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    solar_generation_w_by_circuit: dict[str, float | None] = field(default_factory=dict)
    solar_site_consumption_w_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    solar_grid_import_w_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    solar_grid_export_w_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    solar_self_consumption_percent_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    solar_powered_percent_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    solar_surplus_w_by_circuit: dict[str, float | None] = field(default_factory=dict)
    solar_load_shift_w_by_circuit: dict[str, float | None] = field(default_factory=dict)
    solar_flexible_load_power_w_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    solar_flexible_load_coverage_percent_by_circuit: dict[str, float | None] = field(
        default_factory=dict
    )
    solar_flow_status_by_circuit: dict[str, str] = field(default_factory=dict)
    solar_surplus_status_by_circuit: dict[str, str] = field(default_factory=dict)
    solar_load_shift_status_by_circuit: dict[str, str] = field(default_factory=dict)
    solar_flow_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    solar_load_shift_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    utility_comparison_difference_kwh_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    utility_comparison_difference_percent_by_circuit: dict[str, float] = field(
        default_factory=dict
    )
    utility_comparison_status_by_circuit: dict[str, str] = field(default_factory=dict)
    utility_comparison_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    always_on_power_w_by_circuit: dict[str, float] = field(default_factory=dict)
    standby_threshold_w_by_circuit: dict[str, float] = field(default_factory=dict)
    standby_status_by_circuit: dict[str, str] = field(default_factory=dict)
    always_on_limit_usage_by_circuit: dict[str, float] = field(default_factory=dict)
    standby_evidence_by_circuit: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )
    settings_recommendations_by_circuit: dict[str, list[dict[str, Any]]] = field(
        default_factory=dict
    )
    settings_recommendation_count_by_circuit: dict[str, int] = field(
        default_factory=dict
    )


_ENERGY_LEARNING_STATUSES = frozenset({"learning", "waiting_for_delta"})


def circuit_is_learning(
    state: Any,
    circuit_id: str,
    *,
    default: bool = True,
) -> bool:
    """Return whether any shared circuit learning process is still active."""
    if bool(getattr(state, "learning_by_circuit", {}).get(circuit_id, default)):
        return True
    energy_evidence = getattr(state, "energy_usage_evidence_by_circuit", {}).get(
        circuit_id,
        {},
    )
    return bool(
        isinstance(energy_evidence, Mapping)
        # Measurement changes reset comparable energy values, not observation
        # maturity for unrelated circuit features. Older payloads retain their
        # status-based behavior until the next usage sample publishes readiness.
        and energy_evidence.get("learning_complete") is not True
        and str(energy_evidence.get("status") or "") in _ENERGY_LEARNING_STATUSES
    )


def process_events_into_state(
    state: AnalyzerState,
    events: Iterable[CircuitEvent],
    alerts: Iterable[AlertEvidence],
    *,
    evaluated_circuit_ids: Iterable[str] | None = None,
) -> AnalyzerState:
    """Fold newly detected events and alerts into analyzer runtime state."""
    for event in events:
        if event.event_type is EventType.POWER_TRANSITION:
            continue
        previous = state.last_event_by_circuit.get(event.circuit_id)
        if previous is None or event.timestamp >= previous.timestamp:
            state.last_event_by_circuit[event.circuit_id] = event

    alerts_by_circuit: defaultdict[str, list[AlertEvidence]] = defaultdict(list)
    for alert in alerts:
        alerts_by_circuit[alert.circuit_id].append(alert)

    if evaluated_circuit_ids is None:
        state.active_alerts_by_circuit = dict(alerts_by_circuit)
    else:
        evaluated = set(evaluated_circuit_ids) | set(alerts_by_circuit)
        state.active_alerts_by_circuit = {
            circuit_id: circuit_alerts
            for circuit_id, circuit_alerts in state.active_alerts_by_circuit.items()
            if circuit_id not in evaluated
        }
        state.active_alerts_by_circuit.update(alerts_by_circuit)
    state.anomaly_score_by_circuit = {
        circuit_id: max(alert_anomaly_score(alert) for alert in circuit_alerts)
        for circuit_id, circuit_alerts in state.active_alerts_by_circuit.items()
    }

    for circuit_id in state.last_event_by_circuit:
        state.anomaly_score_by_circuit.setdefault(circuit_id, 0.0)

    return state
