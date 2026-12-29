from __future__ import annotations

import hashlib
import inspect
import math
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from . import notifications
from .const import DOMAIN, NILM_INTERVAL_CHANGES_MAX_ITEMS
from .discovery import sensor_metadata_role_conflict, sensor_role_from_metadata
from .models import SensorRole
from .nilm_interval_evidence import (
    DEFAULT_THRESHOLDS,
    NilmPowerSample,
    NilmReferenceExtractionSettings,
    calculate_reference_power_metrics,
    derive_manual_interval_evidence,
    extract_reference_intervals,
    normalize_power_samples,
)
from .ux import NILM_DETECTION_MIN_DELTA_W_BY_SENSITIVITY, SENSITIVITY_VALUES

SERVICE_RELEARN_BASELINE = "relearn_baseline"
SERVICE_MARK_CIRCUIT_MIXED = "mark_circuit_mixed"
SERVICE_PAUSE_ALERTS = "pause_alerts"
SERVICE_ACKNOWLEDGE_ALERT = "acknowledge_alert"
SERVICE_EXPORT_DIAGNOSTICS = "export_diagnostics"
SERVICE_EXPORT_HISTORY_CSV = "export_history_csv"
SERVICE_RUN_MAPPING_CHECKS = "run_mapping_checks"
SERVICE_LABEL_NILM_SIGNATURE = "label_nilm_signature"
SERVICE_IGNORE_NILM_SIGNATURE = "ignore_nilm_signature"
SERVICE_LABEL_NILM_INTERVAL = "label_nilm_interval"
SERVICE_DELETE_NILM_LABEL_INTERVAL = "delete_nilm_label_interval"
SERVICE_SAVE_NILM_INTERVAL_CHANGES = "save_nilm_interval_changes"
SERVICE_DELETE_NILM_APPLIANCE_ASSIGNMENT = "delete_nilm_appliance_assignment"
SERVICE_GENERATE_NILM_SENSOR_LABEL_INTERVALS = "generate_nilm_sensor_label_intervals"
SERVICE_ASSIGN_SIGNATURE_TO_APPLIANCE = "assign_signature_to_appliance"
SERVICE_ASSIGN_SESSION_TO_APPLIANCE = "assign_session_to_appliance"
SERVICE_ASSIGN_INTERVAL_TO_APPLIANCE = "assign_interval_to_appliance"
SERVICE_VALIDATE_NILM_SESSION = "validate_nilm_session"
SERVICE_REJECT_NILM_SESSION = "reject_nilm_session"
SERVICE_VALIDATE_NILM_ASSIGNMENT_HISTORY = "validate_nilm_assignment_history"
SERVICE_CONFIRM_NILM_CONFIGURED_PRIMARY = "confirm_nilm_configured_primary"
SERVICE_RENAME_NILM_APPLIANCE = "rename_nilm_appliance"
SERVICE_CHANGE_NILM_APPLIANCE_PROFILE = "change_nilm_appliance_profile"
SERVICE_CONVERT_NILM_APPLIANCE_TO_DIRECT_METER = (
    "convert_nilm_appliance_to_direct_meter"
)
SERVICE_MERGE_NILM_ASSIGNMENTS = "merge_nilm_assignments"
SERVICE_PUBLISH_NILM_APPLIANCE_ASSIGNMENT = "publish_nilm_appliance_assignment"
SERVICE_UNPUBLISH_NILM_APPLIANCE_ASSIGNMENT = "unpublish_nilm_appliance_assignment"
SERVICE_RETIRE_NILM_APPLIANCE_ASSIGNMENT = "retire_nilm_appliance_assignment"
SERVICE_RESTORE_NILM_ITEM = "restore_nilm_item"
SERVICE_SET_NILM_HELPER_LINK = "set_nilm_helper_link"
SERVICE_REMOVE_NILM_HELPER_LINK = "remove_nilm_helper_link"
SERVICE_SET_NILM_REFERENCE_LINK = "set_nilm_reference_link"
SERVICE_REMOVE_NILM_REFERENCE_LINK = "remove_nilm_reference_link"
SERVICE_SET_CIRCUIT_SENSITIVITY = "set_circuit_sensitivity"
SERVICE_SET_NILM_DETECTION_SENSITIVITY = "set_nilm_detection_sensitivity"
SERVICE_SET_ENERGY_USAGE_SETTINGS = "set_energy_usage_settings"
SERVICE_SET_ENERGY_GOAL_SETTINGS = "set_energy_goal_settings"
SERVICE_SET_ACTIVITY_ALERT_SETTINGS = "set_activity_alert_settings"
SERVICE_SET_BILLING_CYCLE_SETTINGS = "set_billing_cycle_settings"
SERVICE_SET_COST_SETTINGS = "set_cost_settings"
SERVICE_SET_DEMAND_SETTINGS = "set_demand_settings"
SERVICE_SET_CAPACITY_SETTINGS = "set_capacity_settings"
SERVICE_SET_LEG_IMBALANCE_SETTINGS = "set_leg_imbalance_settings"
SERVICE_SET_METRIC_CONSISTENCY_SETTINGS = "set_metric_consistency_settings"
SERVICE_SET_MAINS_BALANCE_SETTINGS = "set_mains_balance_settings"
SERVICE_SET_SOLAR_FLOW_SETTINGS = "set_solar_flow_settings"
SERVICE_SET_STANDBY_SETTINGS = "set_standby_settings"
SERVICE_SET_UTILITY_COMPARISON_SETTINGS = "set_utility_comparison_settings"
SERVICE_START_MAINTENANCE = "start_maintenance"
SERVICE_END_MAINTENANCE = "end_maintenance"
SERVICE_MARK_ALERT_EXPECTED = "mark_alert_expected"
SERVICE_MARK_ALERT_CONFIRMED = "mark_alert_confirmed"
SERVICE_MARK_ALERT_UNHELPFUL = "mark_alert_unhelpful"
SERVICE_MARK_NILM_APPLIANCE_CORRECT = "mark_nilm_appliance_correct"
SERVICE_MARK_NILM_APPLIANCE_WRONG = "mark_nilm_appliance_wrong"
SERVICE_MERGE_NILM_SIGNATURES = "merge_nilm_signatures"
SERVICE_RECALCULATE_SETTING_RECOMMENDATIONS = "recalculate_setting_recommendations"
SERVICE_APPLY_SETTING_RECOMMENDATION = "apply_setting_recommendation"
SERVICE_DENY_SETTING_RECOMMENDATION = "deny_setting_recommendation"
SERVICE_DISMISS_SETTING_RECOMMENDATION = "dismiss_setting_recommendation"
SERVICE_UNDO_SETTING_RECOMMENDATION = "undo_setting_recommendation"
SERVICE_RESET_SETTING_RECOMMENDATION = "reset_setting_recommendation"

ATTR_CIRCUIT_ID = "circuit_id"
ATTR_ENTITY_ID = "entity_id"
ATTR_DURATION = "duration"
ATTR_ALERT_ID = "alert_id"
ATTR_SIGNATURE_ID = "signature_id"
ATTR_SIGNATURE_FINGERPRINT = "signature_fingerprint"
ATTR_INTERVAL_ID = "interval_id"
ATTR_INTERVALS = "intervals"
ATTR_REMOVED_INTERVAL_IDS = "removed_interval_ids"
ATTR_SESSION_ID = "session_id"
ATTR_ON_EDGE_ID = "on_edge_id"
ATTR_ASSIGNMENT_ID = "assignment_id"
ATTR_LABEL = "label"
ATTR_APPLIANCE_PROFILE = "appliance_profile"
ATTR_START = "start"
ATTR_END = "end"
ATTR_APPLIANCE_ID = "appliance_id"
ATTR_MAINS_ENTITY_ID = "mains_entity_id"
ATTR_GROUND_TRUTH_ENTITY_ID = "ground_truth_entity_id"
ATTR_SOURCE = "source"
ATTR_CONFIDENCE = "confidence"
ATTR_OBSERVED_TRANSITION_W = "observed_transition_w"
ATTR_THRESHOLD_W = "threshold_w"
ATTR_PRESET = "preset"
ATTR_WINDOW_DAYS = "window_days"
ATTR_DAILY_SPIKE_RATIO = "daily_spike_ratio"
ATTR_DAILY_GOAL_KWH = "daily_goal_kwh"
ATTR_GOAL_ALERT_RATIO = "goal_alert_ratio"
ATTR_MAX_ACTIVE_MINUTES = "max_active_minutes"
ATTR_MAX_IDLE_MINUTES = "max_idle_minutes"
ATTR_CYCLE_START_DAY = "cycle_start_day"
ATTR_BUDGET_KWH = "budget_kwh"
ATTR_BUDGET_ALERT_RATIO = "budget_alert_ratio"
ATTR_WINDOW_MINUTES = "window_minutes"
ATTR_DEMAND_LIMIT_W = "demand_limit_w"
ATTR_BREAKER_AMPS = "breaker_amps"
ATTR_WARNING_RATIO = "warning_ratio"
ATTR_MINIMUM_TOTAL_POWER_W = "minimum_total_power_w"
ATTR_APPARENT_POWER_TOLERANCE_PERCENT = "apparent_power_tolerance_percent"
ATTR_POWER_FACTOR_TOLERANCE = "power_factor_tolerance"
ATTR_MINIMUM_APPARENT_POWER_VA = "minimum_apparent_power_va"
ATTR_NEGATIVE_TOLERANCE_W = "negative_tolerance_w"
ATTR_EXPORT_TOLERANCE_W = "export_tolerance_w"
ATTR_SOLAR_SURPLUS_THRESHOLD_W = "solar_surplus_threshold_w"
ATTR_HIGH_SOLAR_SURPLUS_THRESHOLD_W = "high_solar_surplus_threshold_w"
ATTR_FLEXIBLE_LOAD_RUNNING_THRESHOLD_W = "flexible_load_running_threshold_w"
ATTR_WINDOW_HOURS = "window_hours"
ATTR_STANDBY_THRESHOLD_W = "standby_threshold_w"
ATTR_ALWAYS_ON_ALERT_W = "always_on_alert_w"
ATTR_UTILITY_ENERGY_ENTITY = "utility_energy_entity"
ATTR_UTILITY_COST_ENTITY = "utility_cost_entity"
ATTR_UTILITY_STATISTIC_ID = "utility_statistic_id"
ATTR_UTILITY_SOURCE_TYPE = "utility_source_type"
ATTR_UTILITY_STATISTIC_PERIOD = "utility_statistic_period"
ATTR_MEASURED_ENERGY_ENTITIES = "measured_energy_entities"
ATTR_TOLERANCE_PERCENT = "tolerance_percent"
ATTR_NOTE = "note"
ATTR_RELEARN = "relearn"
ATTR_RELEARN_ON_END = "relearn_on_end"
ATTR_SOURCE_SIGNATURE_ID = "source_signature_id"
ATTR_TARGET_SIGNATURE_ID = "target_signature_id"
ATTR_SOURCE_ASSIGNMENT_ID = "source_assignment_id"
ATTR_TARGET_ASSIGNMENT_ID = "target_assignment_id"
ATTR_DIRECT_CIRCUIT_ID = "direct_circuit_id"
ATTR_KEEP_ASSIGNMENT_FOR_MASKING = "keep_assignment_for_masking"
ATTR_KEEP_PUBLISHED_ESTIMATE = "keep_published_estimate"
ATTR_HELPER_CIRCUIT_ID = "helper_circuit_id"
ATTR_RELATIONSHIP = "relationship"
ATTR_REFERENCE_STATE_ENTITY_ID = "reference_state_entity_id"
ATTR_REFERENCE_POWER_ENTITY_ID = "reference_power_entity_id"
ATTR_REFERENCE_THRESHOLD_W = "reference_threshold_w"
ATTR_REFERENCE_ON_THRESHOLD = "reference_on_threshold"
ATTR_REFERENCE_OFF_THRESHOLD = "reference_off_threshold"
ATTR_REFERENCE_ON_DWELL_SECONDS = "reference_on_dwell_seconds"
ATTR_REFERENCE_OFF_DWELL_SECONDS = "reference_off_dwell_seconds"
ATTR_REFERENCE_MINIMUM_INTERVAL_SECONDS = "reference_minimum_interval_seconds"
ATTR_REFERENCE_MERGE_GAP_SECONDS = "reference_merge_gap_seconds"
ATTR_REFERENCE_MAXIMUM_UNKNOWN_GAP_SECONDS = "reference_maximum_unknown_gap_seconds"
ATTR_REFERENCE_MAXIMUM_POWER_GAP_SECONDS = "reference_maximum_power_gap_seconds"
ATTR_RECOMMENDATION_ID = "recommendation_id"
ATTR_ENTRY_ID = "entry_id"

_SERVICES_KEY = "_services_setup"
_SENSITIVITY_SERVICE_OPTIONS = ("quiet", "balanced", "sensitive")


def _schema(required: tuple[str, ...] = (), optional: tuple[str, ...] = ()) -> Callable:
    import voluptuous as vol

    fields: dict[Any, Any] = {}
    for field in required:
        fields[vol.Required(field)] = str
    for field in optional:
        fields[vol.Optional(field)] = object
    return vol.Schema(fields, extra=vol.ALLOW_EXTRA)


def _circuit_schema(*optional: str) -> Callable:
    return _schema(optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID, *optional))


def _boolean_value(value: Any, field: str = "value") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "on", "1"}:
            return True
        if normalized in {"false", "no", "off", "0"}:
            return False
    if isinstance(value, (int, float)) and value in {0, 1}:
        return bool(value)
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_boolean",
        translation_placeholders={"field": str(field)},
    )


CIRCUIT_SERVICE_SCHEMA = _circuit_schema()
MARK_CIRCUIT_MIXED_SERVICE_SCHEMA = _schema(
    required=(ATTR_CIRCUIT_ID,), optional=(ATTR_ENTRY_ID,)
)
SENSITIVITY_SERVICE_SCHEMA = _schema(
    required=(ATTR_PRESET,),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTITY_ID),
)
NILM_DETECTION_SENSITIVITY_SERVICE_SCHEMA = _schema(
    required=(ATTR_PRESET,),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)
