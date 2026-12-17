"""Explicit optional appliance context; absent or untrusted readings stay neutral."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from math import degrees, isfinite
from typing import Any

from .const import CONF_LINKED_FLOW_SENSOR_ENTITIES, CONF_LINKED_THERMOSTAT_ENTITIES
from .context_sources import strings_from_any
from .models import ApplianceProfile, CircuitConfig, CircuitMode
from .normalize import STALE_AFTER
from .profiles import HVAC_THERMOSTAT_PROFILES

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

WATCH_STATUS_PROFILES = {
    ApplianceProfile.DRYER,
    ApplianceProfile.EV_CHARGER,
    ApplianceProfile.DISHWASHER,
    ApplianceProfile.WASHER,
}


def watch_domains(field: str) -> tuple[str, ...]:
    if field == "watch_status_entity":
        return ("sensor", "binary_sensor")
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


def fresh_state(hass: Any, entity: str, now: datetime) -> Any:
    state = hass.states.get(entity)
    stamp = getattr(state, "last_reported", None) or getattr(
        state, "last_updated", None
    )
    if not isinstance(stamp, datetime):
        return None
    try:
        if not timedelta(0) <= now - stamp <= STALE_AFTER:
            return None
    except TypeError:
        return None
    return state


def _value(state: Any, key: str) -> float | None:
    raw = str(getattr(state, "state", "")).lower()
    if key in {"door_open", "cycle_complete"}:
        return {"on": 1.0, "off": 0.0}.get(raw)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not isfinite(value):
        return None
    unit = (
        str(getattr(state, "attributes", {}).get("unit_of_measurement", ""))
        .lower()
        .strip()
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
            "pa": 0.001,
            "hpa": 0.1,
            "mbar": 0.1,
            "bar": 100,
            "psi": 6.894757293,
        },
        "volume_l": {
            "l": 1,
            "ml": 0.001,
            "m³": 1000,
            "m3": 1000,
            "gal": 3.785411784,
            "ft³": 28.316846592,
        },
        "flow_lpm": {
            "l/min": 1,
            "l/s": 60,
            "l/h": 1 / 60,
            "m³/h": 1000 / 60,
            "m3/h": 1000 / 60,
            "gal/min": 3.785411784,
        },
        "humidity_pct": {"%": 1},
    }
    factor = factors[key].get(unit)
    if factor is None or value < 0 or (key == "humidity_pct" and value > 100):
        return None
    return value * factor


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
    # Several meters may describe the same pipe. Require one explicit flow source.
    flow = strings_from_any(settings.get(CONF_LINKED_FLOW_SENSOR_ENTITIES))
    if len(flow) == 1:
        state = fresh_state(hass, flow[0], now)
        if flow[0].startswith("binary_sensor."):
            if state is not None and state.state in {"on", "off"}:
                result["flow_active"] = float(state.state == "on")
        elif (value := _value(state, "flow_lpm")) is not None:
            result["flow_lpm"] = value
    return result


def activity_context(
    hass: Any, settings: Mapping[str, Any], now: datetime, config: CircuitConfig
) -> dict[str, float]:
    """Label training samples only. Unknown and conflicting observations abstain."""
    profile = config.appliance_profile
    if profile in HVAC_THERMOSTAT_PROFILES:
        actions = set()
        for entity in strings_from_any(settings.get(CONF_LINKED_THERMOSTAT_ENTITIES)):
            raw = fresh_state(hass, entity, now)
            if raw is None or raw.state in {"unknown", "unavailable"}:
                return {}
            actions.add(raw.attributes.get("hvac_action"))
        if not actions or not actions <= {"idle", "off", "fan", "heating", "cooling"}:
            return {}
        active = {"heating", "cooling"}
        if profile is ApplianceProfile.HVAC_COMPRESSOR:
            active = {"cooling"}
        elif (
            config.mode is CircuitMode.MIXED
            or profile is ApplianceProfile.ELECTRIC_HEAT
        ):
            active = {"heating"}
        elif profile is ApplianceProfile.HVAC_BLOWER:
            active.add("fan")
        return {"activity": float(bool(actions & active))}
    if profile not in WATCH_STATUS_PROFILES:
        return {}
    votes = set()
    for key in ("watch_status_entity", "watch_charging_power_entity"):
        entity = settings.get(key)
        if (
            not isinstance(entity, str)
            or not entity
            or any(ref.entity_id == entity for ref in config.sensors)
        ):
            continue
        raw = fresh_state(hass, entity, now)
        if raw is None:
            continue
        value = str(raw.state).strip().lower().replace(" ", "_")
        if key == "watch_charging_power_entity":
            if profile is not ApplianceProfile.EV_CHARGER:
                continue
            unit = str(raw.attributes.get("unit_of_measurement", "")).lower()
            try:
                power = float(value)
            except ValueError:
                continue
            if unit in {"w", "kw"} and isfinite(power) and power >= 0:
                votes.add(power > 0)
        elif value in {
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
        }:
            votes.add(True)
        elif value in {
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
        }:
            votes.add(False)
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
