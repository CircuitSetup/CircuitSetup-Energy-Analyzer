"""Dashboard orchestration extracted from the coordinator facade."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from contextvars import ContextVar
from inspect import isawaitable
from typing import Any

from ..const import CONF_DASHBOARD_LAYOUT, CONF_OUTDOOR_TEMPERATURE_ENTITY, DOMAIN
from ..context_sources import configured_context_entity
from ..dashboard import (
    DASHBOARD_CUSTOM_CARD_TYPES,
    DASHBOARD_TITLE,
    DASHBOARD_URL_PATH,
    dashboard_graph_module_resource,
    dashboard_includes_nilm_graph_card,
    dashboard_storage_payload,
    normalize_dashboard_layout,
)

_DASHBOARD_OWNER_KEY = "circuitsetup_energy_analyzer_entry_id"
_CREATING_DASHBOARD = ContextVar[object]("creating_dashboard", default=None)


class DashboardController:
    """Own recommended-dashboard create, remove, and layout workflows."""

    def __init__(self, coordinator: Any) -> None:
        self._coordinator = coordinator

    async def async_refresh_lovelace_resource(self) -> bool:
        """Update an existing dashboard resource to the current module version."""
        return await _async_ensure_lovelace_dashboard_graph_resource(
            _lovelace_data_from_hass(self._coordinator.hass),
            create=False,
        )

    async def async_create_dashboard(self) -> dict[str, Any]:
        """Create or update the recommended Home Assistant dashboard."""
        coordinator = self._coordinator
        layout = normalize_dashboard_layout(coordinator.dashboard_layout)
        dashboard_payload = dashboard_storage_payload(
            coordinator.circuit_configs,
            layout,
            hass=coordinator.hass,
            entry_id=coordinator.entry_id,
            outdoor_temperature_entity=configured_context_entity(
                coordinator.entry_data,
                coordinator.options,
                CONF_OUTDOOR_TEMPERATURE_ENTITY,
            ),
            mains_voltage_entities=tuple(
                dict.fromkeys(
                    (
                        *getattr(coordinator, "_mains_voltage_entity_ids", ()),
                        *_configured_mains_voltage_entities(coordinator),
                    )
                )
            ),
        )
        action, reason = await self.async_create_or_update_lovelace_dashboard(
            dashboard_payload,
        )
        payload = {
            "entry_id": coordinator.entry_id,
            "dashboard_path": f"/{DASHBOARD_URL_PATH}",
            "title": DASHBOARD_TITLE,
            "layout": layout,
            "action": action,
        }
        if reason is not None:
            payload["reason"] = reason
        coordinator.last_dashboard_create_request = payload
        coordinator.dashboard_status = dict(payload)
        store_data = getattr(coordinator, "store_data", None)
        if store_data is not None:
            store_data.dashboard_status = dict(payload)
            store_persistence = getattr(coordinator, "store_persistence", None)
            now_fn = getattr(coordinator, "_now_fn", None)
            if store_persistence is not None and callable(now_fn):
                store_persistence.mark_dirty()
                await store_persistence.async_save_if_dirty(now_fn())
        self._fire_event(f"{DOMAIN}_create_dashboard", payload)
        coordinator.async_set_updated_data(coordinator.state)
        return payload

    async def async_remove_dashboard(self) -> dict[str, Any]:
        """Remove the recommended Home Assistant dashboard."""
        coordinator = self._coordinator
        action, reason = await self.async_remove_lovelace_dashboard()
        payload = {
            "entry_id": coordinator.entry_id,
            "dashboard_path": f"/{DASHBOARD_URL_PATH}",
            "title": DASHBOARD_TITLE,
            "action": action,
        }
        if reason is not None:
            payload["reason"] = reason
        coordinator.last_dashboard_remove_request = payload
        self._fire_event(f"{DOMAIN}_remove_dashboard", payload)
        coordinator.async_set_updated_data(coordinator.state)
        return payload

    async def async_set_dashboard_layout(self, layout: str) -> None:
        """Persist the selected recommended-dashboard layout."""
        coordinator = self._coordinator
        normalized = normalize_dashboard_layout(layout)
        coordinator.dashboard_layout = normalized
        await coordinator.config_entry_controller.async_update_options(
            {CONF_DASHBOARD_LAYOUT: normalized},
        )
        coordinator.async_set_updated_data(coordinator.state)

    def _fire_event(self, event_type: str, payload: Mapping[str, Any]) -> None:
        bus = getattr(self._coordinator.hass, "bus", None)
        fire = getattr(bus, "async_fire", None)
        if fire is not None:
            fire(event_type, dict(payload))

    async def async_create_or_update_lovelace_dashboard(
        self,
        payload: Mapping[str, Any],
    ) -> tuple[str, str | None]:
        """Create or update the backing Lovelace dashboard storage item."""
        lovelace_data = _lovelace_data_from_hass(self._coordinator.hass)
        collection = _lovelace_dashboards_collection(
            self._coordinator.hass, lovelace_data
        )
        dashboards = _lovelace_dashboards(lovelace_data)
        if collection is None or dashboards is None:
            return "unavailable", "lovelace_dashboard_collection_unavailable"

        items_method = getattr(collection, "async_items", None)
        create_method = getattr(collection, "async_create_item", None)
        update_method = getattr(collection, "async_update_item", None)
        delete_method = getattr(collection, "async_delete_item", None)
        if not callable(items_method) or not callable(create_method):
            return "unavailable", "lovelace_dashboard_collection_unavailable"

        items = await _async_lovelace_method_result(items_method())
        dashboard_config = _lovelace_dashboard_config(payload)
        dashboard_config[_DASHBOARD_OWNER_KEY] = self._coordinator.entry_id
        storage_payload = _lovelace_dashboard_storage_payload(payload)
        existing = next(
            (item for item in items if _lovelace_dashboard_matches(item, payload)),
            None,
        )
        if existing is not None or DASHBOARD_URL_PATH in dashboards:
            if not await _async_lovelace_dashboard_is_owned(
                lovelace_data, self._coordinator.entry_id
            ):
                return "unavailable", "dashboard_not_owned"
            if existing is not None:
                if not callable(update_method):
                    return "unavailable", "dashboard_update_unavailable"
                item_id = _lovelace_dashboard_item_id(existing, payload)
                update_payload = {
                    key: storage_payload[key]
                    # Visibility belongs to the dashboard owner after creation.
                    for key in ("icon", "title")
                    if key in storage_payload
                }
                await _async_lovelace_method_result(
                    update_method(item_id, update_payload)
                )
            action = "updated"
            saved = await _async_save_lovelace_dashboard_config(
                lovelace_data, dashboard_config
            )
        else:
            if not callable(delete_method):
                return "unavailable", "lovelace_dashboard_collection_unavailable"
            saved = await _async_create_and_save_dashboard(
                collection, lovelace_data, dashboards, storage_payload, dashboard_config
            )
            action = "created"

        if not saved:
            return "unavailable", "dashboard_config_save_unavailable"
        return action, None

    @property
    def dashboard_present(self) -> bool:
        """Check the live dashboard list even after a successful earlier request."""
        dashboards = _lovelace_dashboards(
            _lovelace_data_from_hass(self._coordinator.hass)
        )
        return dashboards is not None and DASHBOARD_URL_PATH in dashboards

    async def async_remove_lovelace_dashboard(self) -> tuple[str, str | None]:
        """Remove the backing Lovelace dashboard storage item."""
        lovelace_data = _lovelace_data_from_hass(self._coordinator.hass)
        collection = _lovelace_dashboards_collection(
            self._coordinator.hass, lovelace_data
        )
        if collection is None:
            return "unavailable", "lovelace_dashboard_collection_unavailable"

        payload = {"url_path": DASHBOARD_URL_PATH}
        dashboards = _lovelace_dashboards(lovelace_data)
        if dashboards is not None and DASHBOARD_URL_PATH in dashboards:
            if not await _async_lovelace_dashboard_is_owned(
                lovelace_data, self._coordinator.entry_id
            ):
                return "unavailable", "dashboard_not_owned"
        items_method = getattr(collection, "async_items", None)
        delete_method = getattr(collection, "async_delete_item", None)
        if not callable(items_method) or not callable(delete_method):
            return "unavailable", "lovelace_dashboard_delete_unavailable"

        items = await _async_lovelace_method_result(items_method())
        existing = next(
            (item for item in items if _lovelace_dashboard_matches(item, payload)),
            None,
        )
        if existing is not None:
            if dashboards is None or DASHBOARD_URL_PATH not in dashboards:
                return "unavailable", "dashboard_not_owned"
            item_id = _lovelace_dashboard_item_id(existing, payload)
            if not item_id:
                return "unavailable", "lovelace_dashboard_delete_unavailable"
            await _async_lovelace_method_result(delete_method(item_id))

        removed = await _async_delete_lovelace_dashboard_config(
            self._coordinator.hass,
            lovelace_data,
            DASHBOARD_URL_PATH,
        )
        return ("deleted" if existing is not None or removed else "missing"), None


def _configured_mains_voltage_entities(coordinator: Any) -> tuple[str, ...]:
    states = getattr(getattr(coordinator, "hass", None), "states", None)
    get_state = getattr(states, "get", None)
    if not callable(get_state):
        return ()
    entities = []
    for circuit in getattr(coordinator, "circuit_configs", ()) or ():
        mode = getattr(circuit, "mode", "")
        profile = getattr(circuit, "appliance_profile", "")
        if (
            str(getattr(mode, "value", mode)) != "mains_nilm"
            and str(getattr(profile, "value", profile)) != "mains_nilm"
        ):
            continue
        for sensor in getattr(circuit, "sensors", ()) or ():
            entity_id = str(getattr(sensor, "entity_id", "") or "").strip()
            state = get_state(entity_id)
            attributes = getattr(state, "attributes", {}) or {}
            if (
                str(attributes.get("unit_of_measurement", "")).strip() == "V"
                or str(attributes.get("device_class", "")).strip() == "voltage"
            ):
                entities.append(entity_id)
    return tuple(dict.fromkeys(entities))


def _lovelace_dashboard_matches(item: Any, payload: Mapping[str, Any]) -> bool:
    target = _normalize_lovelace_path(payload.get("url_path"))
    if not target:
        return False
    return any(
        _normalize_lovelace_path(_lovelace_dashboard_item_value(item, key)) == target
        for key in ("url_path", "id")
    )


def _lovelace_data_from_hass(hass: Any) -> Any:
    hass_data = getattr(hass, "data", {})
    if isinstance(hass_data, Mapping):
        return hass_data.get("lovelace", {})
    return getattr(hass_data, "lovelace", {})


def _lovelace_dashboards_collection(hass: Any, lovelace_data: Any) -> Any | None:
    """Use the same dashboard collection that handles Home Assistant UI edits."""
    collection = _lovelace_dashboard_item_value(lovelace_data, "dashboards_collection")
    if collection is not None:
        return collection

    # Newer HA keeps the live collection on the registered list handler. A new
    # DashboardsCollection would have separate items, listeners and delayed writes.
    handlers = _lovelace_dashboard_item_value(
        getattr(hass, "data", None), "websocket_api"
    )
    if not isinstance(handlers, Mapping):
        return None
    command = handlers.get("lovelace/dashboards/list")
    if not isinstance(command, tuple) or not command:
        return None
    api = getattr(command[0], "__self__", None)
    return getattr(api, "storage_collection", None)


def _lovelace_dashboards(lovelace_data: Any) -> MutableMapping[Any, Any] | None:
    dashboards = _lovelace_dashboard_item_value(lovelace_data, "dashboards")
    return dashboards if isinstance(dashboards, MutableMapping) else None


async def _async_lovelace_dashboard_is_owned(lovelace_data: Any, entry_id: str) -> bool:
    dashboards = _lovelace_dashboards(lovelace_data)
    store = dashboards.get(DASHBOARD_URL_PATH) if dashboards is not None else None
    load = getattr(store, "async_load", None)
    if not callable(load):
        return False
    try:
        config = await _async_lovelace_method_result(load(False))
    except Exception:
        return False
    return isinstance(config, Mapping) and config.get(_DASHBOARD_OWNER_KEY) == entry_id


def _lovelace_dashboard_storage_payload(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key != "config"}


def _lovelace_dashboard_config(payload: Mapping[str, Any]) -> dict[str, Any]:
    config = payload.get("config")
    return dict(config) if isinstance(config, Mapping) else {}


async def _async_create_and_save_dashboard(
    collection: Any,
    lovelace_data: Any,
    dashboards: Mapping[Any, Any],
    payload: dict[str, Any],
    config: Mapping[str, Any],
) -> bool:
    """Roll back our own new dashboard if registration or its first save fails."""
    created = None
    saved = False

    # HA inserts the item before awaiting listeners. If a sibling listener
    # raises, only the add event identifies the item. Ignore concurrent creates.
    async def remember(change: str, _item_id: str, item: Any) -> None:
        nonlocal created
        if (
            change == "added"
            and _CREATING_DASHBOARD.get() is payload
            and _lovelace_dashboard_matches(item, payload)
        ):
            created = item

    listen = getattr(collection, "async_add_listener", None)
    remove = listen(remember) if callable(listen) else None
    token = _CREATING_DASHBOARD.set(payload)
    try:
        try:
            created = await _async_lovelace_method_result(
                collection.async_create_item(payload)
            )
        finally:
            _CREATING_DASHBOARD.reset(token)
            if remove is not None:
                remove()
        saved = await _async_save_lovelace_dashboard_config(lovelace_data, config)
        return saved
    finally:
        if not saved and created is not None:
            item_id = _lovelace_dashboard_item_value(created, "id")
            # Lovelace copies the config, but the collection retains the
            # original item until it is updated, removed or replaced.
            items = await _async_lovelace_method_result(collection.async_items())
            store = dashboards.get(DASHBOARD_URL_PATH)
            if item_id and (
                getattr(store, "config", None) is created
                or any(item is created for item in items)
            ):
                await _async_lovelace_method_result(
                    collection.async_delete_item(item_id)
                )


async def _async_save_lovelace_dashboard_config(
    lovelace_data: Any,
    config: Mapping[str, Any],
) -> bool:
    dashboards = _lovelace_dashboards(lovelace_data)
    dashboard_store = (
        dashboards.get(DASHBOARD_URL_PATH) if dashboards is not None else None
    )
    save = getattr(dashboard_store, "async_save", None)
    if not callable(save):
        return False
    save_config = dict(config)
    if dashboard_includes_nilm_graph_card(
        save_config
    ) and not await _async_ensure_lovelace_dashboard_graph_resource(lovelace_data):
        for card_type in DASHBOARD_CUSTOM_CARD_TYPES:
            save_config = _lovelace_config_without_card_type(save_config, card_type)
    await _async_lovelace_method_result(save(save_config))
    return True


async def _async_ensure_lovelace_dashboard_graph_resource(
    lovelace_data: Any,
    *,
    create: bool = True,
) -> bool:
    resources = _lovelace_dashboard_item_value(lovelace_data, "resources")
    if resources is None:
        return False

    async_load = getattr(resources, "async_load", None)
    if callable(async_load) and not getattr(resources, "loaded", True):
        await _async_lovelace_method_result(async_load())
        if hasattr(resources, "loaded"):
            resources.loaded = True

    items_method = getattr(resources, "async_items", None)
    if not callable(items_method):
        return False

    resource = dashboard_graph_module_resource()
    items = await _async_lovelace_method_result(items_method())
    existing = next(
        (
            item
            for item in items
            if _lovelace_resource_matches_static_url(item, resource)
        ),
        None,
    )
    resource_payload = _lovelace_resource_update_payload(resource)
    if existing is None:
        if not create:
            return True
        create_method = getattr(resources, "async_create_item", None)
        if not callable(create_method):
            return False
        await _async_lovelace_method_result(create_method(resource_payload))
        return True

    if _lovelace_resource_has_current_values(existing, resource):
        return True

    update_method = getattr(resources, "async_update_item", None)
    item_id = _lovelace_dashboard_item_value(existing, "id")
    if callable(update_method) and item_id:
        await _async_lovelace_method_result(
            update_method(str(item_id), resource_payload)
        )
        return True
    return False


def _lovelace_config_without_card_type(
    config: Mapping[str, Any],
    card_type: str,
) -> dict[str, Any]:
    remove = object()

    def clean(value: Any) -> Any:
        if isinstance(value, Mapping):
            if value.get("type") == card_type:
                return remove
            cleaned: dict[str, Any] = {}
            for key, nested in value.items():
                cleaned_value = clean(nested)
                if cleaned_value is not remove:
                    cleaned[key] = cleaned_value
            return cleaned
        if isinstance(value, list):
            return [
                cleaned_value
                for item in value
                if (cleaned_value := clean(item)) is not remove
            ]
        return value

    cleaned_config = clean(config)
    return cleaned_config if isinstance(cleaned_config, dict) else dict(config)


def _lovelace_resource_update_payload(
    resource: Mapping[str, str],
) -> dict[str, str]:
    return {
        "res_type": resource["type"],
        "url": resource["url"],
    }


def _lovelace_resource_matches_static_url(
    item: Any,
    resource: Mapping[str, str],
) -> bool:
    return _lovelace_resource_static_url(
        _lovelace_dashboard_item_value(item, "url")
    ) == _lovelace_resource_static_url(resource.get("url"))


def _lovelace_resource_has_current_values(
    item: Any,
    resource: Mapping[str, str],
) -> bool:
    item_type = (
        _lovelace_dashboard_item_value(item, "type")
        or _lovelace_dashboard_item_value(item, "res_type")
    )
    return (
        str(item_type or "") == resource["type"]
        and str(_lovelace_dashboard_item_value(item, "url") or "") == resource["url"]
    )


def _lovelace_resource_static_url(value: Any) -> str:
    return str(value or "").strip().split("?", 1)[0]


async def _async_delete_lovelace_dashboard_config(
    hass: Any,
    lovelace_data: Any,
    url_path: str,
) -> bool:
    dashboards = _lovelace_dashboards(lovelace_data)
    if dashboards is None:
        return False

    dashboard_store = dashboards.get(url_path)
    if dashboard_store is None:
        return False

    dashboard_mode = getattr(dashboard_store, "mode", None)
    if callable(dashboard_mode):
        dashboard_mode = dashboard_mode()
    if str(dashboard_mode or "").strip().lower() != "storage":
        return False

    dashboard_store = dashboards.pop(url_path, None)
    if dashboard_store is None:
        return False

    try:
        from homeassistant.components import frontend
    except ImportError:
        frontend = None

    remove_panel = getattr(frontend, "async_remove_panel", None)
    if callable(remove_panel):
        remove_panel(hass, url_path)

    delete = getattr(dashboard_store, "async_delete", None)
    if callable(delete):
        await _async_lovelace_method_result(delete())
    return True


async def _async_lovelace_method_result(result: Any) -> Any:
    if isawaitable(result):
        return await result
    return result


def _lovelace_dashboard_item_id(
    item: Any,
    payload: Mapping[str, Any],
) -> str:
    return str(
        _lovelace_dashboard_item_value(item, "id")
        or _lovelace_dashboard_item_value(item, "url_path")
        or payload.get("url_path")
        or ""
    )


def _lovelace_dashboard_item_value(item: Any, key: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(key)
    return getattr(item, key, None)


def _normalize_lovelace_path(value: Any) -> str:
    return str(value or "").strip().removeprefix("/")