ENERGY_USAGE_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_WINDOW_DAYS,
        ATTR_DAILY_SPIKE_RATIO,
    ),
)
ENERGY_GOAL_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_DAILY_GOAL_KWH,
        ATTR_GOAL_ALERT_RATIO,
    ),
)
ACTIVITY_ALERT_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_MAX_ACTIVE_MINUTES,
        ATTR_MAX_IDLE_MINUTES,
    ),
)
BILLING_CYCLE_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_CYCLE_START_DAY,
        ATTR_BUDGET_KWH,
        ATTR_BUDGET_ALERT_RATIO,
    ),
)
COST_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_CYCLE_START_DAY,
    ),
)
DEMAND_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_WINDOW_MINUTES,
        ATTR_DEMAND_LIMIT_W,
    ),
)
CAPACITY_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_BREAKER_AMPS,
        ATTR_WARNING_RATIO,
    ),
)
LEG_IMBALANCE_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_WARNING_RATIO,
        ATTR_MINIMUM_TOTAL_POWER_W,
    ),
)
METRIC_CONSISTENCY_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_APPARENT_POWER_TOLERANCE_PERCENT,
        ATTR_POWER_FACTOR_TOLERANCE,
        ATTR_MINIMUM_APPARENT_POWER_VA,
    ),
)
MAINS_BALANCE_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTITY_ID, ATTR_NEGATIVE_TOLERANCE_W),
)
SOLAR_FLOW_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_EXPORT_TOLERANCE_W,
        ATTR_SOLAR_SURPLUS_THRESHOLD_W,
        ATTR_HIGH_SOLAR_SURPLUS_THRESHOLD_W,
        ATTR_FLEXIBLE_LOAD_RUNNING_THRESHOLD_W,
    ),
)
STANDBY_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_WINDOW_HOURS,
        ATTR_STANDBY_THRESHOLD_W,
        ATTR_ALWAYS_ON_ALERT_W,
    ),
)
UTILITY_COMPARISON_SETTINGS_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_UTILITY_ENERGY_ENTITY,
        ATTR_UTILITY_COST_ENTITY,
        ATTR_UTILITY_STATISTIC_ID,
        ATTR_UTILITY_SOURCE_TYPE,
        ATTR_UTILITY_STATISTIC_PERIOD,
        ATTR_MEASURED_ENERGY_ENTITIES,
        ATTR_TOLERANCE_PERCENT,
    ),
)
MAINTENANCE_START_SERVICE_SCHEMA = _schema(
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTITY_ID,
        ATTR_ENTRY_ID,
        ATTR_NOTE,
        ATTR_DURATION,
        ATTR_RELEARN_ON_END,
    ),
)
MAINTENANCE_END_SERVICE_SCHEMA = _schema(
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID, ATTR_RELEARN),
)
ALERT_FEEDBACK_SERVICE_SCHEMA = _schema(
    optional=(ATTR_ALERT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID)
)
NILM_LABEL_SERVICE_SCHEMA = _schema(
    required=(ATTR_SIGNATURE_ID, ATTR_LABEL),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)
NILM_LABEL_INTERVAL_SERVICE_SCHEMA = _schema(
    required=(ATTR_LABEL, ATTR_START, ATTR_END),
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTRY_ID,
        ATTR_ENTITY_ID,
        ATTR_INTERVAL_ID,
        ATTR_ASSIGNMENT_ID,
        ATTR_APPLIANCE_ID,
        ATTR_APPLIANCE_PROFILE,
        ATTR_MAINS_ENTITY_ID,
        ATTR_GROUND_TRUTH_ENTITY_ID,
        ATTR_SOURCE,
        ATTR_CONFIDENCE,
        ATTR_OBSERVED_TRANSITION_W,
    ),
)
NILM_DELETE_LABEL_INTERVAL_SERVICE_SCHEMA = _schema(
    required=(ATTR_INTERVAL_ID,),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)


def _nilm_interval_changes_schema(
    data: Mapping[str, Any] | None,
) -> dict[str, Any]:
    values = dict(data or {})
    for field in (ATTR_LABEL, ATTR_INTERVALS):
        if field not in values:
            raise ValueError(f"Missing required field: {field}")
    intervals = values[ATTR_INTERVALS]
    removed = values.get(ATTR_REMOVED_INTERVAL_IDS, [])
    if (
        not isinstance(intervals, list)
        or len(intervals) > NILM_INTERVAL_CHANGES_MAX_ITEMS
        or not all(isinstance(interval, Mapping) for interval in intervals)
    ):
        raise ValueError("intervals must be a bounded list of mappings")
    if (
        not isinstance(removed, list)
        or len(removed) > NILM_INTERVAL_CHANGES_MAX_ITEMS
        or not all(isinstance(interval_id, str) for interval_id in removed)
    ):
        raise ValueError("removed_interval_ids must be a bounded list of strings")
    return values


NILM_INTERVAL_CHANGES_SERVICE_SCHEMA = _nilm_interval_changes_schema
NILM_SENSOR_LABEL_INTERVAL_SERVICE_SCHEMA = _schema(
    required=(ATTR_LABEL, ATTR_START, ATTR_END),
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTRY_ID,
        ATTR_ENTITY_ID,
        ATTR_GROUND_TRUTH_ENTITY_ID,
        ATTR_ASSIGNMENT_ID,
        ATTR_APPLIANCE_ID,
        ATTR_MAINS_ENTITY_ID,
        ATTR_THRESHOLD_W,
        ATTR_REFERENCE_POWER_ENTITY_ID,
        ATTR_CONFIDENCE,
    ),
)
NILM_ASSIGN_SIGNATURE_SERVICE_SCHEMA = _schema(
    required=(ATTR_SIGNATURE_ID, ATTR_LABEL),
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTRY_ID,
        ATTR_ENTITY_ID,
        ATTR_ASSIGNMENT_ID,
        ATTR_APPLIANCE_ID,
        ATTR_APPLIANCE_PROFILE,
    ),
)
NILM_ASSIGN_SESSION_SERVICE_SCHEMA = _schema(
    required=(ATTR_SESSION_ID, ATTR_LABEL),
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTRY_ID,
        ATTR_ENTITY_ID,
        ATTR_ASSIGNMENT_ID,
        ATTR_SIGNATURE_FINGERPRINT,
        ATTR_ON_EDGE_ID,
        ATTR_APPLIANCE_ID,
        ATTR_APPLIANCE_PROFILE,
    ),
)
NILM_ASSIGN_INTERVAL_SERVICE_SCHEMA = _schema(
    required=(ATTR_INTERVAL_ID, ATTR_LABEL),
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTRY_ID,
        ATTR_ENTITY_ID,
        ATTR_ASSIGNMENT_ID,
        ATTR_APPLIANCE_ID,
        ATTR_APPLIANCE_PROFILE,
    ),
)
NILM_SESSION_VALIDATION_SERVICE_SCHEMA = _schema(
    required=(ATTR_SESSION_ID,),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID, ATTR_ASSIGNMENT_ID),
)
NILM_RENAME_APPLIANCE_SERVICE_SCHEMA = _schema(
    required=(ATTR_ASSIGNMENT_ID, ATTR_LABEL),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)
NILM_CHANGE_APPLIANCE_PROFILE_SERVICE_SCHEMA = _schema(
    required=(ATTR_ASSIGNMENT_ID, ATTR_APPLIANCE_PROFILE),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)
NILM_DIRECT_METER_CONVERSION_SERVICE_SCHEMA = _schema(
    required=(ATTR_ASSIGNMENT_ID, ATTR_DIRECT_CIRCUIT_ID),
    optional=(
        ATTR_CIRCUIT_ID,
        ATTR_ENTRY_ID,
        ATTR_ENTITY_ID,
        ATTR_KEEP_ASSIGNMENT_FOR_MASKING,
        ATTR_KEEP_PUBLISHED_ESTIMATE,
    ),
)
NILM_MERGE_ASSIGNMENTS_SERVICE_SCHEMA = _schema(
    required=(ATTR_SOURCE_ASSIGNMENT_ID, ATTR_TARGET_ASSIGNMENT_ID),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)
NILM_ASSIGNMENT_ACTION_SERVICE_SCHEMA = _schema(
    required=(ATTR_ASSIGNMENT_ID,),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)


def _nilm_restore_schema(data: Mapping[str, Any] | None) -> dict[str, Any]:
    required = {ATTR_ENTRY_ID, ATTR_CIRCUIT_ID}
    allowed = required | {ATTR_ASSIGNMENT_ID, ATTR_SIGNATURE_ID}
    values = dict(data or {})
    missing = required - values.keys()
    extra = values.keys() - allowed
    identifiers = [
        key
        for key in (ATTR_ASSIGNMENT_ID, ATTR_SIGNATURE_ID)
        if str(values.get(key) or "").strip()
    ]
    if missing:
        raise ValueError(f"Missing required field: {', '.join(sorted(missing))}")
    if extra:
        raise ValueError(f"Unsupported field: {', '.join(sorted(extra))}")
    if len(identifiers) != 1:
        raise ValueError("Pass exactly one of assignment_id or signature_id.")
    return values


NILM_RESTORE_SERVICE_SCHEMA = _nilm_restore_schema


def _nilm_helper_link_schema(*, relationship: bool) -> Callable:
    required = {ATTR_CIRCUIT_ID, ATTR_ASSIGNMENT_ID, ATTR_HELPER_CIRCUIT_ID}
    if relationship:
        required.add(ATTR_RELATIONSHIP)
    allowed = required | {ATTR_ENTRY_ID}

    def validate(data: Mapping[str, Any] | None) -> dict[str, Any]:
        values = dict(data or {})
        missing, extra = required - values.keys(), values.keys() - allowed
        if missing:
            raise ValueError(f"Missing required field: {', '.join(sorted(missing))}")
        if extra:
            raise ValueError(f"Unsupported field: {', '.join(sorted(extra))}")
        if relationship and values[ATTR_RELATIONSHIP] not in {
            "corroborates",
            "direct_component",
        }:
            raise ValueError("relationship must be corroborates or direct_component")
        return values

    return validate


NILM_SET_HELPER_LINK_SERVICE_SCHEMA = _nilm_helper_link_schema(relationship=True)
NILM_REMOVE_HELPER_LINK_SERVICE_SCHEMA = _nilm_helper_link_schema(relationship=False)


