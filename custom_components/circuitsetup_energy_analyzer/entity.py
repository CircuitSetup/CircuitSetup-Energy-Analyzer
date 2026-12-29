from __future__ import annotations

import inspect
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .appliance_metadata import existing_area_names_for_hass, suggested_area_for_profile
from .const import (
    CONF_CIRCUITS,
    CONF_ENTITY_DETAIL_LEVEL,
    CONF_UTILITY_COMPARISON_SETTINGS,
    DEFAULT_ENTITY_DETAIL_LEVEL,
    DOMAIN,
    ENTITY_DETAIL_EXPERT,
    ENTITY_DETAIL_SIMPLE,
    ENTITY_DETAIL_STANDARD,
)
from .models import ApplianceProfile, CircuitMode, SensorRole


class EntityTier(StrEnum):
    """Default Home Assistant entity exposure tier."""

    SUMMARY = "summary"
    FEATURE = "feature"
    DIAGNOSTIC = "diagnostic"


ENTITY_DETAIL_LEVELS = (
    ENTITY_DETAIL_SIMPLE,
    ENTITY_DETAIL_STANDARD,
    ENTITY_DETAIL_EXPERT,
)


def normalize_entity_detail_level(value: Any) -> str:
    """Return a supported entity detail level."""
    normalized = str(value or "").strip().lower()
    if normalized in ENTITY_DETAIL_LEVELS:
        return normalized
    return DEFAULT_ENTITY_DETAIL_LEVEL


def entity_detail_level_for_coordinator(coordinator: Any) -> str:
    """Return the active entity detail level from coordinator options/data."""
    for field_name in ("options", "entry_data"):
        container = getattr(coordinator, field_name, {})
        if isinstance(container, Mapping) and container.get(CONF_ENTITY_DETAIL_LEVEL):
            return normalize_entity_detail_level(container[CONF_ENTITY_DETAIL_LEVEL])
    return DEFAULT_ENTITY_DETAIL_LEVEL


def entity_enabled_default_for_tier(
    tier: EntityTier,
    detail_level: Any = DEFAULT_ENTITY_DETAIL_LEVEL,
) -> bool:
    """Return whether a tier should be enabled by default for a detail level."""
    level = normalize_entity_detail_level(detail_level)
    if tier is EntityTier.SUMMARY:
        return True
    if tier is EntityTier.FEATURE:
        return level in {ENTITY_DETAIL_STANDARD, ENTITY_DETAIL_EXPERT}
    return level == ENTITY_DETAIL_EXPERT


async def async_call_or_raise(
    target: Any,
    method_name: str,
    *args: Any,
) -> None:
    """Call a coordinator action or raise the shared Home Assistant error."""
    method = getattr(target, method_name, None)
    if not callable(method):
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="action_unavailable",
        )
    result = method(*args)
    if inspect.isawaitable(result):
        await result


@dataclass(frozen=True, slots=True)
class CircuitInfo:
    """Normalized configured circuit identity used by platform entities."""

    circuit_id: str
    name: str
    appliance_profile: str | None = None
    sensors: tuple[Any, ...] = ()


def circuit_info_from_config(circuit: Any) -> CircuitInfo | None:
    """Return circuit id/name from a dataclass-like or mapping config object."""
    if isinstance(circuit, dict):
        circuit_id = circuit.get("circuit_id") or circuit.get("id")
        name = circuit.get("name") or circuit_id
        appliance_profile = circuit.get("appliance_profile")
        sensors = circuit.get("sensors") or ()
    else:
        circuit_id = getattr(circuit, "circuit_id", None)
        name = getattr(circuit, "name", None) or circuit_id
        appliance_profile = getattr(circuit, "appliance_profile", None)
        sensors = getattr(circuit, "sensors", ()) or ()

    if not circuit_id:
        return None

    return CircuitInfo(
        circuit_id=str(circuit_id),
        name=str(name),
        appliance_profile=str(appliance_profile) if appliance_profile else None,
        sensors=tuple(sensors),
    )


def circuits_for_entities(entry: Any, coordinator: Any) -> tuple[Any, ...]:
    """Return runtime circuits when available, falling back to entry data."""
    runtime_circuits = getattr(coordinator, "circuit_configs", None)
    if runtime_circuits is not None:
        return tuple(runtime_circuits)
    options = getattr(entry, "options", {}) or {}
    data = getattr(entry, "data", {}) or {}
    return tuple(options.get(CONF_CIRCUITS, data.get(CONF_CIRCUITS, ())))


