from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from .const import (
    CONF_ADVANCED_SETTINGS,
    CONF_LINKED_FLOW_SENSOR_ENTITIES,
    CONF_LINKED_LEAK_CONTACTS,
    CONF_LINKED_THERMOSTAT_ENTITIES,
    CONF_MAINS_SOURCE_ENTITIES,
    CONF_OUTDOOR_TEMPERATURE_ENTITY,
    CONF_RAIN_INTENSITY_ENTITY,
    CONF_RAIN_SENSOR_ENTITY,
    CONF_SOURCE_ENTITIES,
    CONF_THERMOSTAT_ENTITIES,
    CONF_THERMOSTAT_TEMPERATURE_SENSOR_ENTITIES,
    CONF_THERMOSTAT_TEMPERATURE_SENSOR_MAP,
    CONF_WATER_FLOW_SENSOR_ENTITIES,
    DATA_RELOAD_COUNT,
    DOMAIN,
    PLATFORMS,
)
from .context_sources import strings_from_any
from .coordinator import EnergyAnalyzerCoordinator
from .panel import async_setup_panel, async_unload_panel
from .repairs import async_retire_removed_circuit_issues
from .services import async_setup_services, async_unload_services
from .storage import FeatureStore, FeatureStoreData

_LOGGER = logging.getLogger(__name__)

type CircuitSetupEnergyAnalyzerConfigEntry = Any


def _lifecycle_lock(hass: Any) -> asyncio.Lock:
    return hass.data.setdefault(f"{DOMAIN}_lifecycle_lock", asyncio.Lock())


def _has_config_entries(domain_data: dict[str, Any]) -> bool:
    return any(not str(key).startswith("_") for key in domain_data)


async def _async_unload_unused_surfaces(hass: Any) -> None:
    """Release shared surfaces while holding the lifecycle lock."""
    domain_data = hass.data.get(DOMAIN, {})
    if not _has_config_entries(domain_data) and not domain_data.get(DATA_RELOAD_COUNT):
        await async_unload_panel(hass)
        await async_unload_services(hass)