def _reference_link_number(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite number")
    try:
        return float(value)
    except (TypeError, ValueError) as err:
        raise ValueError(f"{field} must be a finite number") from err


def _normalize_reference_link_settings(values: dict[str, Any]) -> None:
    """Validate service inputs through the pure extraction settings policy."""
    legacy = _reference_link_number(
        values.get(ATTR_REFERENCE_THRESHOLD_W), ATTR_REFERENCE_THRESHOLD_W
    )
    on_present = ATTR_REFERENCE_ON_THRESHOLD in values
    off_present = ATTR_REFERENCE_OFF_THRESHOLD in values
    on_threshold = _reference_link_number(
        values.get(ATTR_REFERENCE_ON_THRESHOLD), ATTR_REFERENCE_ON_THRESHOLD
    )
    off_threshold = _reference_link_number(
        values.get(ATTR_REFERENCE_OFF_THRESHOLD), ATTR_REFERENCE_OFF_THRESHOLD
    )
    if not on_present and not off_present and legacy is not None:
        on_threshold = off_threshold = legacy

    duration_fields = (
        (ATTR_REFERENCE_ON_DWELL_SECONDS, "on_dwell_seconds", 0.0),
        (ATTR_REFERENCE_OFF_DWELL_SECONDS, "off_dwell_seconds", 0.0),
        (ATTR_REFERENCE_MINIMUM_INTERVAL_SECONDS, "minimum_interval_seconds", 0.0),
        (ATTR_REFERENCE_MERGE_GAP_SECONDS, "merge_gap_seconds", 0.0),
        (
            ATTR_REFERENCE_MAXIMUM_UNKNOWN_GAP_SECONDS,
            "maximum_unknown_gap_seconds",
            0.0,
        ),
        (
            ATTR_REFERENCE_MAXIMUM_POWER_GAP_SECONDS,
            "maximum_power_gap_seconds",
            None,
        ),
    )
    durations = {
        setting: _reference_link_number(values.get(field, default), field)
        for field, setting, default in duration_fields
    }
    NilmReferenceExtractionSettings(
        on_threshold=on_threshold,
        off_threshold=off_threshold,
        **durations,
    )
    for field, setting, _ in duration_fields:
        if field in values:
            values[field] = durations[setting]
    if legacy is not None:
        values[ATTR_REFERENCE_THRESHOLD_W] = legacy
    if on_present:
        values[ATTR_REFERENCE_ON_THRESHOLD] = on_threshold
    if off_present:
        values[ATTR_REFERENCE_OFF_THRESHOLD] = off_threshold


def _nilm_reference_link_schema(*, remove: bool) -> Callable:
    required = {ATTR_CIRCUIT_ID, ATTR_ASSIGNMENT_ID}
    reference_fields = {
        ATTR_REFERENCE_STATE_ENTITY_ID,
        ATTR_REFERENCE_POWER_ENTITY_ID,
        ATTR_REFERENCE_THRESHOLD_W,
        ATTR_REFERENCE_ON_THRESHOLD,
        ATTR_REFERENCE_OFF_THRESHOLD,
        ATTR_REFERENCE_ON_DWELL_SECONDS,
        ATTR_REFERENCE_OFF_DWELL_SECONDS,
        ATTR_REFERENCE_MINIMUM_INTERVAL_SECONDS,
        ATTR_REFERENCE_MERGE_GAP_SECONDS,
        ATTR_REFERENCE_MAXIMUM_UNKNOWN_GAP_SECONDS,
        ATTR_REFERENCE_MAXIMUM_POWER_GAP_SECONDS,
    }
    allowed = required | {ATTR_ENTRY_ID} | (set() if remove else reference_fields)

    def validate(data: Mapping[str, Any] | None) -> dict[str, Any]:
        values = dict(data or {})
        missing, extra = required - values.keys(), values.keys() - allowed
        if missing:
            raise ValueError(f"Missing required field: {', '.join(sorted(missing))}")
        if extra:
            raise ValueError(f"Unsupported field: {', '.join(sorted(extra))}")
        if remove:
            return values
        if not any(
            str(values.get(key) or "").strip()
            for key in (
                ATTR_REFERENCE_STATE_ENTITY_ID,
                ATTR_REFERENCE_POWER_ENTITY_ID,
            )
        ):
            raise ValueError("Select a reference state or power entity.")
        _normalize_reference_link_settings(values)
        return values

    return validate


NILM_SET_REFERENCE_LINK_SERVICE_SCHEMA = _nilm_reference_link_schema(remove=False)
NILM_REMOVE_REFERENCE_LINK_SERVICE_SCHEMA = _nilm_reference_link_schema(remove=True)
NILM_SIGNATURE_SERVICE_SCHEMA = _schema(
    required=(ATTR_SIGNATURE_ID,),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)
NILM_MERGE_SERVICE_SCHEMA = _schema(
    required=(ATTR_SOURCE_SIGNATURE_ID, ATTR_TARGET_SIGNATURE_ID),
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
)
RECALCULATE_RECOMMENDATIONS_SERVICE_SCHEMA = _schema(
    optional=(ATTR_CIRCUIT_ID, ATTR_ENTITY_ID),
)


def _recommendation_action_schema() -> Callable:
    base_schema = _schema(
        optional=(ATTR_RECOMMENDATION_ID, ATTR_ENTRY_ID, ATTR_ENTITY_ID),
    )

    def validate(data: Mapping[str, Any] | None) -> dict[str, Any]:
        values = base_schema(data)
        if values.get(ATTR_RECOMMENDATION_ID) or values.get(ATTR_ENTITY_ID):
            return values
        import voluptuous as vol

        raise vol.Invalid("Missing recommendation_id or entity_id.")

    return validate


RECOMMENDATION_ACTION_SERVICE_SCHEMA = _recommendation_action_schema()

_SERVICE_SCHEMAS: dict[str, Callable | None] = {
    SERVICE_RELEARN_BASELINE: CIRCUIT_SERVICE_SCHEMA,
    SERVICE_MARK_CIRCUIT_MIXED: MARK_CIRCUIT_MIXED_SERVICE_SCHEMA,
    SERVICE_PAUSE_ALERTS: _circuit_schema(ATTR_DURATION),
    SERVICE_ACKNOWLEDGE_ALERT: ALERT_FEEDBACK_SERVICE_SCHEMA,
    SERVICE_EXPORT_DIAGNOSTICS: CIRCUIT_SERVICE_SCHEMA,
    SERVICE_EXPORT_HISTORY_CSV: CIRCUIT_SERVICE_SCHEMA,
    SERVICE_RUN_MAPPING_CHECKS: None,
    SERVICE_LABEL_NILM_SIGNATURE: NILM_LABEL_SERVICE_SCHEMA,
    SERVICE_IGNORE_NILM_SIGNATURE: NILM_SIGNATURE_SERVICE_SCHEMA,
    SERVICE_LABEL_NILM_INTERVAL: NILM_LABEL_INTERVAL_SERVICE_SCHEMA,
    SERVICE_DELETE_NILM_LABEL_INTERVAL: NILM_DELETE_LABEL_INTERVAL_SERVICE_SCHEMA,
    SERVICE_SAVE_NILM_INTERVAL_CHANGES: NILM_INTERVAL_CHANGES_SERVICE_SCHEMA,
    SERVICE_DELETE_NILM_APPLIANCE_ASSIGNMENT: NILM_ASSIGNMENT_ACTION_SERVICE_SCHEMA,
    SERVICE_GENERATE_NILM_SENSOR_LABEL_INTERVALS: (
        NILM_SENSOR_LABEL_INTERVAL_SERVICE_SCHEMA
    ),
    SERVICE_ASSIGN_SIGNATURE_TO_APPLIANCE: NILM_ASSIGN_SIGNATURE_SERVICE_SCHEMA,
    SERVICE_ASSIGN_SESSION_TO_APPLIANCE: NILM_ASSIGN_SESSION_SERVICE_SCHEMA,
    SERVICE_ASSIGN_INTERVAL_TO_APPLIANCE: NILM_ASSIGN_INTERVAL_SERVICE_SCHEMA,
    SERVICE_VALIDATE_NILM_SESSION: NILM_SESSION_VALIDATION_SERVICE_SCHEMA,
    SERVICE_REJECT_NILM_SESSION: NILM_SESSION_VALIDATION_SERVICE_SCHEMA,
    SERVICE_VALIDATE_NILM_ASSIGNMENT_HISTORY: NILM_ASSIGNMENT_ACTION_SERVICE_SCHEMA,
    SERVICE_CONFIRM_NILM_CONFIGURED_PRIMARY: NILM_ASSIGNMENT_ACTION_SERVICE_SCHEMA,
    SERVICE_RENAME_NILM_APPLIANCE: NILM_RENAME_APPLIANCE_SERVICE_SCHEMA,
    SERVICE_CHANGE_NILM_APPLIANCE_PROFILE: (
        NILM_CHANGE_APPLIANCE_PROFILE_SERVICE_SCHEMA
    ),
    SERVICE_CONVERT_NILM_APPLIANCE_TO_DIRECT_METER: (
        NILM_DIRECT_METER_CONVERSION_SERVICE_SCHEMA
    ),
    SERVICE_MERGE_NILM_ASSIGNMENTS: NILM_MERGE_ASSIGNMENTS_SERVICE_SCHEMA,
    SERVICE_PUBLISH_NILM_APPLIANCE_ASSIGNMENT: (NILM_ASSIGNMENT_ACTION_SERVICE_SCHEMA),
    SERVICE_UNPUBLISH_NILM_APPLIANCE_ASSIGNMENT: (
        NILM_ASSIGNMENT_ACTION_SERVICE_SCHEMA
    ),
    SERVICE_RETIRE_NILM_APPLIANCE_ASSIGNMENT: (NILM_ASSIGNMENT_ACTION_SERVICE_SCHEMA),
    SERVICE_RESTORE_NILM_ITEM: NILM_RESTORE_SERVICE_SCHEMA,
    SERVICE_SET_NILM_HELPER_LINK: NILM_SET_HELPER_LINK_SERVICE_SCHEMA,
    SERVICE_REMOVE_NILM_HELPER_LINK: NILM_REMOVE_HELPER_LINK_SERVICE_SCHEMA,
    SERVICE_SET_NILM_REFERENCE_LINK: NILM_SET_REFERENCE_LINK_SERVICE_SCHEMA,
    SERVICE_REMOVE_NILM_REFERENCE_LINK: NILM_REMOVE_REFERENCE_LINK_SERVICE_SCHEMA,
    SERVICE_SET_CIRCUIT_SENSITIVITY: SENSITIVITY_SERVICE_SCHEMA,
    SERVICE_SET_NILM_DETECTION_SENSITIVITY: (NILM_DETECTION_SENSITIVITY_SERVICE_SCHEMA),
    SERVICE_SET_ENERGY_USAGE_SETTINGS: ENERGY_USAGE_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_ENERGY_GOAL_SETTINGS: ENERGY_GOAL_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_ACTIVITY_ALERT_SETTINGS: ACTIVITY_ALERT_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_BILLING_CYCLE_SETTINGS: BILLING_CYCLE_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_COST_SETTINGS: COST_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_DEMAND_SETTINGS: DEMAND_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_CAPACITY_SETTINGS: CAPACITY_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_LEG_IMBALANCE_SETTINGS: LEG_IMBALANCE_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_METRIC_CONSISTENCY_SETTINGS: (
        METRIC_CONSISTENCY_SETTINGS_SERVICE_SCHEMA
    ),
    SERVICE_SET_MAINS_BALANCE_SETTINGS: MAINS_BALANCE_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_SOLAR_FLOW_SETTINGS: SOLAR_FLOW_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_STANDBY_SETTINGS: STANDBY_SETTINGS_SERVICE_SCHEMA,
    SERVICE_SET_UTILITY_COMPARISON_SETTINGS: (
        UTILITY_COMPARISON_SETTINGS_SERVICE_SCHEMA
    ),
    SERVICE_START_MAINTENANCE: MAINTENANCE_START_SERVICE_SCHEMA,
    SERVICE_END_MAINTENANCE: MAINTENANCE_END_SERVICE_SCHEMA,
    SERVICE_MARK_ALERT_EXPECTED: ALERT_FEEDBACK_SERVICE_SCHEMA,
    SERVICE_MARK_ALERT_CONFIRMED: ALERT_FEEDBACK_SERVICE_SCHEMA,
    SERVICE_MARK_ALERT_UNHELPFUL: ALERT_FEEDBACK_SERVICE_SCHEMA,
    SERVICE_MARK_NILM_APPLIANCE_CORRECT: ALERT_FEEDBACK_SERVICE_SCHEMA,
    SERVICE_MARK_NILM_APPLIANCE_WRONG: ALERT_FEEDBACK_SERVICE_SCHEMA,
    SERVICE_MERGE_NILM_SIGNATURES: NILM_MERGE_SERVICE_SCHEMA,
    SERVICE_RECALCULATE_SETTING_RECOMMENDATIONS: (
        RECALCULATE_RECOMMENDATIONS_SERVICE_SCHEMA
    ),
    SERVICE_APPLY_SETTING_RECOMMENDATION: RECOMMENDATION_ACTION_SERVICE_SCHEMA,
    SERVICE_DENY_SETTING_RECOMMENDATION: RECOMMENDATION_ACTION_SERVICE_SCHEMA,
    SERVICE_DISMISS_SETTING_RECOMMENDATION: RECOMMENDATION_ACTION_SERVICE_SCHEMA,
    SERVICE_UNDO_SETTING_RECOMMENDATION: RECOMMENDATION_ACTION_SERVICE_SCHEMA,
    SERVICE_RESET_SETTING_RECOMMENDATION: RECOMMENDATION_ACTION_SERVICE_SCHEMA,
}


async def async_setup_services(hass: Any) -> None:
    """Register integration services when a HA-like service registry is present."""
    services = getattr(hass, "services", None)
    register = getattr(services, "async_register", None)
    if register is None:
        return
    if not hasattr(hass, "data"):
        hass.data = {}
    if hass.data.get(DOMAIN, {}).get(_SERVICES_KEY) is True:
        return

    for service, schema in _SERVICE_SCHEMAS.items():
        register(DOMAIN, service, _service_handler(hass, service), schema=schema)

    hass.data.setdefault(DOMAIN, {})[_SERVICES_KEY] = True


async def async_unload_services(hass: Any) -> None:
    """Remove registered integration services."""
    services = getattr(hass, "services", None)
    remove = getattr(services, "async_remove", None)
    if remove is None:
        return

    for service in _SERVICE_SCHEMAS:
        remove(DOMAIN, service)

    domain_data = getattr(hass, "data", {}).get(DOMAIN)
    if isinstance(domain_data, dict):
        domain_data.pop(_SERVICES_KEY, None)


def _service_handler(hass: Any, service: str) -> Callable[[Any], Any]:
    # Recorder event types are limited to 64 characters.
    event_suffix = {
        SERVICE_GENERATE_NILM_SENSOR_LABEL_INTERVALS: "generate_nilm_label_intervals",
        SERVICE_CONVERT_NILM_APPLIANCE_TO_DIRECT_METER: "convert_nilm_to_direct_meter",
    }.get(service, service)

    async def handler(call: Any) -> None:
        data = dict(getattr(call, "data", {}) or {})
        await _dispatch_service(hass, service, data)
        bus = getattr(hass, "bus", None)
        fire = getattr(bus, "async_fire", None)
        if fire is None:
            return
        fire(f"{DOMAIN}_{event_suffix}", data)

    return handler


async def _dispatch_service(hass: Any, service: str, data: dict[str, Any]) -> None:
    # Circuit IDs are local to a meter. Keep registry entity targets scoped to
    # their owning config entry before any handler can mutate retained data.
    entity_entry_ids: set[str] = set()
    entity_ids = _service_entity_ids(data)
    if entity_ids:
        registry = _service_entity_registry(hass)
        for entity_id in entity_ids:
            entity = getattr(registry, "async_get", lambda _id: None)(entity_id)
            if registry is not None and (
                entity is None or getattr(entity, "platform", None) != DOMAIN
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="entity_circuit_id_invalid",
                    translation_placeholders={"entity_id": entity_id},
                )
            if entity is not None and getattr(entity, "platform", None) == DOMAIN:
                entry_id = getattr(entity, "config_entry_id", None)
                if isinstance(entry_id, str) and entry_id:
                    entity_entry_ids.add(entry_id)
    if len(entity_entry_ids) > 1:
        raise ServiceValidationError("Select entities from one analyzer entry.")
    if entity_entry_ids:
        entity_entry_id = next(iter(entity_entry_ids))
        if data.get(ATTR_ENTRY_ID) and data[ATTR_ENTRY_ID] != entity_entry_id:
            raise ServiceValidationError(
                "The entity does not belong to the selected analyzer entry."
            )
        data = {**data, ATTR_ENTRY_ID: entity_entry_id}
    elif entity_ids and not data.get(ATTR_ENTRY_ID):
        # Legacy name-based resolution is safe only when a single loaded meter
        # owns the circuit. Never broadcast an entity-targeted reset.
        circuit_id = _service_circuit_id(hass, data)
        if len(_target_coordinators(hass, circuit_id)) > 1:
            raise ServiceValidationError(
                "Select an analyzer entry for this entity target."
            )
    if service == SERVICE_RUN_MAPPING_CHECKS:
        for coordinator in _loaded_coordinators(hass):
            await _call_if_present(coordinator, "async_run_mapping_checks")
        return

    if service == SERVICE_ACKNOWLEDGE_ALERT:
        await _dispatch_alert_id_action(
            hass,
            data,
            method_name="async_acknowledge_alert",
        )
        return

    if service == SERVICE_MARK_ALERT_EXPECTED:
        await _dispatch_alert_id_action(
            hass,
            data,
            method_name="async_mark_alert_expected",
        )
        return

    if service == SERVICE_MARK_ALERT_CONFIRMED:
        await _dispatch_alert_id_action(
            hass,
            data,
            method_name="async_mark_alert_confirmed",
        )
        return

    if service == SERVICE_MARK_ALERT_UNHELPFUL:
        await _dispatch_alert_id_action(
            hass,
            data,
            method_name="async_mark_alert_unhelpful",
        )
        return

    if service == SERVICE_MARK_NILM_APPLIANCE_CORRECT:
        await _dispatch_alert_id_action(
            hass,
            data,
            method_name="async_mark_nilm_appliance_correct",
        )
        return

    if service == SERVICE_MARK_NILM_APPLIANCE_WRONG:
        await _dispatch_alert_id_action(
            hass,
            data,
            method_name="async_mark_nilm_appliance_wrong",
        )
        return

    if service == SERVICE_RECALCULATE_SETTING_RECOMMENDATIONS:
        circuit_id = _service_circuit_id(hass, data, required=False)
        coordinators = (
            _target_nilm_coordinators(hass, circuit_id, data.get(ATTR_ENTRY_ID))
            if circuit_id is not None
            else (
                [_entry_coordinator(hass, data[ATTR_ENTRY_ID])]
                if data.get(ATTR_ENTRY_ID)
                else _loaded_coordinators(hass)
            )
        )
        for coordinator in coordinators:
            await _call_if_present(
                coordinator,
                "async_recalculate_setting_recommendations",
                circuit_id,
            )
        return

    if service == SERVICE_APPLY_SETTING_RECOMMENDATION:
        recommendation_id = _service_recommendation_id(hass, data)
        for coordinator in _target_recommendation_coordinators(
            hass,
            recommendation_id,
            data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_apply_setting_recommendation",
                recommendation_id,
            )
        return

    if service == SERVICE_DENY_SETTING_RECOMMENDATION:
        recommendation_id = _service_recommendation_id(hass, data)
        for coordinator in _target_recommendation_coordinators(
            hass,
            recommendation_id,
            data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_deny_setting_recommendation",
                recommendation_id,
            )
        return

    if service == SERVICE_DISMISS_SETTING_RECOMMENDATION:
        recommendation_id = _service_recommendation_id(hass, data)
        for coordinator in _target_recommendation_coordinators(
            hass,
            recommendation_id,
            data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_dismiss_setting_recommendation",
                recommendation_id,
            )
        return

    if service == SERVICE_UNDO_SETTING_RECOMMENDATION:
        recommendation_id = _service_recommendation_id(hass, data)
        handled = False
        for coordinator in _target_recommendation_coordinators(
            hass,
            recommendation_id,
            data.get(ATTR_ENTRY_ID),
        ):
            result = await _call_if_present(
                coordinator,
                "async_undo_setting_recommendation",
                recommendation_id,
            )
            handled = handled or result is True
        if not handled:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="recommendation_not_changed",
                translation_placeholders={"recommendation_id": str(recommendation_id)},
            )
        return

    if service == SERVICE_RESET_SETTING_RECOMMENDATION:
        recommendation_id = _service_recommendation_id(hass, data)
        handled = False
        for coordinator in _target_recommendation_coordinators(
            hass,
            recommendation_id,
            data.get(ATTR_ENTRY_ID),
        ):
            result = await _call_if_present(
                coordinator,
                "async_reset_setting_recommendation",
                recommendation_id,
            )
            handled = handled or result is True
        if not handled:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="recommendation_not_changed",
                translation_placeholders={"recommendation_id": str(recommendation_id)},
            )
        return

    if service == SERVICE_LABEL_NILM_SIGNATURE:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_signature_coordinators(
            hass,
            circuit_id,
            data.get(ATTR_SIGNATURE_ID),
            entry_id=data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_label_nilm_signature",
                circuit_id,
                data.get(ATTR_SIGNATURE_ID),
                data.get(ATTR_LABEL),
            )
        return

    if service == SERVICE_IGNORE_NILM_SIGNATURE:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_signature_coordinators(
            hass,
            circuit_id,
            data.get(ATTR_SIGNATURE_ID),
            entry_id=data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_ignore_nilm_signature",
                circuit_id,
                data.get(ATTR_SIGNATURE_ID),
            )
        return

    if service == SERVICE_LABEL_NILM_INTERVAL:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            evidence = await _async_manual_interval_evidence(
                hass,
                coordinator,
                circuit_id,
                [{ATTR_START: data.get(ATTR_START), ATTR_END: data.get(ATTR_END)}],
            )
            await _call_if_present(
                coordinator,
                "async_label_nilm_interval",
                circuit_id,
                label=data.get(ATTR_LABEL),
                start=data.get(ATTR_START),
                end=data.get(ATTR_END),
                appliance_id=data.get(ATTR_APPLIANCE_ID),
                appliance_profile=data.get(ATTR_APPLIANCE_PROFILE),
                assignment_id=data.get(ATTR_ASSIGNMENT_ID),
                mains_entity_id=data.get(ATTR_MAINS_ENTITY_ID),
                ground_truth_entity_id=data.get(ATTR_GROUND_TRUTH_ENTITY_ID),
                interval_id=data.get(ATTR_INTERVAL_ID),
                source="manual",
                evidence=evidence[0],
            )
        return

    if service == SERVICE_DELETE_NILM_LABEL_INTERVAL:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_delete_nilm_label_interval",
                circuit_id,
                data.get(ATTR_INTERVAL_ID),
            )
        return

    if service == SERVICE_SAVE_NILM_INTERVAL_CHANGES:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            drafts = data.get(ATTR_INTERVALS, [])
            evidence = await _async_manual_interval_evidence(
                hass, coordinator, circuit_id, drafts
            )
            enriched_intervals = [
                _manual_interval_draft(draft, item)
                for draft, item in zip(drafts, evidence, strict=True)
            ]
            await _call_if_present(
                coordinator,
                "async_save_nilm_interval_changes",
                circuit_id,
                label=data.get(ATTR_LABEL),
                intervals=enriched_intervals,
                removed_interval_ids=data.get(ATTR_REMOVED_INTERVAL_IDS, []),
                assignment_id=data.get(ATTR_ASSIGNMENT_ID),
                appliance_id=data.get(ATTR_APPLIANCE_ID),
                appliance_profile=data.get(ATTR_APPLIANCE_PROFILE),
            )
        return

    if service == SERVICE_GENERATE_NILM_SENSOR_LABEL_INTERVALS:
        circuit_id = _service_circuit_id(hass, data)
        start_dt = _service_datetime(data.get(ATTR_START), ATTR_START)
        end_dt = _service_datetime(data.get(ATTR_END), ATTR_END)
        if end_dt <= start_dt:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_interval_range",
            )
        ground_truth_entity_id = str(
            data.get(ATTR_GROUND_TRUTH_ENTITY_ID) or ""
        ).strip()
        assignment_id = str(data.get(ATTR_ASSIGNMENT_ID) or "").strip()
        targets = (
            [
                _target_nilm_assignment_coordinator(
                    hass,
                    circuit_id,
                    assignment_id,
                    data.get(ATTR_ENTRY_ID),
                )
            ]
            if assignment_id
            else _target_nilm_coordinators(hass, circuit_id, data.get(ATTR_ENTRY_ID))
        )
        history_cache: dict[str, Any] = {}
        for coordinator in targets:
            assignment = _nilm_reference_assignment(
                coordinator, circuit_id, assignment_id
            )
            requested_power_entity_id = str(
                data.get(ATTR_REFERENCE_POWER_ENTITY_ID) or ""
            ).strip()
            power_entity_id = (
                requested_power_entity_id
                or str(
                    (
                        assignment.get(ATTR_REFERENCE_POWER_ENTITY_ID)
                        if assignment
                        else ""
                    )
                    or ""
                ).strip()
            )
            stored_state_entity_id = str(
                (assignment.get(ATTR_REFERENCE_STATE_ENTITY_ID) if assignment else "")
                or ""
            ).strip()
            state_entity_id = (
                ground_truth_entity_id or stored_state_entity_id or power_entity_id
            )
            if not state_entity_id:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="reference_state_required",
                )
            settings = _nilm_reference_settings(
                assignment,
                threshold_w=data.get(ATTR_THRESHOLD_W),
                has_power_entity=bool(power_entity_id),
            )
            rows = history_cache.get(state_entity_id)
            if rows is None:
                rows = await _async_nilm_sensor_history_rows(
                    hass,
                    state_entity_id,
                    start_dt,
                    end_dt,
                    include_start_time_state=True,
                )
                history_cache[state_entity_id] = rows
            extracted = _nilm_reference_extraction_from_history(
                rows,
                state_entity_id,
                start=start_dt,
                end=end_dt,
                settings=settings,
                power_unit=_nilm_reference_power_unit(hass, state_entity_id),
            )
            if not extracted.intervals:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="no_reference_intervals",
                )
            power_samples: tuple[NilmPowerSample, ...] = ()
            if power_entity_id:
                power_unit = _nilm_reference_power_unit(hass, power_entity_id)
                if not power_unit:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="invalid_reference_power_entity",
                    )
                power_rows = history_cache.get(power_entity_id)
                if power_rows is None:
                    power_rows = await _async_nilm_sensor_history_rows(
                        hass, power_entity_id, start_dt, end_dt
                    )
                    history_cache[power_entity_id] = power_rows
                power_samples = _nilm_reference_power_samples(
                    power_rows, power_entity_id, unit=power_unit
                )
            drafts: list[dict[str, Any]] = []
            for interval in extracted.intervals:
                metrics = (
                    calculate_reference_power_metrics(
                        power_samples,
                        start=interval.start,
                        end=interval.end,
                        maximum_power_gap_seconds=settings.maximum_power_gap_seconds,
                    )
                    if power_entity_id
                    else None
                )
                evidence = _nilm_reference_evidence(
                    interval,
                    settings=settings,
                    state_entity_id=state_entity_id,
                    power_entity_id=power_entity_id,
                    metrics=metrics,
                )
                drafts.append(
                    {
                        "start": interval.start.isoformat(),
                        "end": interval.end.isoformat(),
                        "appliance_id": data.get(ATTR_APPLIANCE_ID),
                        "mains_entity_id": data.get(ATTR_MAINS_ENTITY_ID),
                        "ground_truth_entity_id": state_entity_id,
                        "validation_start": interval.validation_start.isoformat(),
                        "validation_end": interval.validation_end.isoformat(),
                        "interval_id": _nilm_reference_interval_id(
                            circuit_id,
                            assignment_id,
                            state_entity_id,
                            interval.start.isoformat(),
                            interval.end.isoformat(),
                        ),
                        "source": "reference_sensor",
                        "confidence": evidence["evidence_confidence"],
                        "evidence": evidence,
                    }
                )
            await _call_if_present(
                coordinator,
                "async_save_nilm_interval_changes",
                circuit_id,
                label=data.get(ATTR_LABEL),
                intervals=drafts,
                assignment_id=assignment_id or None,
                appliance_id=data.get(ATTR_APPLIANCE_ID),
                reference_import_summary={
                    "candidate_interval_count": (
                        extracted.diagnostics.candidate_interval_count
                    ),
                    "imported_interval_count": len(drafts),
                    "discarded_minimum_duration_count": (
                        extracted.diagnostics.discarded_minimum_duration
                    ),
                    "bridged_unknown_gap_count": (
                        extracted.diagnostics.bridged_unknown_gap_count
                    ),
                    "merged_inactive_gap_count": (
                        extracted.diagnostics.merged_inactive_gap_count
                    ),
                    "low_coverage_interval_count": (
                        extracted.diagnostics.low_coverage_interval_count
                    ),
                    "warnings": sorted(
                        {
                            flag
                            for draft in drafts
                            for flag in draft["evidence"]["quality_flags"]
                        }
                    )[:16],
                },
            )
        return

    if service == SERVICE_ASSIGN_SIGNATURE_TO_APPLIANCE:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_signature_coordinators(
            hass,
            circuit_id,
            data.get(ATTR_SIGNATURE_ID),
            entry_id=data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_assign_nilm_signature",
                circuit_id,
                data.get(ATTR_SIGNATURE_ID),
                label=data.get(ATTR_LABEL),
                appliance_id=data.get(ATTR_APPLIANCE_ID),
                appliance_profile=data.get(ATTR_APPLIANCE_PROFILE),
                assignment_id=data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_ASSIGN_SESSION_TO_APPLIANCE:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            controller = getattr(coordinator, "nilm_controller", None)
            result = await _call_if_present(
                controller if controller is not None else coordinator,
                "async_assign_nilm_session",
                circuit_id,
                data.get(ATTR_SESSION_ID),
                label=data.get(ATTR_LABEL),
                signature_fingerprint=data.get(ATTR_SIGNATURE_FINGERPRINT),
                on_edge_id=data.get(ATTR_ON_EDGE_ID),
                appliance_id=data.get(ATTR_APPLIANCE_ID),
                appliance_profile=data.get(ATTR_APPLIANCE_PROFILE),
                assignment_id=data.get(ATTR_ASSIGNMENT_ID),
            )
            if controller is not None and not isinstance(result, Mapping):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="session_assignment_failed",
                )
        return

    if service == SERVICE_ASSIGN_INTERVAL_TO_APPLIANCE:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_interval_coordinators(
            hass,
            circuit_id,
            data.get(ATTR_INTERVAL_ID),
            entry_id=data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_assign_nilm_interval",
                circuit_id,
                data.get(ATTR_INTERVAL_ID),
                label=data.get(ATTR_LABEL),
                appliance_id=data.get(ATTR_APPLIANCE_ID),
                appliance_profile=data.get(ATTR_APPLIANCE_PROFILE),
                assignment_id=data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_VALIDATE_NILM_SESSION:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_validate_nilm_session",
                circuit_id,
                data.get(ATTR_SESSION_ID),
                assignment_id=data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_REJECT_NILM_SESSION:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_reject_nilm_session",
                circuit_id,
                data.get(ATTR_SESSION_ID),
                assignment_id=data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_VALIDATE_NILM_ASSIGNMENT_HISTORY:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_validate_nilm_assignment_history",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_CONFIRM_NILM_CONFIGURED_PRIMARY:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_confirm_nilm_configured_primary",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_RENAME_NILM_APPLIANCE:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_rename_nilm_appliance",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
                label=data.get(ATTR_LABEL),
            )
        return

    if service == SERVICE_CHANGE_NILM_APPLIANCE_PROFILE:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_change_nilm_appliance_profile",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
                appliance_profile=data.get(ATTR_APPLIANCE_PROFILE),
            )
        return

    if service == SERVICE_CONVERT_NILM_APPLIANCE_TO_DIRECT_METER:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_convert_nilm_assignment_to_direct_meter",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
                direct_circuit_id=data.get(ATTR_DIRECT_CIRCUIT_ID),
                keep_assignment_for_masking=data.get(
                    ATTR_KEEP_ASSIGNMENT_FOR_MASKING,
                    True,
                )
                if ATTR_KEEP_ASSIGNMENT_FOR_MASKING not in data
                else _boolean_value(
                    data[ATTR_KEEP_ASSIGNMENT_FOR_MASKING],
                    ATTR_KEEP_ASSIGNMENT_FOR_MASKING,
                ),
                keep_published_estimate=_boolean_value(
                    data.get(
                        ATTR_KEEP_PUBLISHED_ESTIMATE,
                        False,
                    ),
                    ATTR_KEEP_PUBLISHED_ESTIMATE,
                ),
            )
        return

    if service == SERVICE_MERGE_NILM_ASSIGNMENTS:
        source_assignment_id = str(data.get(ATTR_SOURCE_ASSIGNMENT_ID) or "").strip()
        target_assignment_id = str(data.get(ATTR_TARGET_ASSIGNMENT_ID) or "").strip()
        if source_assignment_id == target_assignment_id:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="duplicate_assignment_ids",
            )
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_merge_nilm_assignments",
                circuit_id,
                source_assignment_id,
                target_assignment_id,
            )
        return

    if service == SERVICE_PUBLISH_NILM_APPLIANCE_ASSIGNMENT:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_publish_nilm_appliance_assignment",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_UNPUBLISH_NILM_APPLIANCE_ASSIGNMENT:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_unpublish_nilm_appliance_assignment",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_RETIRE_NILM_APPLIANCE_ASSIGNMENT:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_retire_nilm_appliance_assignment",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_DELETE_NILM_APPLIANCE_ASSIGNMENT:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_coordinators(
            hass, circuit_id, data.get(ATTR_ENTRY_ID)
        ):
            await _call_if_present(
                coordinator,
                "async_delete_nilm_appliance_assignment",
                circuit_id,
                data.get(ATTR_ASSIGNMENT_ID),
            )
        return

    if service == SERVICE_RESTORE_NILM_ITEM:
        circuit_id = str(data.get(ATTR_CIRCUIT_ID) or "").strip()
        target = _target_entry_circuit_coordinator(
            hass,
            str(data.get(ATTR_ENTRY_ID) or "").strip(),
            circuit_id,
        )[0]
        restore_target = target
        if not callable(getattr(restore_target, "async_restore_nilm_item", None)):
            restore_target = getattr(target, "nilm_controller", target)
        await _call_if_present(
            restore_target,
            "async_restore_nilm_item",
            circuit_id,
            assignment_id=data.get(ATTR_ASSIGNMENT_ID),
            signature_id=data.get(ATTR_SIGNATURE_ID),
        )
        return

    if service in {SERVICE_SET_NILM_HELPER_LINK, SERVICE_REMOVE_NILM_HELPER_LINK}:
        circuit_id = str(data.get(ATTR_CIRCUIT_ID) or "").strip()
        target = _target_nilm_helper_link_coordinator(
            hass,
            circuit_id,
            str(data.get(ATTR_ASSIGNMENT_ID) or "").strip(),
            str(data.get(ATTR_HELPER_CIRCUIT_ID) or "").strip(),
            data.get(ATTR_ENTRY_ID),
        )
        kwargs = {"helper_circuit_id": data.get(ATTR_HELPER_CIRCUIT_ID)}
        method = "async_remove_nilm_helper_link"
        if service == SERVICE_SET_NILM_HELPER_LINK:
            method = "async_set_nilm_helper_link"
            kwargs["relationship"] = data.get(ATTR_RELATIONSHIP)
        await _call_if_present(
            target, method, circuit_id, data.get(ATTR_ASSIGNMENT_ID), **kwargs
        )
        return

    if service in {
        SERVICE_SET_NILM_REFERENCE_LINK,
        SERVICE_REMOVE_NILM_REFERENCE_LINK,
    }:
        circuit_id = str(data.get(ATTR_CIRCUIT_ID) or "").strip()
        assignment_id = str(data.get(ATTR_ASSIGNMENT_ID) or "").strip()
        target = _target_nilm_assignment_coordinator(
            hass,
            circuit_id,
            assignment_id,
            data.get(ATTR_ENTRY_ID),
        )
        if service == SERVICE_SET_NILM_REFERENCE_LINK:
            kwargs = {
                "state_entity_id": data.get(ATTR_REFERENCE_STATE_ENTITY_ID),
                "power_entity_id": data.get(ATTR_REFERENCE_POWER_ENTITY_ID),
                "threshold_w": data.get(ATTR_REFERENCE_THRESHOLD_W),
            }
            reference_settings = {
                ATTR_REFERENCE_ON_THRESHOLD: "on_threshold",
                ATTR_REFERENCE_OFF_THRESHOLD: "off_threshold",
                ATTR_REFERENCE_ON_DWELL_SECONDS: "on_dwell_seconds",
                ATTR_REFERENCE_OFF_DWELL_SECONDS: "off_dwell_seconds",
                ATTR_REFERENCE_MINIMUM_INTERVAL_SECONDS: "minimum_interval_seconds",
                ATTR_REFERENCE_MERGE_GAP_SECONDS: "merge_gap_seconds",
                ATTR_REFERENCE_MAXIMUM_UNKNOWN_GAP_SECONDS: (
                    "maximum_unknown_gap_seconds"
                ),
                ATTR_REFERENCE_MAXIMUM_POWER_GAP_SECONDS: "maximum_power_gap_seconds",
            }
            kwargs.update(
                {
                    argument: data[field]
                    for field, argument in reference_settings.items()
                    if field in data
                }
            )
            await _call_if_present(
                target,
                "async_set_nilm_reference_link",
                circuit_id,
                assignment_id,
                **kwargs,
            )
        else:
            await _call_if_present(
                target,
                "async_remove_nilm_reference_link",
                circuit_id,
                assignment_id,
            )
        return

    if service == SERVICE_MERGE_NILM_SIGNATURES:
        circuit_id = _service_circuit_id(hass, data)
        for coordinator in _target_nilm_signature_coordinators(
            hass,
            circuit_id,
            data.get(ATTR_SOURCE_SIGNATURE_ID),
            data.get(ATTR_TARGET_SIGNATURE_ID),
            entry_id=data.get(ATTR_ENTRY_ID),
        ):
            await _call_if_present(
                coordinator,
                "async_merge_nilm_signatures",
                circuit_id,
                data.get(ATTR_SOURCE_SIGNATURE_ID),
                data.get(ATTR_TARGET_SIGNATURE_ID),
            )
        return

    circuit_id = _service_circuit_id(hass, data)
    coordinators = (
        _target_entry_circuit_coordinator(hass, data.get(ATTR_ENTRY_ID), circuit_id)
        if data.get(ATTR_ENTRY_ID)
        else _target_coordinators(hass, circuit_id)
    )
    for coordinator in coordinators:
        if service == SERVICE_RELEARN_BASELINE:
            await _call_if_present(coordinator, "async_relearn_baseline", circuit_id)
        elif service == SERVICE_MARK_CIRCUIT_MIXED:
            await _call_if_present(coordinator, "async_mark_circuit_mixed", circuit_id)
        elif service == SERVICE_PAUSE_ALERTS:
            await _call_if_present(
                coordinator,
                "async_pause_alerts",
                circuit_id,
                data.get(ATTR_DURATION),
            )
        elif service == SERVICE_EXPORT_DIAGNOSTICS:
            await _call_if_present(coordinator, "async_export_diagnostics", circuit_id)
        elif service == SERVICE_EXPORT_HISTORY_CSV:
            await _call_if_present(coordinator, "async_export_history_csv", circuit_id)
        elif service == SERVICE_SET_CIRCUIT_SENSITIVITY:
            await _call_if_present(
                coordinator,
                "async_set_circuit_sensitivity",
                circuit_id,
                _service_sensitivity_preset(data.get(ATTR_PRESET)),
            )
        elif service == SERVICE_SET_NILM_DETECTION_SENSITIVITY:
            await _call_if_present(
                coordinator,
                "async_set_nilm_detection_sensitivity",
                circuit_id,
                _service_sensitivity_preset(
                    data.get(ATTR_PRESET), nilm=True,
                ),
            )
        elif service == SERVICE_SET_ENERGY_USAGE_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_energy_usage_settings",
                circuit_id,
                data.get(ATTR_WINDOW_DAYS),
                data.get(ATTR_DAILY_SPIKE_RATIO),
            )
        elif service == SERVICE_SET_ENERGY_GOAL_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_energy_goal_settings",
                circuit_id,
                data.get(ATTR_DAILY_GOAL_KWH),
                data.get(ATTR_GOAL_ALERT_RATIO),
            )
        elif service == SERVICE_SET_DEMAND_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_demand_settings",
                circuit_id,
                data.get(ATTR_WINDOW_MINUTES),
                data.get(ATTR_DEMAND_LIMIT_W),
            )
        elif service == SERVICE_SET_CAPACITY_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_capacity_settings",
                circuit_id,
                data.get(ATTR_BREAKER_AMPS),
                data.get(ATTR_WARNING_RATIO),
            )
        elif service == SERVICE_SET_LEG_IMBALANCE_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_leg_imbalance_settings",
                circuit_id,
                data.get(ATTR_WARNING_RATIO),
                data.get(ATTR_MINIMUM_TOTAL_POWER_W),
            )
        elif service == SERVICE_SET_METRIC_CONSISTENCY_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_metric_consistency_settings",
                circuit_id,
                data.get(ATTR_APPARENT_POWER_TOLERANCE_PERCENT),
                data.get(ATTR_POWER_FACTOR_TOLERANCE),
                data.get(ATTR_MINIMUM_APPARENT_POWER_VA),
            )
        elif service == SERVICE_SET_MAINS_BALANCE_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_mains_balance_settings",
                circuit_id,
                data.get(ATTR_NEGATIVE_TOLERANCE_W),
            )
        elif service == SERVICE_SET_SOLAR_FLOW_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_solar_flow_settings",
                circuit_id,
                data.get(ATTR_EXPORT_TOLERANCE_W),
                data.get(ATTR_SOLAR_SURPLUS_THRESHOLD_W),
                data.get(ATTR_HIGH_SOLAR_SURPLUS_THRESHOLD_W),
                data.get(ATTR_FLEXIBLE_LOAD_RUNNING_THRESHOLD_W),
            )
        elif service == SERVICE_SET_ACTIVITY_ALERT_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_activity_alert_settings",
                circuit_id,
                data.get(ATTR_MAX_ACTIVE_MINUTES),
                data.get(ATTR_MAX_IDLE_MINUTES),
            )
        elif service == SERVICE_SET_BILLING_CYCLE_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_billing_cycle_settings",
                circuit_id,
                data.get(ATTR_CYCLE_START_DAY),
                data.get(ATTR_BUDGET_KWH),
                data.get(ATTR_BUDGET_ALERT_RATIO),
            )
        elif service == SERVICE_SET_COST_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_cost_settings",
                circuit_id,
                data.get(ATTR_CYCLE_START_DAY),
            )
        elif service == SERVICE_SET_STANDBY_SETTINGS:
            await _call_if_present(
                coordinator,
                "async_set_standby_settings",
                circuit_id,
                data.get(ATTR_WINDOW_HOURS),
                data.get(ATTR_STANDBY_THRESHOLD_W),
                data.get(ATTR_ALWAYS_ON_ALERT_W),
            )
        elif service == SERVICE_SET_UTILITY_COMPARISON_SETTINGS:
            utility_cost_entity = data.get(ATTR_UTILITY_COST_ENTITY)
            await _call_if_present(
                coordinator,
                "async_set_utility_comparison_settings",
                circuit_id,
                data.get(ATTR_UTILITY_ENERGY_ENTITY),
                data.get(ATTR_MEASURED_ENERGY_ENTITIES),
                data.get(ATTR_TOLERANCE_PERCENT),
                data.get(ATTR_UTILITY_STATISTIC_ID),
                data.get(ATTR_UTILITY_SOURCE_TYPE),
                data.get(ATTR_UTILITY_STATISTIC_PERIOD),
                **(
                    {"utility_cost_entity": utility_cost_entity}
                    if utility_cost_entity is not None
                    else {}
                ),
            )
        elif service == SERVICE_START_MAINTENANCE:
            await _call_if_present(
                coordinator,
                "async_start_maintenance",
                circuit_id,
                data.get(ATTR_NOTE, ""),
                data.get(ATTR_DURATION),
                _boolean_value(
                    data.get(ATTR_RELEARN_ON_END, False), ATTR_RELEARN_ON_END
                ),
            )
        elif service == SERVICE_END_MAINTENANCE:
            await _call_if_present(
                coordinator,
                "async_end_maintenance",
                circuit_id,
                _boolean_value(data.get(ATTR_RELEARN, False), ATTR_RELEARN),
            )