def supports_daily_circuit_controls(circuit: Any) -> bool:
    """Return whether daily controls are useful for this circuit."""
    profile = _appliance_profile(_circuit_value(circuit, "appliance_profile"))
    if profile in {
        ApplianceProfile.MAINS_NILM,
        ApplianceProfile.SOLAR_INVERTER,
        ApplianceProfile.MIXED,
    }:
        return False
    return _has_real_power_sensor(circuit)


def _has_real_power_sensor(circuit: Any) -> bool:
    return any(
        _sensor_role(sensor) is SensorRole.REAL_POWER
        for sensor in _circuit_sensors(circuit)
    )


def _sensor_role(sensor: Any) -> SensorRole | None:
    role = (
        sensor.get("role")
        if isinstance(sensor, Mapping)
        else getattr(sensor, "role", None)
    )
    if isinstance(role, SensorRole):
        return role
    try:
        return SensorRole(str(role))
    except (TypeError, ValueError):
        return None


def _circuit_sensors(circuit: Any) -> tuple[Any, ...]:
    sensors = _circuit_value(circuit, "sensors", ())
    if isinstance(sensors, tuple):
        return sensors
    if isinstance(sensors, list):
        return tuple(sensors)
    return ()


def _circuit_value(circuit: Any, key: str, default: Any = None) -> Any:
    if isinstance(circuit, Mapping):
        return circuit.get(key, default)
    return getattr(circuit, key, default)


def _appliance_profile(value: Any) -> ApplianceProfile | None:
    if isinstance(value, ApplianceProfile):
        return value
    try:
        return ApplianceProfile(str(value))
    except (TypeError, ValueError):
        return None


def circuit_sensor_roles(circuit: Any) -> set[SensorRole]:
    """Return the recognized measurement roles on a circuit."""
    return {
        role
        for sensor in _circuit_value(circuit, "sensors", ()) or ()
        if (role := _sensor_role(sensor)) is not None
    }


def circuit_appliance_profile(circuit: Any) -> ApplianceProfile | None:
    """Read the normalized profile from stored or runtime circuit settings."""
    profile = _circuit_value(circuit, "appliance_profile")
    return _appliance_profile(str(profile or "").strip().lower())


def circuit_mode(circuit: Any) -> CircuitMode | None:
    """Read a configured circuit mode, tolerating unknown values."""
    try:
        return CircuitMode(_circuit_value(circuit, "mode"))
    except (TypeError, ValueError):
        return None


def circuit_id_for_config(circuit: Any) -> str:
    if isinstance(circuit, Mapping):
        return str(circuit.get("circuit_id") or circuit.get("id") or "")
    return str(getattr(circuit, "circuit_id", "") or "")


def coordinator_config_value(coordinator: Any, key: str) -> Any:
    if key == CONF_UTILITY_COMPARISON_SETTINGS:
        merged: dict[str, Any] = {}
        for field_name in ("entry_data", "options"):
            container = getattr(coordinator, field_name, {})
            value = container.get(key) if isinstance(container, Mapping) else None
            if isinstance(value, Mapping):
                merged.update(value)
        if merged:
            return merged
    for field_name in ("options", "entry_data"):
        container = getattr(coordinator, field_name, {})
        if isinstance(container, Mapping) and container.get(key):
            return container[key]
    return None


def stale_entity_registry_entity_ids(
    entries: Iterable[Any],
    *,
    entry_id: str,
    entity_domain: str,
    desired_unique_ids: set[str],
) -> list[str]:
    """Return stale integration entity IDs for one platform domain."""
    prefix = f"{entity_domain}."
    return [
        str(entry.entity_id)
        for entry in entries
        if getattr(entry, "config_entry_id", None) == entry_id
        and getattr(entry, "platform", None) == DOMAIN
        and str(getattr(entry, "entity_id", "")).startswith(prefix)
        and getattr(entry, "unique_id", None) not in desired_unique_ids
    ]


def prune_stale_entity_registry_entries(
    hass: Any,
    *,
    entry_id: str,
    entity_domain: str,
    desired_unique_ids: set[str],
) -> None:
    """Remove stale entity registry rows for entities no longer created."""
    registry = _entity_registry_for_hass(hass)
    if registry is None:
        return
    entries = getattr(registry, "entities", {})
    values = entries.values() if hasattr(entries, "values") else entries
    for entity_id in stale_entity_registry_entity_ids(
        values,
        entry_id=entry_id,
        entity_domain=entity_domain,
        desired_unique_ids=desired_unique_ids,
    ):
        registry.async_remove(entity_id)