async def async_setup_entry(
    hass: Any,
    entry: CircuitSetupEnergyAnalyzerConfigEntry,
) -> bool:
    """Set up CircuitSetup Energy Analyzer from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    entry_id = getattr(entry, "entry_id", "default")
    store, store_data = await _async_load_feature_store(hass, entry_id)
    coordinator = EnergyAnalyzerCoordinator(
        hass,
        entry_id=entry_id,
        entry_data=getattr(entry, "data", {}),
        options=getattr(entry, "options", {}),
        store=store,
        store_data=store_data,
        config_entry=entry,
    )
    async with _lifecycle_lock(hass):
        try:
            if not _has_config_entries(hass.data[DOMAIN]):
                await async_setup_services(hass)
                await async_setup_panel(hass)
                await coordinator.dashboard_controller.async_refresh_lovelace_resource()
            await coordinator.async_start(
                _source_entities_for_entry(entry, coordinator)
            )
            hass.data[DOMAIN][entry_id] = coordinator
            await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
            await async_retire_removed_circuit_issues(
                hass, entry_id, {c.circuit_id for c in coordinator.circuit_configs}
            )
        except (Exception, asyncio.CancelledError):
            hass.data[DOMAIN].pop(entry_id, None)
            try:
                await coordinator.async_stop()
            finally:
                await _async_unload_unused_surfaces(hass)
            raise
    if getattr(entry, "data", {}).get("create_dashboard_after_setup"):
        # Consume the first-run request so reloads preserve user dashboard edits.
        data = dict(entry.data)
        data.pop("create_dashboard_after_setup", None)
        hass.config_entries.async_update_entry(entry, data=data)
        try:
            await coordinator.dashboard_controller.async_create_dashboard()
        except Exception:
            _LOGGER.exception("Could not create the requested setup dashboard")
    return True


async def async_unload_entry(
    hass: Any,
    entry: CircuitSetupEnergyAnalyzerConfigEntry,
) -> bool:
    """Unload CircuitSetup Energy Analyzer."""
    domain_data = hass.data.get(DOMAIN, {})
    entry_id = getattr(entry, "entry_id", "default")
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        async with _lifecycle_lock(hass):
            coordinator = domain_data.pop(entry_id, None)
            try:
                if coordinator is not None:
                    await coordinator.async_stop()
            finally:
                await _async_unload_unused_surfaces(hass)
    return unload_ok


def _source_entities_for_entry(
    entry: CircuitSetupEnergyAnalyzerConfigEntry,
    coordinator: EnergyAnalyzerCoordinator,
) -> tuple[str, ...]:
    entry_data = getattr(entry, "data", {}) or {}
    entry_options = getattr(entry, "options", {}) or {}
    entity_ids = list(
        entry_options.get(
            CONF_SOURCE_ENTITIES,
            entry_data.get(CONF_SOURCE_ENTITIES, []),
        )
    )
    entity_ids.extend(
        strings_from_any(
            entry_options.get(
                CONF_MAINS_SOURCE_ENTITIES,
                entry_data.get(CONF_MAINS_SOURCE_ENTITIES, []),
            )
        )
    )
    outdoor_temperature_entity = str(
        entry_options.get(
            CONF_OUTDOOR_TEMPERATURE_ENTITY,
            entry_data.get(CONF_OUTDOOR_TEMPERATURE_ENTITY, ""),
        )
        or ""
    ).strip()
    if outdoor_temperature_entity:
        entity_ids.append(outdoor_temperature_entity)
    for key in (CONF_RAIN_SENSOR_ENTITY, CONF_RAIN_INTENSITY_ENTITY):
        entity_id = str(entry_options.get(key, entry_data.get(key, "")) or "").strip()
        if entity_id:
            entity_ids.append(entity_id)
    flow_entities = entry_options.get(
        CONF_WATER_FLOW_SENSOR_ENTITIES,
        entry_data.get(CONF_WATER_FLOW_SENSOR_ENTITIES, []),
    )
    if isinstance(flow_entities, str):
        if flow_entities:
            entity_ids.append(flow_entities)
    elif isinstance(flow_entities, (list, tuple, set)):
        entity_ids.extend(
            entity_id for entity_id in flow_entities if isinstance(entity_id, str)
        )
    for key in (
        CONF_THERMOSTAT_ENTITIES,
        CONF_THERMOSTAT_TEMPERATURE_SENSOR_ENTITIES,
    ):
        entity_ids.extend(
            strings_from_any(entry_options.get(key, entry_data.get(key, [])))
        )
    advanced_settings = entry_options.get(
        CONF_ADVANCED_SETTINGS,
        entry_data.get(CONF_ADVANCED_SETTINGS, {}),
    )
    if isinstance(advanced_settings, Mapping):
        for settings in advanced_settings.values():
            if isinstance(settings, Mapping):
                entity_ids.extend(
                    strings_from_any(settings.get(CONF_LINKED_FLOW_SENSOR_ENTITIES))
                )
                entity_ids.extend(strings_from_any(settings.get(CONF_LINKED_LEAK_CONTACTS)))
                entity_ids.extend(
                    strings_from_any(settings.get(CONF_LINKED_THERMOSTAT_ENTITIES))
                )
                temperature_map = settings.get(CONF_THERMOSTAT_TEMPERATURE_SENSOR_MAP)
                if isinstance(temperature_map, Mapping):
                    entity_ids.extend(
                        entity_id
                        for entity_id in temperature_map.values()
                        if isinstance(entity_id, str) and entity_id
                    )
    entity_ids.extend(
        sensor.entity_id
        for config in getattr(coordinator, "circuit_configs", ())
        for sensor in getattr(config, "sensors", ())
    )
    return tuple(dict.fromkeys(entity_ids))


async def _async_load_feature_store(
    hass: Any,
    entry_id: str,
) -> tuple[Any | None, FeatureStoreData]:
    try:
        store = FeatureStore(hass, entry_id)
    except AttributeError:
        if getattr(hass, "config", None) is None:
            return None, FeatureStoreData()
        raise
    return store, await store.async_load()