def _service_circuit_id(
    hass: Any,
    data: Mapping[str, Any],
    *,
    required: bool = True,
) -> str | None:
    circuit_id = data.get(ATTR_CIRCUIT_ID)
    normalized_circuit_id = None
    if isinstance(circuit_id, str):
        normalized = circuit_id.strip()
        if normalized:
            normalized_circuit_id = normalized

    entity_ids = _service_entity_ids(data)
    if entity_ids:
        entity_circuit_id = _circuit_id_from_service_entity_ids(hass, entity_ids)
        if (
            normalized_circuit_id is not None
            and normalized_circuit_id != entity_circuit_id
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="circuit_id_mismatch",
                translation_placeholders={
                    "circuit_id": str(normalized_circuit_id),
                    "entity_circuit_id": str(entity_circuit_id),
                },
            )
        return entity_circuit_id

    if normalized_circuit_id is not None:
        return normalized_circuit_id

    if required:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_circuit_id",
        )
    return None


def _service_sensitivity_preset(
    value: Any,
    *,
    nilm: bool = False,
) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in (
        NILM_DETECTION_MIN_DELTA_W_BY_SENSITIVITY if nilm else SENSITIVITY_VALUES
    ):
        return normalized

    choices = ", ".join(
        NILM_DETECTION_MIN_DELTA_W_BY_SENSITIVITY
        if nilm
        else _SENSITIVITY_SERVICE_OPTIONS
    )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="invalid_sensitivity",
        translation_placeholders={
            "value": str(value),
            "choices": choices,
        },
    )


