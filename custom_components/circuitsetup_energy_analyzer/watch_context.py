"""Explicit optional appliance context; absent or untrusted readings stay neutral."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from math import degrees, isfinite
from typing import Any

from .const import CONF_LINKED_FLOW_SENSOR_ENTITIES, CONF_LINKED_THERMOSTAT_ENTITIES
from .context_sources import strings_from_any
from .models import ApplianceProfile, CircuitConfig, CircuitMode
from .normalize import STALE_AFTER
from .profiles import HVAC_THERMOSTAT_PROFILES, WATER_PUMP_PROFILES

WATCH_CONTEXT_FIELDS = {
    "watch_temperature_entity": "temperature_c",
    "watch_door_entity": "door_open",
    "watch_pressure_entity": "pressure_kpa",
    "watch_volume_entity": "volume_l",
    "watch_humidity_entity": "humidity_pct",
    "watch_cycle_complete_entity": "cycle_complete",
}


WATCH_ELECTRICAL_FIELDS = {
    "watch_peak_current_entity": "peak",
    "watch_phase_angle_entity": "phase_deg",
    "watch_harmonic_power_entity": "harmonic_w",
}

WATCH_SENSOR_FIELDS = (
    *WATCH_CONTEXT_FIELDS,
    *WATCH_ELECTRICAL_FIELDS,
    "watch_status_entity",
    "watch_charging_power_entity",
)

WATCH_STATE_FIELDS = ("watch_running_states", "watch_idle_states")
WATCH_SETTINGS = (
    *WATCH_SENSOR_FIELDS,
    *WATCH_STATE_FIELDS,
    "watch_learning_enabled",
    "watch_pressure_recovery_kpa",
)
WATCH_STATUS_PROFILES = (
    HVAC_THERMOSTAT_PROFILES
    | WATER_PUMP_PROFILES
    | {
        ApplianceProfile.DRYER,
        ApplianceProfile.EV_CHARGER,
        ApplianceProfile.DISHWASHER,
        ApplianceProfile.WASHER,
    }
)

_SWITCH_DOMAINS = {"binary_sensor", "input_boolean", "input_select", "switch"}
_RUNNING = {
    "on",
    "running",
    "drying",
    "cooling",
    "charging",
    "washing",
    "rinsing",
    "spinning",
    "draining",
    "prewash",
    "heating",
    "in_progress",
    "working",
}
_IDLE = {
    "off",
    "idle",
    "power_off",
    "end",
    "done",
    "ready",
    "complete",
    "disconnected",
    "waiting_for_car_demand",
    "pause",
    "paused",
}


STATUS_OPTIONS = _RUNNING | _IDLE


def status_value(text: str) -> str:
    """Compare raw HA states, including codes, independently of display labels."""
    return text.strip().casefold().replace(" ", "_")


def watch_domains(field: str) -> tuple[str, ...]:
    if field == "watch_status_entity":
        return ("sensor", *sorted(_SWITCH_DOMAINS))
    if field in {"watch_door_entity", "watch_cycle_complete_entity"}:
        return ("binary_sensor",)
    return ("sensor",)


def watch_context_entities(settings: Mapping[str, Any]) -> tuple[str, ...]:
    """Return only explicitly mapped entity IDs, including linked pump flow."""
    entities = [
        settings[key]
        for key in WATCH_SENSOR_FIELDS
        if isinstance(settings.get(key), str) and settings[key]
    ]
    entities.extend(strings_from_any(settings.get(CONF_LINKED_FLOW_SENSOR_ENTITIES)))
    entities.extend(strings_from_any(settings.get(CONF_LINKED_THERMOSTAT_ENTITIES)))
    return tuple(dict.fromkeys(entities))


def fresh_state(
    hass: Any, entity: str, now: datetime, *, equipment_status: bool = False
) -> Any:
    state = hass.states.get(entity)
    attrs = getattr(state, "attributes", {})
    if (
        not isinstance(attrs, Mapping)
        or attrs.get("restored")
        or getattr(state, "state", None)
        in {
            None,
            "",
            "unknown",
            "unavailable",
        }
    ):
        return None
    stamp = getattr(state, "last_reported", None) or getattr(
        state, "last_updated", None
    )
    if not isinstance(stamp, datetime):
        return None
    try:
        # Change-only entities may legitimately stay on for an entire cycle.
        # Keep the age limit for measurements, even if they report a steady value.
        discrete = equipment_status and (
            entity.partition(".")[0] in _SWITCH_DOMAINS
            or attrs.get("device_class") == "enum"
            or bool(attrs.get("options"))
        )
        updated = getattr(state, "last_updated", None) or stamp
        if not updated <= stamp <= now or (not discrete and now - stamp > STALE_AFTER):
            return None
    except TypeError:
        return None
    return state


def _number(state: Any) -> float | None:
    try:
        value = float(getattr(state, "state", None))
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) else None


def _value(state: Any, key: str, value: float | None = None) -> float | None:
    if key in {"door_open", "cycle_complete"}:
        return {"on": 1.0, "off": 0.0}.get(str(getattr(state, "state", "")).lower())
    if value is None:
        value = _number(state)
    if value is None:
        return None
    unit = (
        str(getattr(state, "attributes", {}).get("unit_of_measurement", ""))
        .lower()
        .replace(" ", "")
        .replace("³", "3")
    )
    if key == "temperature_c":
        if unit in {"°c", "c", "celsius"}:
            return value if value >= -273.15 else None
        if unit in {"°f", "f", "fahrenheit"}:
            value = (value - 32) * 5 / 9
        elif unit in {"k", "kelvin"}:
            value -= 273.15
        else:
            return None
        return value if value >= -273.15 else None
    factors = {
        "pressure_kpa": {
            "kpa": 1,
            "mpa": 1000,
            "pa": 0.001,
            "hpa": 0.1,
            "mbar": 0.1,
            "bar": 100,
            "psi": 6.894757293,
            "inhg": 3.386389,
            "mmhg": 0.133322,
        },
        "volume_l": {
            "l": 1,
            "ml": 0.001,
            "m3": 1000,
            "gal": 3.785411784,
            "ft3": 28.316846592,
        },
        "flow_lpm": {
            "l/min": 1,
            "lpm": 1,
            "l/s": 60,
            "l/h": 1 / 60,
            "lph": 1 / 60,
            "m3/h": 1000 / 60,
            "m3/min": 1000,
            "m3/s": 60000,
            "gal/min": 3.785411784,
            "gpm": 3.785411784,
            "gal/h": 3.785411784 / 60,
            "gph": 3.785411784 / 60,
            "ft3/min": 28.316846592,
        },
        "humidity_pct": {"%": 1},
    }
    factor = factors[key].get(unit)
    if factor is None or value < 0 or (key == "humidity_pct" and value > 100):
        return None
    converted = value * factor
    return converted if isfinite(converted) else None


def flow_measurement(state: Any) -> tuple[bool | None, float | None, float | None]:
    """Return activity, original value and L/min for a single water flow source."""
    value = _number(state)
    if value is None:
        raw = str(getattr(state, "state", "")).strip().lower()
        if raw in {"on", "true", "wet", "detected"}:
            return True, None, None
        if raw in {"off", "false", "dry", "clear"}:
            return False, None, None
        return None, None, None
    attrs = getattr(state, "attributes", {})
    if value < 0 or not isinstance(attrs, Mapping):
        return None, None, None
    # Unitless sensors can indicate flow. A cumulative volume cannot.
    rate = _value(state, "flow_lpm", value)
    if rate is None and attrs.get("unit_of_measurement"):
        return None, None, None
    return value > 0, value, rate


def combined_flow(states: Iterable[bool | None]) -> bool | None:
    """A dry reading requires every selected line to report no flow."""
    values = set(states)
    if True in values:
        return True
    return False if values == {False} else None


def flow_readings(
    hass: Any, entities: tuple[str, ...], now: datetime
) -> tuple[bool | None, dict[str, dict], float | None]:
    """Combine independent flow indications without adding overlapping meters."""
    readings = {}
    rate = None
    for entity in dict.fromkeys(entities):
        state = fresh_state(hass, entity, now)
        unit = getattr(state, "attributes", {}).get("unit_of_measurement")
        active, value, rate = flow_measurement(state)
        readings[entity] = {"active": active, "value": value, "unit": unit}
    flow = combined_flow(r["active"] for r in readings.values())
    return flow, readings, rate if len(readings) == 1 else None


def read_watch_context(
    hass: Any, settings: Mapping[str, Any], now: datetime
) -> dict[str, float]:
    """Read fresh explicit mappings in canonical units without guessing sources."""
    result = {}
    for field, key in WATCH_CONTEXT_FIELDS.items():
        entity = settings.get(field)
        if not isinstance(entity, str) or not entity:
            continue
        if (value := _value(fresh_state(hass, entity, now), key)) is not None:
            result[key] = value
    flow = strings_from_any(settings.get(CONF_LINKED_FLOW_SENSOR_ENTITIES))
    if flow:
        active, _, rate = flow_readings(hass, flow, now)
        if rate is not None:
            result["flow_lpm"] = rate
        elif active is not None:
            result["flow_active"] = float(active)
    return result


def _independent_state(
    hass: Any,
    settings: Mapping[str, Any],
    key: str,
    now: datetime,
    config: CircuitConfig,
) -> Any:
    entity = settings.get(key)
    if (
        not isinstance(entity, str)
        or not entity
        or any(ref.entity_id == entity for ref in config.sensors)
    ):
        return None
    return fresh_state(hass, entity, now, equipment_status=key == "watch_status_entity")


def equipment_running(
    hass: Any, settings: Mapping[str, Any], now: datetime, config: CircuitConfig
) -> bool | None:
    """One optional independent status mapping for every supported appliance."""
    if not settings.get("watch_learning_enabled", True):
        return None
    state = _independent_state(hass, settings, "watch_status_entity", now, config)
    if state is None:
        return None
    value = status_value(str(state.state))
    if value in {"unknown", "unavailable", ""}:
        return None
    running, idle = (strings_from_any(settings.get(key)) for key in WATCH_STATE_FIELDS)
    if value in running or value in idle:
        return value in running if not (value in running and value in idle) else None
    if value in (running or _RUNNING):
        return True
    if value in (idle or _IDLE):
        return False
    return None


def _thermostat_running(
    hass: Any, settings: Mapping[str, Any], now: datetime, config: CircuitConfig
) -> bool | None:
    actions = set()
    for entity in strings_from_any(settings.get(CONF_LINKED_THERMOSTAT_ENTITIES)):
        raw = fresh_state(hass, entity, now)
        if raw is None:
            return None
        actions.add(raw.attributes.get("hvac_action"))
    if not actions or not actions <= {"idle", "off", "fan", "heating", "cooling"}:
        return None
    profile = config.appliance_profile
    if profile is ApplianceProfile.HVAC_COMPRESSOR:
        return "cooling" in actions
    if config.mode is CircuitMode.MIXED or profile is ApplianceProfile.ELECTRIC_HEAT:
        return "heating" in actions
    return bool(actions & {"heating", "cooling"}) or (
        profile is ApplianceProfile.HVAC_BLOWER and "fan" in actions
    )


def activity_context(
    hass: Any, settings: Mapping[str, Any], now: datetime, config: CircuitConfig
) -> dict[str, float]:
    """Label training samples only. Unknown and conflicting observations abstain."""
    profile = config.appliance_profile
    if profile not in WATCH_STATUS_PROFILES or not settings.get(
        "watch_learning_enabled", True
    ):
        return {}
    votes = {equipment_running(hass, settings, now, config)}
    if profile in HVAC_THERMOSTAT_PROFILES:
        votes.add(_thermostat_running(hass, settings, now, config))
    elif profile is ApplianceProfile.EV_CHARGER:
        raw = _independent_state(
            hass, settings, "watch_charging_power_entity", now, config
        )
        if raw is not None:
            unit = str(raw.attributes.get("unit_of_measurement", "")).strip().lower()
            power = _number(raw)
            if unit in {"w", "kw"} and power is not None and power >= 0:
                votes.add(power > 0)
    votes.discard(None)
    return {"activity": float(votes.pop())} if len(votes) == 1 else {}


def read_watch_electrical(
    hass: Any, settings: Mapping[str, Any], stamp: datetime
) -> dict[str, float]:
    """Read opt-in electrical context aligned to watts without summing power."""
    result = {}
    for field, key in WATCH_ELECTRICAL_FIELDS.items():
        entity = settings.get(field)
        if not isinstance(entity, str) or not entity:
            continue
        state = hass.states.get(entity)
        updated = getattr(state, "last_updated", None)
        if not isinstance(updated, datetime):
            continue
        try:
            if abs((updated - stamp).total_seconds()) > 2:
                continue
            value = float(state.state)
        except (TypeError, ValueError, AttributeError):
            continue
        if not isfinite(value):
            continue
        unit = (
            str(getattr(state, "attributes", {}).get("unit_of_measurement", ""))
            .lower()
            .strip()
        )
        if key == "peak":
            factor = {"a": 1, "ma": 0.001}.get(unit)
            if factor is None:
                continue
            value = abs(value) * factor
        elif key == "harmonic_w":
            factor = {"W": 1, "kW": 1000, "mW": 0.001, "MW": 1000000}.get(
                str(state.attributes.get("unit_of_measurement", "")).strip()
            )
            if factor is None:
                continue
            value *= factor
        elif unit in {"rad", "radian", "radians"}:
            value = degrees(value)
        elif unit not in {"°", "deg", "degree", "degrees"}:
            continue
        if isfinite(value):
            result[key] = value
    return result
