"""Admin-only discovery and per-meter notification defaults for the library."""

from collections import Counter
from datetime import UTC, datetime
from hashlib import sha256

from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .alert_links import appliance_detail_path
from .automation_blueprints import bundled_blueprint
from .automation_library import DESCRIPTIONS, TITLES, fields_for
from .const import (
    CONF_LINKED_LEAK_CONTACTS,
    CONF_RAIN_SENSOR_ENTITY,
    DOMAIN,
)
from .context_sources import (
    configured_context_entity,
    flow_entities_for_settings,
    strings_from_any,
)
from .models import SensorRole

_PROFILES = {
    "sump_pump": "sump_pump",
    "well_pump": "pressure_pump",
    "water_pump": "pressure_pump",
    "washer": "finished",
    "dryer": "finished",
    "dishwasher": "finished",
    "refrigerator": "refrigeration",
    "freezer": "refrigeration",
    "heat_pump": "hvac",
    "mini_split": "hvac",
    "hvac": "hvac",
    "hvac_compressor": "hvac",
    "hvac_blower": "hvac",
    "water_heater": "water_heater",
    "ev_charger": "ev_charging",
    "mains_nilm": "power_quality",
}


def _single(items):
    return items[0] if len(items) == 1 else ""


def _running_helpers(circuit):
    """Standalone running helpers often have no device registry link."""
    return {
        f"binary_sensor.{slugify(value)}_running"
        for value in (circuit.circuit_id, circuit.name)
        if value
    }


def _running_signal(states, entity_id):
    """Only offer signals that the automation's running detector can read."""
    state = states.get(entity_id)
    if state is None:
        return False
    if entity_id.startswith("binary_sensor."):
        return state.attributes.get("device_class") in {None, "running"}
    return entity_id.startswith("sensor.") and (
        state.state in {"on", "off"}
        or isinstance(state.attributes.get("is_running"), bool)
    )


def _activity_options(meter, circuit, helper_counts, status, summary):
    """Offer confirmed status mappings and unambiguous helpers, never raw loads."""
    candidates = {key for key in _running_helpers(circuit) if helper_counts[key] == 1}
    for row in meter.associations.rows(circuit.circuit_id):
        if row.get("saved_only"):
            continue
        if row["decision"] == "confirm" and row["relationship"] == "sustained":
            candidates.add(row["entity_id"])
        elif row["decision"] == "ignore":
            candidates.discard(row["entity_id"])
    if status:
        candidates.add(status)
    options = {key for key in candidates if _running_signal(meter.hass.states, key)}
    if summary:
        options.add(summary)
    return sorted(options)


def circuit_choices(meters, selected, registry):
    """Resolve renamed entities by unique ID and preserve entry identity."""
    meter = meters[selected]
    states = meter.hass.states
    # A matching name alone is ambiguous if another meter has the same circuit.
    helper_counts = Counter(
        entity_id
        for owner in meters.values()
        for config in owner.circuit_configs
        for entity_id in _running_helpers(config)
    )
    result = []
    for circuit in meter.circuit_configs:
        cid = circuit.circuit_id
        prefix = f"{meter.entry_id}_{cid}_"
        settings = meter.settings_controller.advanced_settings_for_circuit(cid)
        sources = {
            "link": appliance_detail_path(meter.entry_id, circuit_id=cid),
            "pressure": settings.get("watch_pressure_entity") or "",
            "leak": _single(strings_from_any(settings.get(CONF_LINKED_LEAK_CONTACTS))),
            "rain": configured_context_entity(
                meter.entry_data, meter.options, CONF_RAIN_SENSOR_ENTITY
            ),
            "flow": _single(
                flow_entities_for_settings(meter.entry_data, meter.options, settings)
            ),
        }
        for key, name in (
            ("health", "health_summary"),
            ("activity", "activity_summary"),
            ("energy", "energy_summary"),
            ("mismatch", "water_flow_mismatch"),
            ("rain", "rain_pump_correlation"),
        ):
            domain = "binary_sensor" if key == "mismatch" else "sensor"
            if not sources.get(key):
                sources[key] = (
                    registry.async_get_entity_id(domain, DOMAIN, prefix + name) or ""
                )
        for key, role in (
            ("watts", SensorRole.REAL_POWER),
            ("current", SensorRole.CURRENT),
            ("factor", SensorRole.POWER_FACTOR),
            ("voltage", SensorRole.VOLTAGE),
        ):
            ids = [
                sensor.entity_id for sensor in circuit.sensors if sensor.role == role
            ]
            if role == SensorRole.VOLTAGE and len(ids) == 2:
                sources[key], sources["second_leg"] = ids
            else:
                sources[key] = _single(ids)
        if sources["activity"] and states.get(sources["activity"]) is None:
            sources["activity"] = ""
        identity = sha256(f"{meter.entry_id}\0{cid}".encode()).hexdigest()[:20]
        result.append(
            {
                "circuit_id": cid,
                "name": circuit.name,
                "sources": sources,
                "activity_options": _activity_options(
                    meter,
                    circuit,
                    helper_counts,
                    settings.get("watch_status_entity"),
                    sources["activity"],
                ),
                "kind": _PROFILES.get(circuit.appliance_profile, "left_on"),
                "id_prefix": f"csea_{identity}_",
            }
        )
    return result


def _catalog():
    return {
        key: {
            "title": title,
            "description": DESCRIPTIONS[key],
            "fields": fields_for(key),
            "blueprint": bundled_blueprint(key),
        }
        for key, title in TITLES.items()
    }


def _phones(hass):
    return sorted(
        key
        for key in hass.services.async_services().get("notify", {})
        if key.startswith("mobile_app_")
    )


async def library_payload(hass, meters, selected):
    meter = meters[selected]
    return {
        "meters": [
            {
                "entry_id": key,
                "name": getattr(hass.config_entries.async_get_entry(key), "title", None)
                or key,
            }
            for key in meters
        ],
        "entry_id": selected,
        "circuits": circuit_choices(meters, selected, er.async_get(hass)),
        "catalog": await hass.async_add_executor_job(_catalog),
        "phones": _phones(hass),
        "defaults": meter.store_data.automation_defaults,
    }


async def save_defaults(hass, meter, data):
    """Changing a preset never modifies existing automations."""
    if data.get("previous") != meter.store_data.automation_defaults:
        return "stale"
    values = {}
    for key, allowed in (
        ("recipients", _phones(hass)),
        ("targets", hass.states.async_entity_ids("notify")),
    ):
        items = data.get(key)
        if not isinstance(items, list) or any(
            not isinstance(item, str) or item not in allowed for item in items
        ):
            return "invalid"
        values[key] = list(dict.fromkeys(items))
    meter.store_data.automation_defaults = values
    meter.store_persistence.mark_dirty()
    await meter.store_persistence.async_save_if_dirty(datetime.now(UTC))
    return "ok"