def _service_entity_ids(data: Mapping[str, Any]) -> tuple[str, ...]:
    entity_id = data.get(ATTR_ENTITY_ID)
    if isinstance(entity_id, str):
        normalized = entity_id.strip()
        return (normalized,) if normalized else ()
    if isinstance(entity_id, Iterable) and not isinstance(entity_id, (str, bytes)):
        values = [str(value).strip() for value in entity_id if str(value).strip()]
        return tuple(dict.fromkeys(values))
    return ()


def _circuit_id_from_service_entity_ids(hass: Any, entity_ids: Iterable[str]) -> str:
    resolved_circuit_ids = {
        _circuit_id_from_analyzer_entity_id(hass, entity_id) for entity_id in entity_ids
    }
    if len(resolved_circuit_ids) == 1:
        return next(iter(resolved_circuit_ids))
    if resolved_circuit_ids:
        ordered = ", ".join(sorted(resolved_circuit_ids))
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="multiple_target_circuits",
            translation_placeholders={"circuit_ids": ordered},
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="missing_circuit_id",
    )


def _circuit_id_from_analyzer_entity_id(hass: Any, entity_id: str) -> str:
    registry_circuit_id = _circuit_id_from_entity_registry(hass, entity_id)
    if registry_circuit_id is not None:
        return registry_circuit_id

    object_id = str(entity_id).strip().split(".", 1)[-1]
    if not object_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entity_circuit_id_invalid",
            translation_placeholders={"entity_id": str(entity_id)},
        )

    known_suffixes = _known_analyzer_entity_suffixes()
    matches: list[str] = []
    for circuit_id in sorted(
        _all_known_circuit_ids(hass),
        key=lambda value: (-len(value), value),
    ):
        prefix = f"{circuit_id}_"
        if not object_id.startswith(prefix):
            continue
        suffix = object_id[len(prefix) :]
        if suffix in known_suffixes:
            matches.append(circuit_id)

    if len(matches) == 1:
        return matches[0]
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="entity_circuit_id_invalid",
        translation_placeholders={"entity_id": str(entity_id)},
    )


