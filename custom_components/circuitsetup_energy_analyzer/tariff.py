"""Shared global tariff-setting accessors."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

GLOBAL_COST_SETTINGS_KEY = "__global__"


def global_cost_settings(coordinator: Any) -> Mapping[str, Any]:
    """Return the analyzer-wide tariff settings."""
    store_data = getattr(coordinator, "store_data", None)
    settings_by_circuit = getattr(store_data, "cost_settings_by_circuit", {})
    if not isinstance(settings_by_circuit, Mapping):
        return {}
    settings = settings_by_circuit.get(GLOBAL_COST_SETTINGS_KEY, {})
    return settings if isinstance(settings, Mapping) else {}


def configured_tou_weekdays(settings: Mapping[str, Any]) -> tuple[int, ...]:
    """Resolve legacy unrestricted schedules and an explicit empty selection."""
    value = settings.get("tou_weekdays")
    if isinstance(value, (list, tuple, set)) and not value:
        return ()
    values = value.split(",") if isinstance(value, str) else value
    if not isinstance(values, (list, tuple, set)):
        return tuple(range(7))
    weekdays = {str(day).strip() for day in values}
    return tuple(day for day in range(7) if str(day) in weekdays) or tuple(range(7))


def configured_electricity_rate(cost_settings_by_circuit: Any) -> float:
    """Return the persisted analyzer-wide fallback electricity rate."""
    if not isinstance(cost_settings_by_circuit, Mapping):
        return 0.0
    settings = cost_settings_by_circuit.get(GLOBAL_COST_SETTINGS_KEY, {})
    if not isinstance(settings, Mapping):
        return 0.0
    return _positive_rate(settings.get("default_rate_per_kwh"))


def _positive_rate(value: Any) -> float:
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return 0.0
    return rate if rate > 0.0 else 0.0