def hide_entity_registry_entries(
    hass: Any,
    *,
    entry_id: str,
    entity_domain: str,
    hidden_unique_id_suffixes: set[str],
) -> None:
    """Mark existing detail entities hidden when defaults become less noisy."""
    try:
        from homeassistant.helpers import entity_registry as er
    except ImportError:
        return

    registry = _entity_registry_for_hass(hass)
    if registry is None:
        return
    update_entity = getattr(registry, "async_update_entity", None)
    if not callable(update_entity):
        return

    hider = getattr(er, "RegistryEntryHider", None)
    hidden_by = getattr(hider, "INTEGRATION", "integration")
    entries = getattr(registry, "entities", {})
    values = entries.values() if hasattr(entries, "values") else entries
    prefix = f"{entity_domain}."
    for entry in values:
        entity_id = str(getattr(entry, "entity_id", ""))
        unique_id = str(getattr(entry, "unique_id", ""))
        if (
            getattr(entry, "config_entry_id", None) != entry_id
            or getattr(entry, "platform", None) != DOMAIN
            or not entity_id.startswith(prefix)
            or getattr(entry, "hidden_by", None) is not None
            or not any(
                unique_id.endswith(f"_{suffix}") for suffix in hidden_unique_id_suffixes
            )
        ):
            continue
        update_entity(entity_id, hidden_by=hidden_by)


def sync_entity_registry_categories(
    hass: Any,
    *,
    entry_id: str,
    entity_domain: str,
    entity_category_by_unique_id_suffix: dict[str, Any | None],
) -> None:
    """Update existing entity registry rows to current platform categories."""
    registry = _entity_registry_for_hass(hass)
    if registry is None:
        return
    update_entity = getattr(registry, "async_update_entity", None)
    if not callable(update_entity):
        return

    entries = getattr(registry, "entities", {})
    values = entries.values() if hasattr(entries, "values") else entries
    prefix = f"{entity_domain}."
    for entry in values:
        entity_id = str(getattr(entry, "entity_id", ""))
        unique_id = str(getattr(entry, "unique_id", ""))
        if (
            getattr(entry, "config_entry_id", None) != entry_id
            or getattr(entry, "platform", None) != DOMAIN
            or not entity_id.startswith(prefix)
        ):
            continue
        for suffix, entity_category in entity_category_by_unique_id_suffix.items():
            if not unique_id.endswith(f"_{suffix}"):
                continue
            if getattr(entry, "entity_category", None) != entity_category:
                update_entity(entity_id, entity_category=entity_category)
            break


def registry_device_for_identifier(
    registry: Any, identifier: tuple[str, str], entry_id: str
) -> Any | None:
    """Look up an owned device across supported Home Assistant registry APIs."""
    get_device = getattr(registry, "async_get_device_by_identifier", None)
    if callable(get_device):
        return get_device(identifier, entry_id)
    return registry.async_get_device(identifiers={identifier})


def stale_device_registry_device_ids(
    entries: Iterable[Any],
    *,
    entry_id: str,
    desired_identifiers: set[tuple[str, str]],
) -> list[str]:
    """Return stale integration device IDs for one config entry."""
    identifier_prefix = f"{entry_id}_"
    stale_device_ids: list[str] = []
    for entry in entries:
        if hasattr(entry, "config_entry_id"):
            owned_by_entry = entry.config_entry_id == entry_id
        else:
            owned_by_entry = entry_id in (getattr(entry, "config_entries", ()) or ())
        if not owned_by_entry:
            continue
        identifiers = {
            (str(identifier[0]), str(identifier[1]))
            for identifier in getattr(entry, "identifiers", ()) or ()
            if isinstance(identifier, (list, tuple)) and len(identifier) == 2
        }
        integration_identifiers = {
            identifier
            for identifier in identifiers
            if identifier[0] == DOMAIN and identifier[1].startswith(identifier_prefix)
        }
        if integration_identifiers and not (
            integration_identifiers & desired_identifiers
        ):
            device_id = getattr(entry, "id", None)
            if device_id:
                stale_device_ids.append(str(device_id))
    return stale_device_ids