def _service_entity_registry(hass: Any) -> Any | None:
    if er is None:
        return None
    async_get = getattr(er, "async_get", None)
    if async_get is None:
        return None
    try:
        return async_get(hass)
    except TypeError:
        return None


def _circuit_id_from_entity_registry(hass: Any, entity_id: str) -> str | None:
    registry = _service_entity_registry(hass)
    entry = getattr(registry, "async_get", lambda _entity_id: None)(entity_id)
    if entry is None or getattr(entry, "platform", None) != DOMAIN:
        return None

    unique_id = str(getattr(entry, "unique_id", "") or "")
    return _circuit_id_from_unique_id(unique_id)


def _circuit_id_from_unique_id(unique_id: str) -> str | None:
    known_suffixes = _known_analyzer_entity_suffixes()
    for suffix in sorted(known_suffixes, key=len, reverse=True):
        marker = f"_{suffix}"
        if unique_id.endswith(marker):
            entry_and_circuit = unique_id[: -len(marker)]
            _entry_id, separator, circuit_id = entry_and_circuit.partition("_")
            if separator and circuit_id:
                return circuit_id
    return None


def _all_known_circuit_ids(hass: Any) -> set[str]:
    return {
        known_circuit_id
        for coordinator in _loaded_coordinators(hass)
        for known_circuit_id in _known_circuit_ids(coordinator)
    }


def _known_analyzer_entity_suffixes() -> set[str]:
    from .binary_sensor import BINARY_SENSOR_ENTITY_TIER_BY_KEY
    from .button import CIRCUIT_BUTTON_DESCRIPTIONS
    from .number import CIRCUIT_NUMBER_DESCRIPTIONS
    from .select import CIRCUIT_SELECT_DESCRIPTIONS
    from .sensor import SENSOR_ENTITY_TIER_BY_KEY
    from .switch import CIRCUIT_SWITCH_DESCRIPTIONS

    return {
        *SENSOR_ENTITY_TIER_BY_KEY,
        *BINARY_SENSOR_ENTITY_TIER_BY_KEY,
        *(description.key for description in CIRCUIT_BUTTON_DESCRIPTIONS),
        *(description.key for description in CIRCUIT_SELECT_DESCRIPTIONS),
        *(description.key for description in CIRCUIT_NUMBER_DESCRIPTIONS),
        *(description.key for description in CIRCUIT_SWITCH_DESCRIPTIONS),
    }


def _target_coordinators(hass: Any, circuit_id: Any) -> list[Any]:
    coordinators = _loaded_coordinators(hass)
    if not isinstance(circuit_id, str):
        return coordinators
    if not coordinators:
        return []

    matched = []
    for coordinator in coordinators:
        known_circuit_ids = _known_circuit_ids(coordinator)
        has_circuit = getattr(coordinator, "has_circuit", None)
        if (
            (callable(has_circuit) and has_circuit(circuit_id))
            or circuit_id in known_circuit_ids
            or (not callable(has_circuit) and not known_circuit_ids)
        ):
            matched.append(coordinator)
    if matched:
        return matched
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="circuit_not_found",
        translation_placeholders={"circuit_id": str(circuit_id)},
    )


def _target_nilm_coordinators(
    hass: Any,
    circuit_id: Any,
    entry_id: Any = None,
) -> list[Any]:
    """Return the requested entry's source, or preserve legacy broadcast."""
    if isinstance(entry_id, str) and entry_id.strip():
        return _target_entry_circuit_coordinator(hass, entry_id.strip(), circuit_id)
    return _target_coordinators(hass, circuit_id)


def _entry_coordinator(hass: Any, entry_id: str) -> Any:
    domain_data = getattr(hass, "data", {}).get(DOMAIN, {})
    coordinator = (
        domain_data.get(entry_id)
        if isinstance(domain_data, dict) and isinstance(entry_id, str)
        else None
    )
    if coordinator is None or not hasattr(coordinator, "async_set_updated_data"):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_found",
            translation_placeholders={"entry_id": str(entry_id)},
        )
    return coordinator


def _target_entry_circuit_coordinator(
    hass: Any, entry_id: str, circuit_id: str
) -> list[Any]:
    coordinator = _entry_coordinator(hass, entry_id)
    known_circuit_ids = _known_circuit_ids(coordinator)
    has_circuit = getattr(coordinator, "has_circuit", None)
    if not (
        (callable(has_circuit) and has_circuit(circuit_id))
        or circuit_id in known_circuit_ids
        or (not callable(has_circuit) and not known_circuit_ids)
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_circuit_not_found",
            translation_placeholders={
                "circuit_id": str(circuit_id),
                "entry_id": str(entry_id),
            },
        )
    return [coordinator]


def _target_nilm_helper_link_coordinator(
    hass: Any,
    circuit_id: str,
    assignment_id: str,
    helper_circuit_id: str,
    entry_id: Any = None,
) -> Any:
    """Require one entry that owns both assignment and helper circuit."""
    candidates = (
        _target_entry_circuit_coordinator(hass, entry_id.strip(), circuit_id)
        if isinstance(entry_id, str) and entry_id.strip()
        else _loaded_coordinators(hass)
    )
    matched = [
        coordinator
        for coordinator in candidates
        if any(
            item.get("assignment_id") == assignment_id
            for item in getattr(
                getattr(coordinator, "store_data", None),
                "nilm_appliance_assignments_by_circuit",
                {},
            ).get(circuit_id, ())
            if isinstance(item, Mapping)
        )
        and helper_circuit_id in _known_circuit_ids(coordinator)
    ]
    if len(matched) != 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=(
                "nilm_helper_link_target_ambiguous"
                if len(matched) > 1
                else "nilm_helper_link_target_not_found"
            ),
        )
    return matched[0]


def _target_nilm_assignment_coordinator(
    hass: Any,
    circuit_id: str,
    assignment_id: str,
    entry_id: Any = None,
) -> Any:
    """Require one entry that owns the requested NILM assignment."""
    candidates = (
        _target_entry_circuit_coordinator(hass, entry_id.strip(), circuit_id)
        if isinstance(entry_id, str) and entry_id.strip()
        else _loaded_coordinators(hass)
    )
    matched = [
        coordinator
        for coordinator in candidates
        if any(
            item.get("assignment_id") == assignment_id
            for item in getattr(
                getattr(coordinator, "store_data", None),
                "nilm_appliance_assignments_by_circuit",
                {},
            ).get(circuit_id, ())
            if isinstance(item, Mapping)
        )
    ]
    if len(matched) != 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=(
                "nilm_assignment_target_ambiguous"
                if len(matched) > 1
                else "nilm_assignment_target_not_found"
            ),
        )
    return matched[0]


def _known_circuit_ids(coordinator: Any) -> set[str]:
    circuit_ids = {
        str(config.circuit_id)
        for config in getattr(coordinator, "circuit_configs", ())
        if getattr(config, "circuit_id", None)
    }
    store_data = getattr(coordinator, "store_data", None)
    if store_data is None:
        return circuit_ids
    for attr in (
        "energy_usage_by_circuit",
        "demand_by_circuit",
        "standby_by_circuit",
        "weather_context_by_circuit",
        "weather_context_history_by_circuit",
        "water_context_history_by_circuit",
        "nilm_signatures",
        "nilm_unknown_loads_by_circuit",
        "nilm_label_intervals_by_circuit",
        "nilm_appliance_assignments_by_circuit",
        "maintenance_by_circuit",
    ):
        values = getattr(store_data, attr, None)
        if isinstance(values, Mapping):
            circuit_ids.update(str(key) for key in values)
    baselines = getattr(store_data, "baselines", None)
    if isinstance(baselines, Mapping):
        circuit_ids.update(str(key).split(":", 1)[0] for key in baselines)
    alerts = getattr(store_data, "alerts", ())
    if not isinstance(alerts, (str, bytes)):
        try:
            iterator = iter(alerts)
        except TypeError:
            iterator = iter(())
        for alert in iterator:
            alert_circuit_id = getattr(alert, "circuit_id", None)
            if alert_circuit_id:
                circuit_ids.add(str(alert_circuit_id))
    return circuit_ids


def _loaded_coordinators(hass: Any) -> list[Any]:
    domain_data = getattr(hass, "data", {}).get(DOMAIN, {})
    if not isinstance(domain_data, dict):
        return []
    return [
        value
        for key, value in domain_data.items()
        if key != _SERVICES_KEY and hasattr(value, "async_set_updated_data")
    ]


async def _dispatch_alert_id_action(
    hass: Any,
    data: Mapping[str, Any],
    *,
    method_name: str,
) -> None:
    alert_id = data.get(ATTR_ALERT_ID)
    entry_id = data.get(ATTR_ENTRY_ID)
    if isinstance(alert_id, str) and alert_id.strip():
        alert_id = alert_id.strip()
        target_coordinators = (
            [_entry_coordinator(hass, entry_id)]
            if entry_id
            else _loaded_coordinators(hass)
        )
        if not entry_id and len(target_coordinators) > 1:
            target_coordinators = [
                coordinator
                for coordinator in target_coordinators
                if _coordinator_has_alert_id(coordinator, alert_id)
            ]
            if len(target_coordinators) > 1:
                raise ServiceValidationError(
                    "Alert matches multiple energy analyzer entries. Pass entry_id."
                )
    else:
        circuit_id = _service_circuit_id(hass, data)
        target_coordinators = (
            _target_entry_circuit_coordinator(hass, entry_id, circuit_id)
            if entry_id
            else _target_coordinators(hass, circuit_id)
        )
        alert_id = _single_active_alert_id_for_circuit(
            circuit_id,
            target_coordinators,
        )

    handled = False
    for coordinator in target_coordinators:
        result = await _call_if_present(coordinator, method_name, alert_id)
        handled = handled or result is True

    if not handled:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="alert_not_found",
            translation_placeholders={"alert_id": str(alert_id)},
        )


def _coordinator_has_alert_id(coordinator: Any, alert_id: str) -> bool:
    lookup = getattr(
        getattr(coordinator, "evidence_actions", None), "alert_for_id", None
    )
    if callable(lookup):
        return lookup(alert_id) is not None
    active = getattr(
        getattr(coordinator, "state", None), "active_alerts_by_circuit", {}
    )
    stored = getattr(getattr(coordinator, "store_data", None), "alerts", ())
    return any(_alert_id_from_alert(alert) == alert_id for alert in stored) or any(
        alert_id in _active_alert_ids_for_circuit(coordinator, circuit_id)
        for circuit_id in active
    )


def _single_active_alert_id_for_circuit(
    circuit_id: str,
    coordinators: Iterable[Any],
) -> str:
    alert_ids = sorted(
        {
            alert_id
            for coordinator in coordinators
            for alert_id in _active_alert_ids_for_circuit(coordinator, circuit_id)
        }
    )
    if len(alert_ids) == 1:
        return alert_ids[0]
    if alert_ids:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="multiple_active_alerts",
            translation_placeholders={"alert_ids": ", ".join(alert_ids)},
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="no_active_alerts",
    )


def _active_alert_ids_for_circuit(coordinator: Any, circuit_id: str) -> set[str]:
    state = getattr(coordinator, "state", None)
    by_circuit = getattr(state, "active_alerts_by_circuit", {})
    alerts = by_circuit.get(circuit_id, ()) if isinstance(by_circuit, Mapping) else ()
    if isinstance(alerts, (str, bytes)):
        return set()
    try:
        iterator = iter(alerts)
    except TypeError:
        return set()
    return {alert_id for alert in iterator if (alert_id := _alert_id_from_alert(alert))}


def _alert_id_from_alert(alert: Any) -> str | None:
    if isinstance(alert, Mapping):
        alert_id = alert.get(ATTR_ALERT_ID)
    else:
        alert_id = getattr(alert, ATTR_ALERT_ID, None)
    if not isinstance(alert_id, str):
        try:
            alert_id = notifications.notification_id_for_alert(alert)
        except AttributeError:
            return None
    normalized = alert_id.strip()
    return normalized or None


def _service_recommendation_id(hass: Any, data: Mapping[str, Any]) -> str:
    recommendation_id = data.get(ATTR_RECOMMENDATION_ID)
    if isinstance(recommendation_id, str):
        recommendation_id = recommendation_id.strip()
    if isinstance(recommendation_id, str) and recommendation_id:
        return recommendation_id

    circuit_id = _service_circuit_id(hass, data)
    target_coordinators = _target_nilm_coordinators(
        hass, circuit_id, data.get(ATTR_ENTRY_ID)
    )
    recommendation_ids = sorted(
        {
            recommendation_id
            for coordinator in target_coordinators
            for recommendation_id in _recommendation_ids_for_circuit(
                coordinator,
                circuit_id,
            )
        },
    )
    if len(recommendation_ids) == 1:
        return recommendation_ids[0]
    if recommendation_ids:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="multiple_recommendations",
            translation_placeholders={
                "recommendation_ids": ", ".join(recommendation_ids),
            },
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="no_recommendations",
    )


def _target_recommendation_coordinators(
    hass: Any,
    recommendation_id: Any,
    entry_id: Any = None,
) -> list[Any]:
    domain_data = getattr(hass, "data", {}).get(DOMAIN, {})
    if not isinstance(domain_data, dict):
        return []
    if not isinstance(recommendation_id, str) or not recommendation_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_recommendation_id",
        )

    if isinstance(entry_id, str) and entry_id:
        coordinator = domain_data.get(entry_id)
        if coordinator is None or not hasattr(coordinator, "async_set_updated_data"):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_found",
                translation_placeholders={"entry_id": str(entry_id)},
            )
        if not _coordinator_has_recommendation(coordinator, recommendation_id):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="recommendation_not_found_for_entry",
                translation_placeholders={
                    "recommendation_id": str(recommendation_id),
                    "entry_id": str(entry_id),
                },
            )
        return [coordinator]

    matches = [
        coordinator
        for coordinator in _loaded_coordinators(hass)
        if _coordinator_has_recommendation(coordinator, recommendation_id)
    ]
    if len(matches) == 1:
        return matches
    if len(matches) > 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="recommendation_multiple_entries",
            translation_placeholders={"recommendation_id": str(recommendation_id)},
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="recommendation_not_found",
        translation_placeholders={"recommendation_id": str(recommendation_id)},
    )


def _target_nilm_signature_coordinators(
    hass: Any,
    circuit_id: Any,
    *signature_ids: Any,
    entry_id: Any = None,
) -> list[Any]:
    if not isinstance(circuit_id, str) or not circuit_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_circuit_id",
        )
    target_coordinators = _target_nilm_coordinators(hass, circuit_id, entry_id)
    required_signature_ids = [
        signature_id
        for signature_id in signature_ids
        if isinstance(signature_id, str) and signature_id
    ]
    if not required_signature_ids:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_signature_id",
        )
    if len(required_signature_ids) > 1 and len(set(required_signature_ids)) != len(
        required_signature_ids
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="duplicate_signature_ids",
        )

    matches = [
        coordinator
        for coordinator in target_coordinators
        if all(
            signature_id in _known_nilm_signature_ids(coordinator, circuit_id)
            for signature_id in required_signature_ids
        )
    ]
    if matches:
        return matches

    missing_signature_id = next(
        (
            signature_id
            for signature_id in required_signature_ids
            if not any(
                signature_id in _known_nilm_signature_ids(coordinator, circuit_id)
                for coordinator in target_coordinators
            )
        ),
        required_signature_ids[0],
    )
    known_signature_ids = sorted(
        {
            known_signature_id
            for coordinator in target_coordinators
            for known_signature_id in _known_nilm_signature_ids(
                coordinator,
                circuit_id,
            )
        }
    )
    translation_key = (
        "signature_not_found"
        if known_signature_ids
        else "signature_not_found_no_known_ids"
    )
    placeholders = {
        "circuit_id": str(circuit_id),
        "signature_id": str(missing_signature_id),
    }
    if known_signature_ids:
        placeholders["known_ids"] = ", ".join(known_signature_ids)
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders=placeholders,
    )


def _target_nilm_interval_coordinators(
    hass: Any,
    circuit_id: Any,
    interval_id: Any,
    *,
    entry_id: Any = None,
) -> list[Any]:
    if not isinstance(circuit_id, str) or not circuit_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_circuit_id",
        )
    if not isinstance(interval_id, str) or not interval_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="missing_interval_id",
        )
    target_coordinators = _target_nilm_coordinators(hass, circuit_id, entry_id)
    matches = [
        coordinator
        for coordinator in target_coordinators
        if interval_id in _known_nilm_interval_ids(coordinator, circuit_id)
    ]
    if matches:
        return matches
    known_interval_ids = sorted(
        {
            known_interval_id
            for coordinator in target_coordinators
            for known_interval_id in _known_nilm_interval_ids(
                coordinator,
                circuit_id,
            )
        }
    )
    if known_interval_ids:
        placeholders = {
            "circuit_id": str(circuit_id),
            "interval_id": str(interval_id),
            "known_ids": ", ".join(known_interval_ids),
        }
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="interval_not_found",
            translation_placeholders=placeholders,
        )
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="interval_not_found_no_known_ids",
        translation_placeholders={
            "circuit_id": str(circuit_id),
            "interval_id": str(interval_id),
        },
    )


def _known_nilm_signature_ids(coordinator: Any, circuit_id: str) -> set[str]:
    signature_ids: set[str] = set()
    store_data = getattr(coordinator, "store_data", None)
    signatures_by_circuit = getattr(store_data, "nilm_signatures", {})
    _collect_signature_ids(signatures_by_circuit, circuit_id, signature_ids)

    state = getattr(coordinator, "state", None)
    unknown_loads_by_circuit = getattr(state, "nilm_unknown_loads_by_circuit", {})
    inventory = (
        unknown_loads_by_circuit.get(circuit_id)
        if isinstance(unknown_loads_by_circuit, Mapping)
        else None
    )
    if isinstance(inventory, Mapping):
        _collect_signature_ids(
            {circuit_id: inventory.get("unknown_loads", ())},
            circuit_id,
            signature_ids,
        )
    return signature_ids


def _known_nilm_interval_ids(coordinator: Any, circuit_id: str) -> set[str]:
    store_data = getattr(coordinator, "store_data", None)
    intervals_by_circuit = getattr(store_data, "nilm_label_intervals_by_circuit", {})
    if not isinstance(intervals_by_circuit, Mapping):
        return set()
    intervals = intervals_by_circuit.get(circuit_id, ())
    if isinstance(intervals, (str, bytes)):
        return set()
    try:
        iterator = iter(intervals)
    except TypeError:
        return set()
    return {
        str(interval.get("interval_id"))
        for interval in iterator
        if isinstance(interval, Mapping) and interval.get("interval_id")
    }


def _collect_signature_ids(
    signatures_by_circuit: Any,
    circuit_id: str,
    signature_ids: set[str],
) -> None:
    if not isinstance(signatures_by_circuit, Mapping):
        return
    signatures = signatures_by_circuit.get(circuit_id, ())
    if isinstance(signatures, (str, bytes)):
        return
    try:
        iterator = iter(signatures)
    except TypeError:
        return
    for signature in iterator:
        if isinstance(signature, Mapping):
            signature_id = signature.get(ATTR_SIGNATURE_ID)
        else:
            signature_id = getattr(signature, ATTR_SIGNATURE_ID, None)
        if signature_id:
            signature_ids.add(str(signature_id))


def _coordinator_has_recommendation(coordinator: Any, recommendation_id: str) -> bool:
    store_data = getattr(coordinator, "store_data", None)
    recommendations = getattr(store_data, "settings_recommendations", {})
    if isinstance(recommendations, Mapping) and recommendation_id in recommendations:
        return True

    state = getattr(coordinator, "state", None)
    by_circuit = getattr(state, "settings_recommendations_by_circuit", {})
    if not isinstance(by_circuit, Mapping):
        return False
    for circuit_recommendations in by_circuit.values():
        if isinstance(circuit_recommendations, (str, bytes)):
            continue
        try:
            iterator = iter(circuit_recommendations)
        except TypeError:
            continue
        for recommendation in iterator:
            if isinstance(recommendation, Mapping):
                current_id = recommendation.get(ATTR_RECOMMENDATION_ID)
            else:
                current_id = getattr(recommendation, ATTR_RECOMMENDATION_ID, None)
            if current_id == recommendation_id:
                return True
    return False


def _recommendation_ids_for_circuit(coordinator: Any, circuit_id: str) -> set[str]:
    recommendation_ids: set[str] = set()
    state = getattr(coordinator, "state", None)
    by_circuit = getattr(state, "settings_recommendations_by_circuit", {})
    if isinstance(by_circuit, Mapping):
        _collect_recommendation_ids(
            by_circuit.get(circuit_id, ()),
            recommendation_ids,
            coordinator=coordinator,
        )

    store_data = getattr(coordinator, "store_data", None)
    stored = getattr(store_data, "settings_recommendations", {})
    if isinstance(stored, Mapping):
        for recommendation_id, recommendation in stored.items():
            if _recommendation_matches_circuit(
                recommendation_id,
                recommendation,
                circuit_id,
            ) and _recommendation_is_pending(coordinator, recommendation):
                recommendation_ids.add(str(recommendation_id))
    return recommendation_ids


def _collect_recommendation_ids(
    recommendations: Any,
    recommendation_ids: set[str],
    *,
    coordinator: Any | None = None,
) -> None:
    for recommendation in _iter_items(recommendations):
        if coordinator is not None and not _recommendation_is_pending(
            coordinator,
            recommendation,
        ):
            continue
        if isinstance(recommendation, Mapping):
            recommendation_id = recommendation.get(ATTR_RECOMMENDATION_ID)
        else:
            recommendation_id = getattr(recommendation, ATTR_RECOMMENDATION_ID, None)
        if isinstance(recommendation_id, str) and recommendation_id.strip():
            recommendation_ids.add(recommendation_id.strip())


def _recommendation_matches_circuit(
    recommendation_id: Any,
    recommendation: Any,
    circuit_id: str,
) -> bool:
    item_circuit_id = (
        recommendation.get(ATTR_CIRCUIT_ID)
        if isinstance(recommendation, Mapping)
        else getattr(recommendation, ATTR_CIRCUIT_ID, None)
    )
    if isinstance(item_circuit_id, str) and item_circuit_id:
        return item_circuit_id == circuit_id
    return isinstance(recommendation_id, str) and recommendation_id.startswith(
        f"{circuit_id}:",
    )


def _recommendation_is_pending(coordinator: Any, recommendation: Any) -> bool:
    status = (
        recommendation.get("status")
        if isinstance(recommendation, Mapping)
        else getattr(recommendation, "status", None)
    )
    if status is None:
        return True
    status_value = getattr(status, "value", status)
    if str(status_value) != "pending":
        return False

    expires_at = (
        recommendation.get("expires_at")
        if isinstance(recommendation, Mapping)
        else getattr(recommendation, "expires_at", None)
    )
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError:
            return True
    if not isinstance(expires_at, datetime):
        return True
    now_fn = getattr(coordinator, "_now_fn", None)
    now = now_fn() if callable(now_fn) else datetime.now(UTC)
    if expires_at.tzinfo is None and now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    return expires_at > now


def _nilm_sensor_label_intervals_from_history(
    rows: Any,
    ground_truth_entity_id: str,
    *,
    start: Any,
    end: Any,
    threshold_w: Any = 0.0,
) -> list[dict[str, str]]:
    return _nilm_reference_intervals_from_history(
        rows,
        ground_truth_entity_id,
        start=start,
        end=end,
        threshold_w=threshold_w,
    )


def _nilm_reference_intervals_from_history(
    rows: Any,
    entity_id: str,
    *,
    start: Any,
    end: Any,
    threshold_w: Any = 0.0,
) -> list[dict[str, str]]:
    start_dt = _service_datetime(start, ATTR_START)
    end_dt = _service_datetime(end, ATTR_END)
    settings = _nilm_reference_settings(
        None, threshold_w=threshold_w, has_power_entity=True
    )
    result = _nilm_reference_extraction_from_history(
        rows, entity_id, start=start_dt, end=end_dt, settings=settings
    )
    return [
        {
            ATTR_START: interval.start.isoformat(),
            ATTR_END: interval.end.isoformat(),
            "validation_start": interval.validation_start.isoformat(),
            "validation_end": interval.validation_end.isoformat(),
        }
        for interval in result.intervals
    ]


def _nilm_reference_assignment(
    coordinator: Any, circuit_id: str, assignment_id: str
) -> Mapping[str, Any] | None:
    if not assignment_id:
        return None
    assignments = getattr(
        getattr(coordinator, "store_data", None),
        "nilm_appliance_assignments_by_circuit",
        {},
    )
    for assignment in assignments.get(circuit_id, ()):
        if (
            isinstance(assignment, Mapping)
            and assignment.get("assignment_id") == assignment_id
        ):
            return assignment
    raise ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key="assignment_not_found",
        translation_placeholders={"assignment_id": str(assignment_id)},
    )


def _nilm_reference_settings(
    assignment: Mapping[str, Any] | None,
    *,
    threshold_w: Any,
    has_power_entity: bool,
) -> NilmReferenceExtractionSettings:
    assignment = assignment or {}
    legacy = _float_or_none(threshold_w)
    if threshold_w is not None and (isinstance(threshold_w, bool) or legacy is None):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_reference_threshold",
            translation_placeholders={"value": str(threshold_w)},
        )
    legacy = (
        legacy
        if legacy is not None
        else _float_or_none(assignment.get(ATTR_REFERENCE_THRESHOLD_W))
    )
    if (
        legacy is None
        and assignment.get(ATTR_REFERENCE_ON_THRESHOLD) is None
        and assignment.get(ATTR_REFERENCE_OFF_THRESHOLD) is None
    ):
        legacy = 0.0
    if threshold_w is not None:
        on = off = legacy
    else:
        on = _float_or_none(assignment.get(ATTR_REFERENCE_ON_THRESHOLD, legacy))
        off = _float_or_none(assignment.get(ATTR_REFERENCE_OFF_THRESHOLD, legacy))
    if on is None and off is None and has_power_entity:
        on = off = 0.0
    try:
        return NilmReferenceExtractionSettings(
            on_threshold=on,
            off_threshold=off,
            on_dwell_seconds=float(
                assignment.get(ATTR_REFERENCE_ON_DWELL_SECONDS, 0.0)
            ),
            off_dwell_seconds=float(
                assignment.get(ATTR_REFERENCE_OFF_DWELL_SECONDS, 0.0)
            ),
            minimum_interval_seconds=float(
                assignment.get(ATTR_REFERENCE_MINIMUM_INTERVAL_SECONDS, 0.0)
            ),
            merge_gap_seconds=float(
                assignment.get(ATTR_REFERENCE_MERGE_GAP_SECONDS, 0.0)
            ),
            maximum_unknown_gap_seconds=float(
                assignment.get(ATTR_REFERENCE_MAXIMUM_UNKNOWN_GAP_SECONDS, 0.0)
            ),
            maximum_power_gap_seconds=_float_or_none(
                assignment.get(ATTR_REFERENCE_MAXIMUM_POWER_GAP_SECONDS)
            ),
        )
    except (TypeError, ValueError) as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_reference_threshold",
            translation_placeholders={"value": str(threshold_w)},
        ) from err


def _nilm_reference_extraction_from_history(
    rows: Any,
    entity_id: str,
    *,
    start: datetime,
    end: datetime,
    settings: NilmReferenceExtractionSettings,
    power_unit: str = "",
) -> Any:
    default_factor = (_manual_power_unit(power_unit) or ("W", 1.0))[1]
    samples: list[tuple[datetime, object]] = []
    for state in _iter_history_states(rows):
        state_entity_id = str(_state_value(state, "entity_id") or "")
        if entity_id and state_entity_id and state_entity_id != entity_id:
            continue
        timestamp = _state_timestamp(state)
        if timestamp is not None:
            raw = _state_value(state, "state")
            numeric = _float_or_none(raw)
            if numeric is not None and not isinstance(raw, bool):
                factor = _history_power_factor(state, default_factor)
                raw = numeric * factor if factor is not None else None
            samples.append((timestamp, raw))
    return extract_reference_intervals(samples, start=start, end=end, settings=settings)


def _nilm_reference_power_samples(
    rows: Any, entity_id: str, *, unit: str
) -> tuple[NilmPowerSample, ...]:
    samples: list[NilmPowerSample] = []
    default_unit = _manual_power_unit(unit)
    for state in _iter_history_states(rows):
        state_entity_id = str(_state_value(state, "entity_id") or "")
        if state_entity_id and state_entity_id != entity_id:
            continue
        timestamp = _state_timestamp(state)
        if timestamp is None:
            continue
        value = _float_or_none(_state_value(state, "state"))
        factor = _history_power_factor(state, default_unit[1] if default_unit else None)
        watts = value * factor if value is not None and factor is not None else None
        samples.append(
            NilmPowerSample(
                timestamp,
                watts,
                entity_id,
                "valid" if watts is not None else "invalid",
            )
        )
    return normalize_power_samples(samples)