def prune_stale_device_registry_entries(
    hass: Any,
    *,
    entry_id: str,
    desired_identifiers: set[tuple[str, str]],
) -> None:
    """Remove stale integration devices no longer used by platform entities."""
    registry = _device_registry_for_hass(hass)
    if registry is None:
        return
    try:
        from homeassistant.helpers.device_registry import async_entries_for_config_entry

        values = async_entries_for_config_entry(registry, entry_id)
    except (ImportError, AttributeError):
        devices = getattr(registry, "devices", {})
        values = devices.values() if hasattr(devices, "values") else devices
    update_device = getattr(registry, "async_update_device", None)
    if not callable(update_device):
        return

    entity_registry = _entity_registry_for_hass(hass)
    active_device_ids: set[str] = set()
    if entity_registry is not None:
        entities = getattr(entity_registry, "entities", {})
        entity_values = entities.values() if hasattr(entities, "values") else entities
        active_device_ids = {
            str(device_id)
            for entry in entity_values
            if getattr(entry, "config_entry_id", None) == entry_id
            and getattr(entry, "platform", None) == DOMAIN
            if (device_id := getattr(entry, "device_id", None))
        }

    for device_id in stale_device_registry_device_ids(
        values,
        entry_id=entry_id,
        desired_identifiers=desired_identifiers,
    ):
        if device_id in active_device_ids:
            continue
        get_device = getattr(registry, "async_get", None)
        device = get_device(device_id) if callable(get_device) else None
        if hasattr(device, "config_entry_id"):
            registry.async_remove_device(device_id)
        else:
            update_device(device_id, remove_config_entry_id=entry_id)


def device_identifiers_for_entities(entities: Iterable[Any]) -> set[tuple[str, str]]:
    """Return Home Assistant device identifiers exposed by entity objects."""
    identifiers: set[tuple[str, str]] = set()
    for entity in entities:
        device_info = getattr(entity, "device_info", None)
        if device_info is None:
            continue
        for identifier in device_info.get("identifiers", ()) or ():
            if isinstance(identifier, (list, tuple)) and len(identifier) == 2:
                identifiers.add((str(identifier[0]), str(identifier[1])))
    return identifiers


def _entity_registry_for_hass(hass: Any) -> Any | None:
    try:
        from homeassistant.helpers import entity_registry as er
    except ImportError:
        return getattr(hass, "entity_registry", None)
    try:
        return er.async_get(hass)
    except (AttributeError, TypeError):
        return getattr(hass, "entity_registry", None)


def _device_registry_for_hass(hass: Any) -> Any | None:
    try:
        from homeassistant.helpers import device_registry as dr
    except ImportError:
        return getattr(hass, "device_registry", None)
    try:
        return dr.async_get(hass)
    except (AttributeError, TypeError):
        return getattr(hass, "device_registry", None)


class CircuitAnalyzerEntity(CoordinatorEntity):
    """Base entity for diagnostics associated with one configured circuit."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: Any,
        *,
        entry_id: str,
        circuit: CircuitInfo,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry_id = entry_id
        self._circuit_id = circuit.circuit_id
        self._circuit_name = circuit.name
        self._appliance_profile = circuit.appliance_profile
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}_{circuit.circuit_id}_{key}"

    @property
    def circuit_id(self) -> str:
        """Configured circuit identifier."""
        return self._circuit_id

    @property
    def circuit_name(self) -> str:
        """Configured circuit display name."""
        return self._circuit_name

    @property
    def unique_id(self) -> str:
        """Unique id for fallback tests."""
        return self._attr_unique_id

    @property
    def device_info(self) -> dict[str, Any]:
        """Group diagnostic entities by analyzed circuit in Home Assistant."""
        device_info: dict[str, Any] = {
            "identifiers": {(DOMAIN, f"{self._entry_id}_{self._circuit_id}")},
            "name": self._circuit_name,
            "manufacturer": "CircuitSetup",
        }
        suggested_area = suggested_area_for_profile(
            self._appliance_profile,
            existing_area_names_for_hass(getattr(self.coordinator, "hass", None)),
        )
        if suggested_area:
            device_info["suggested_area"] = suggested_area
        return device_info

    @property
    def coordinator_state(self) -> Any:
        """Current coordinator state, tolerating staged test coordinators."""
        return getattr(self.coordinator, "data", None)