def _nilm_reference_evidence(
    interval: Any,
    *,
    settings: NilmReferenceExtractionSettings,
    state_entity_id: str,
    power_entity_id: str,
    metrics: Any,
) -> dict[str, Any]:
    power = metrics
    flags = set(interval.quality_flags)
    if power is not None:
        flags.update(power.quality_flags)
    usable_power = power is not None and "material_negative_power" not in flags
    return {
        "evidence_schema_version": 2,
        "evidence_source": "reference_backend",
        "evidence_generated_at": datetime.now(UTC).isoformat(),
        "source_coverage": interval.state_coverage,
        "power_coverage": power.power_coverage if power is not None else 0.0,
        "evidence_confidence": interval.evidence_confidence,
        "power_confidence": power.power_confidence if power is not None else 0.0,
        "start_transition_eligible": False,
        "stop_transition_eligible": False,
        "plateau_eligible": bool(usable_power and power.median_power_w is not None),
        "energy_complete": bool(usable_power and power.energy_complete),
        "median_power_w": power.median_power_w if usable_power else None,
        "average_power_w": power.average_power_w if usable_power else None,
        "partial_energy_kwh": power.partial_energy_kwh if usable_power else None,
        "measured_energy_kwh": power.measured_energy_kwh if usable_power else None,
        "longest_power_gap_seconds": (
            power.longest_power_gap_seconds if power else None
        ),
        "start_boundary_uncertainty_seconds": (
            interval.start_boundary_uncertainty_seconds
        ),
        "end_boundary_uncertainty_seconds": (interval.end_boundary_uncertainty_seconds),
        "quality_flags": sorted(flags)[:32],
        "ground_truth_entity_id": state_entity_id,
        "reference_power_entity_id": power_entity_id,
        "state_coverage": interval.state_coverage,
        "unknown_duration_seconds": interval.unknown_duration_seconds,
        "merged_gap_count": interval.merged_gap_count,
        "left_censored": interval.left_censored,
        "right_censored": interval.right_censored,
        "resolved_reference_settings": {
            "on_threshold": settings.on_threshold,
            "off_threshold": settings.off_threshold,
            "on_dwell_seconds": settings.on_dwell_seconds,
            "off_dwell_seconds": settings.off_dwell_seconds,
            "minimum_interval_seconds": settings.minimum_interval_seconds,
            "merge_gap_seconds": settings.merge_gap_seconds,
            "maximum_unknown_gap_seconds": settings.maximum_unknown_gap_seconds,
            "maximum_power_gap_seconds": settings.maximum_power_gap_seconds,
        },
    }


def _nilm_reference_interval_id(
    circuit_id: str,
    assignment_id: str,
    entity_id: str,
    start: str,
    end: str,
) -> str:
    seed = f"{circuit_id}|{assignment_id}|{entity_id}|{start}|{end}"
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
    return f"reference-{digest}"


def _nilm_reference_power_metrics(
    rows: Any,
    entity_id: str,
    *,
    start: Any,
    end: Any,
    unit: str,
) -> dict[str, Any]:
    start_dt = _service_datetime(start, ATTR_START)
    end_dt = _service_datetime(end, ATTR_END)
    if _manual_power_unit(unit) is None:
        return {}
    metrics = calculate_reference_power_metrics(
        _nilm_reference_power_samples(rows, entity_id, unit=unit),
        start=start_dt,
        end=end_dt,
    )
    return {
        key: value
        for key, value in {
            "median_power_w": metrics.median_power_w,
            "average_power_w": metrics.average_power_w,
            "partial_energy_kwh": metrics.partial_energy_kwh,
            "measured_energy_kwh": metrics.measured_energy_kwh,
            "power_coverage": metrics.power_coverage,
            "power_confidence": metrics.power_confidence,
            "longest_power_gap_seconds": metrics.longest_power_gap_seconds,
            "energy_complete": metrics.energy_complete,
        }.items()
        if value is not None
    }


def _manual_power_unit(unit: Any) -> tuple[str, float] | None:
    """Canonicalize compatible real-power units without conflating mW and MW."""
    text = str(unit or "").strip()
    if text.casefold() == "w":
        return "W", 1.0
    if text.casefold() == "kw":
        return "kW", 1_000.0
    if text == "MW" or (text.startswith("M") and text[1:].casefold() == "w"):
        return "MW", 1_000_000.0
    if text.casefold() == "mw":
        return "mW", 0.001
    return None


def _history_power_factor(state: Any, fallback: float | None) -> float | None:
    attributes = _state_value(state, "attributes")
    if isinstance(attributes, Mapping) and "unit_of_measurement" in attributes:
        recorded = _manual_power_unit(attributes["unit_of_measurement"])
        return recorded[1] if recorded else None
    return fallback


def _nilm_reference_power_unit(hass: Any, entity_id: str) -> str:
    get_state = getattr(getattr(hass, "states", None), "get", None)
    state = get_state(entity_id) if callable(get_state) else None
    attributes = getattr(state, "attributes", {})
    if not isinstance(attributes, Mapping):
        return ""
    unit = str(attributes.get("unit_of_measurement") or "").strip()
    device_class = str(attributes.get("device_class") or "").strip()
    normalized_unit = _manual_power_unit(unit)
    if normalized_unit is None:
        return ""
    if sensor_metadata_role_conflict(device_class=device_class, unit=unit):
        return ""
    return (
        normalized_unit[0]
        if sensor_role_from_metadata(device_class=device_class, unit=unit)
        is SensorRole.REAL_POWER
        else ""
    )


def _configured_manual_power_sources(
    hass: Any, coordinator: Any, circuit_id: str
) -> tuple[tuple[str, float], ...]:
    """Return only configured real-power legs with a supported power unit."""
    config = next(
        (
            item
            for item in getattr(coordinator, "circuit_configs", ())
            if getattr(item, "circuit_id", None) == circuit_id
        ),
        None,
    )
    sources: list[tuple[str, float]] = []
    for sensor in getattr(config, "sensors", ()):
        if getattr(sensor, "role", None) != SensorRole.REAL_POWER:
            continue
        entity_id = str(getattr(sensor, "entity_id", "") or "").strip()
        unit = str(getattr(sensor, "unit", "") or "").strip()
        if not unit:
            unit = _nilm_reference_power_unit(hass, entity_id)
        normalized_unit = _manual_power_unit(unit)
        if entity_id and normalized_unit is not None:
            sources.append((entity_id, normalized_unit[1]))
    return tuple(sources)


def _manual_interval_draft(
    draft: Mapping[str, Any], evidence: Mapping[str, Any]
) -> dict[str, Any]:
    """Keep manual identity metadata while dropping browser electrical claims."""
    allowed = (
        ATTR_INTERVAL_ID,
        ATTR_START,
        ATTR_END,
        ATTR_LABEL,
        ATTR_MAINS_ENTITY_ID,
        ATTR_GROUND_TRUTH_ENTITY_ID,
        "validation_start",
        "validation_end",
    )
    return {key: draft[key] for key in allowed if key in draft} | {"evidence": evidence}


async def _async_manual_interval_evidence(
    hass: Any,
    coordinator: Any,
    circuit_id: str,
    drafts: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Fetch one bounded union window and derive trusted evidence for each draft."""
    parsed = [
        (
            _service_datetime(draft.get(ATTR_START), ATTR_START),
            _service_datetime(draft.get(ATTR_END), ATTR_END),
        )
        for draft in drafts
    ]
    if any(end <= start for start, end in parsed):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_interval_range",
        )
    sources = _configured_manual_power_sources(hass, coordinator, circuit_id)
    if not parsed:
        return []
    context = timedelta(seconds=DEFAULT_THRESHOLDS.maximum_context_seconds)
    union_start = min(start for start, _ in parsed) - context
    union_end = max(end for _, end in parsed) + context
    samples: list[NilmPowerSample] = []
    source_history_available: dict[str, bool] = {}
    quality_flags: set[str] = set()
    for entity_id, factor in sources:
        rows = await _async_nilm_sensor_history_rows(
            hass, entity_id, union_start, union_end
        )
        states = tuple(_iter_history_states(rows))
        source_history_available[entity_id] = False
        for state in states:
            reported_entity_id = str(_state_value(state, "entity_id") or entity_id)
            if reported_entity_id != entity_id:
                continue
            timestamp = _state_timestamp(state)
            if timestamp is None:
                quality_flags.add("invalid_timestamp")
                continue
            source_history_available[entity_id] = True
            raw = _state_value(state, "state")
            state_text = str(raw or "").strip().lower()
            if state_text in {"unknown", "unavailable"}:
                samples.append(NilmPowerSample(timestamp, None, entity_id, state_text))
                quality_flags.add(state_text)
                continue
            value = _float_or_none(raw)
            recorded_factor = _history_power_factor(state, factor)
            if value is None or recorded_factor is None:
                samples.append(NilmPowerSample(timestamp, None, entity_id, "invalid"))
                quality_flags.add("invalid")
            else:
                samples.append(
                    NilmPowerSample(timestamp, value * recorded_factor, entity_id)
                )
    normalized = normalize_power_samples(samples)
    source_ids = tuple(entity_id for entity_id, _ in sources)
    unavailable = not sources or not all(source_history_available.values())
    return [
        _manual_evidence_mapping(
            normalized,
            start=start,
            end=end,
            source_entity_ids=source_ids,
            extra_flags=quality_flags
            | ({"no_configured_real_power_sources"} if not sources else set())
            | ({"history_unavailable"} if unavailable else set()),
        )
        for start, end in parsed
    ]


def _manual_evidence_mapping(
    samples: Iterable[NilmPowerSample],
    *,
    start: datetime,
    end: datetime,
    source_entity_ids: tuple[str, ...],
    extra_flags: set[str],
) -> dict[str, Any]:
    """Translate pure evidence into the controller's complete schema-2 mapping."""
    if not source_entity_ids or "history_unavailable" in extra_flags:
        result: dict[str, Any] = {
            "start_transition_w": None,
            "stop_transition_w": None,
            "median_power_w": None,
            "average_power_w": None,
            "measured_energy_kwh": None,
            "partial_energy_kwh": None,
            "source_coverage": 0.0,
            "power_coverage": 0.0,
            "maximum_source_skew_seconds": None,
            "longest_power_gap_seconds": (end - start).total_seconds(),
            "start_boundary_uncertainty_seconds": None,
            "end_boundary_uncertainty_seconds": None,
            "start_transition_eligible": False,
            "stop_transition_eligible": False,
            "plateau_eligible": False,
            "energy_complete": False,
            "evidence_confidence": 0.0,
            "power_confidence": 0.0,
        }
    else:
        derived = derive_manual_interval_evidence(
            samples, start=start, end=end, source_entity_ids=source_entity_ids
        )
        start_transition_w = derived.start_transition_w
        stop_transition_w = derived.stop_transition_w

        def usable_measurement(value: float | None) -> float | None:
            # Keep the labelled interval and boundary evidence even when the
            # baseline exceeds the load. Only numerical noise can round to zero.
            if value is None or "material_negative_net_power" in derived.quality_flags:
                return None
            return max(value, 0.0)

        result = {
            "start_transition_w": (
                start_transition_w
                if start_transition_w is not None and start_transition_w > 0.0
                else None
            ),
            "stop_transition_w": (
                stop_transition_w
                if stop_transition_w is not None and stop_transition_w < 0.0
                else None
            ),
            "median_power_w": usable_measurement(derived.net_plateau_power_w),
            "average_power_w": usable_measurement(derived.average_power_w),
            "measured_energy_kwh": usable_measurement(derived.measured_energy_kwh),
            "partial_energy_kwh": usable_measurement(derived.partial_energy_kwh),
            "source_coverage": derived.source_coverage,
            "power_coverage": derived.power_coverage,
            "maximum_source_skew_seconds": derived.maximum_source_skew_seconds,
            "longest_power_gap_seconds": derived.longest_power_gap_seconds,
            "start_boundary_uncertainty_seconds": (
                derived.start_boundary_uncertainty_seconds
            ),
            "end_boundary_uncertainty_seconds": (
                derived.end_boundary_uncertainty_seconds
            ),
            "start_transition_eligible": derived.start_transition_eligible,
            "stop_transition_eligible": derived.stop_transition_eligible,
            "plateau_eligible": derived.plateau_eligible,
            "energy_complete": derived.energy_complete,
            "evidence_confidence": derived.evidence_confidence,
            "power_confidence": derived.power_confidence,
        }
        extra_flags |= set(derived.quality_flags)
    return {
        "evidence_schema_version": 2,
        "evidence_source": "manual_backend",
        "evidence_generated_at": datetime.now(UTC).isoformat(),
        **result,
        "quality_flags": sorted(extra_flags),
    }


async def _async_nilm_sensor_history_rows(
    hass: Any,
    entity_id: str,
    start: datetime,
    end: datetime,
    *,
    include_start_time_state: bool = False,
) -> Any:
    history_helper = _history_get_significant_states()
    recorder = _recorder_get_instance(hass)
    if history_helper is None or recorder is None:
        return []
    # Numeric history can cross a change in the sensor's reporting unit.
    omit_attributes = not entity_id.startswith("sensor.")
    job = partial(
        history_helper,
        hass,
        start,
        end_time=end,
        entity_ids=[entity_id],
        minimal_response=omit_attributes,
        no_attributes=omit_attributes,
        include_start_time_state=include_start_time_state,
    )
    try:
        rows = recorder.async_add_executor_job(job)
        if inspect.isawaitable(rows):
            rows = await rows
        return rows
    except Exception:
        return []


def _history_get_significant_states() -> Any:
    from homeassistant.components.recorder.history import get_significant_states

    return get_significant_states


def _recorder_get_instance(hass: Any) -> Any:
    from homeassistant.components.recorder import get_instance

    try:
        return get_instance(hass)
    except Exception:
        return None


def _iter_history_states(rows: Any) -> Iterable[Any]:
    if isinstance(rows, Mapping):
        rows = rows.values()
    for series in _iter_items(rows):
        yield from _iter_items(series)


def _state_value(state: Any, key: str) -> Any:
    if isinstance(state, Mapping):
        return state.get(key)
    return getattr(state, key, None)


def _state_timestamp(state: Any) -> datetime | None:
    for key in ("last_changed", "last_updated"):
        value = _state_value(state, key)
        if value is None:
            continue
        try:
            return _service_datetime(value, key)
        except HomeAssistantError:
            continue
    return None


def _float_or_none(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _service_datetime(value: Any, field_name: str) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_datetime",
            translation_placeholders={"field": str(field_name)},
        ) from err
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _iter_items(value: Any) -> Iterable[Any]:
    if value is None:
        return ()
    if isinstance(value, Mapping):
        return value.values()
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        return value
    return (value,)


async def _call_if_present(
    target: Any,
    method_name: str,
    *args: Any,
    **kwargs: Any,
) -> Any:
    method = getattr(target, method_name, None)
    if method is None:
        return None
    result = method(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result
