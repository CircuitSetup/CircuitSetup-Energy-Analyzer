"""Verify generated dashboard persistence and protect unrelated dashboards."""

from typing import Any

import pytest
from aiohttp import connector, resolver
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.circuitsetup_energy_analyzer.const import DOMAIN
from custom_components.circuitsetup_energy_analyzer.dashboard import DASHBOARD_URL_PATH
from custom_components.circuitsetup_energy_analyzer.entities.setup_health import (
    setup_health_attributes,
)
from custom_components.circuitsetup_energy_analyzer.managers import (
    dashboard_controller as dashboard_storage,
)
from tests_homeassistant.test_lifecycle_gate import _point_custom_components_at_worktree


async def _setup_analyzer(hass: Any) -> MockConfigEntry:
    hass.states.async_set(
        "sensor.fridge_power",
        "84",
        {"unit_of_measurement": "W", "device_class": "power"},
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "source_entities": ["sensor.fridge_power"],
            "circuits": [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"}
                    ],
                }
            ],
        },
        options={"dashboard_layout": "expert", "entity_detail_level": "standard"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.usefixtures("enable_custom_integrations", "socket_enabled")
@pytest.mark.asyncio
async def test_dashboard_options_create_and_update_live_dashboard(
    hass: Any,
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
    hass_ws_client: Any,
) -> None:
    """Submitting the dashboard form must change what the frontend can use."""
    _point_custom_components_at_worktree(monkeypatch)
    assert await async_setup_component(
        hass, "http", {"http": {"server_port": unused_tcp_port}}
    )
    assert await async_setup_component(hass, "frontend", {})
    entry = await _setup_analyzer(hass)
    # The Windows proactor loop cannot run aiodns in the test client.
    monkeypatch.setattr(connector, "DefaultResolver", resolver.ThreadedResolver)
    client = await hass_ws_client(hass)

    async def request(command: str, **payload: Any) -> Any:
        await client.send_json_auto_id({"type": command, **payload})
        response = await client.receive_json()
        assert response["success"], response
        return response["result"]

    options = hass.config_entries.options
    for layout in ("expert", "simple"):
        menu = await options.async_init(entry.entry_id)
        form = await options.async_configure(
            menu["flow_id"], {"next_step_id": "dashboard"}
        )
        result = await options.async_configure(
            form["flow_id"], {"dashboard_layout": layout}
        )
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()
        panels = await request("get_panels")
        assert DASHBOARD_URL_PATH in panels
        config = await request("lovelace/config", url_path=DASHBOARD_URL_PATH)
        paths = {view["path"] for view in config["views"]}
        assert "overview" in paths
        assert ("insights" in paths) == (layout == "expert")
        dashboards = await request("lovelace/dashboards/list")
        (item,) = [d for d in dashboards if d["url_path"] == DASHBOARD_URL_PATH]
        assert item["title"] == "CircuitSetup Energy Analyzer"
        await request(
            "lovelace/dashboards/update",
            dashboard_id=item["id"],
            title="My energy dashboard",
        )

    collection = dashboard_storage._lovelace_dashboards_collection(
        hass, hass.data["lovelace"]
    )
    await collection.store._async_callback_delayed_write()
    saved = await Store(hass, 1, "lovelace_dashboards").async_load()
    assert any(
        row["id"] == item["id"] and row["title"] == "My energy dashboard"
        for row in saved["items"]
    )
    stored = await Store(hass, 1, f"lovelace.{item['id']}").async_load()
    assert stored["config"]["views"] == config["views"]

    def dashboard_status() -> str:
        attrs = setup_health_attributes(hass.data[DOMAIN][entry.entry_id])
        return next(
            row["status"]
            for row in attrs["checklist"]
            if row["item_id"] == "dashboard_created"
        )

    assert dashboard_status() == "ok"
    await request("lovelace/dashboards/delete", dashboard_id=item["id"])
    assert dashboard_status() == "needs_attention"


@pytest.mark.usefixtures("enable_custom_integrations", "socket_enabled")
@pytest.mark.asyncio
async def test_dashboard_listener_failure_allows_retry(
    hass: Any, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    """The collection inserts an item before it awaits panel registration."""
    _point_custom_components_at_worktree(monkeypatch)
    assert await async_setup_component(
        hass, "http", {"http": {"server_port": unused_tcp_port}}
    )
    assert await async_setup_component(hass, "frontend", {})
    entry = await _setup_analyzer(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    collection = dashboard_storage._lovelace_dashboards_collection(
        hass, hass.data["lovelace"]
    )

    async def fail_registration(change: str, _item_id: str, item: dict) -> None:
        if change == "added" and item["url_path"] == DASHBOARD_URL_PATH:
            raise RuntimeError("registration failed")

    remove = collection.async_add_listener(fail_registration)
    try:
        with pytest.raises(RuntimeError, match="registration failed"):
            await coordinator.async_create_dashboard()
    finally:
        remove()
    assert not any(
        item["url_path"] == DASHBOARD_URL_PATH for item in collection.async_items()
    )
    dashboards = dashboard_storage._lovelace_dashboards(hass.data["lovelace"])
    assert dashboards is not None and DASHBOARD_URL_PATH not in dashboards
    assert (await coordinator.async_create_dashboard())["action"] == "created"


@pytest.mark.usefixtures("enable_custom_integrations", "socket_enabled")
@pytest.mark.asyncio
async def test_user_dashboard_at_reserved_path_is_preserved(
    hass: Any, monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    _point_custom_components_at_worktree(monkeypatch)
    assert await async_setup_component(
        hass, "http", {"http": {"server_port": unused_tcp_port}}
    )
    assert await async_setup_component(hass, "frontend", {})
    lovelace_data = hass.data["lovelace"]
    collection = dashboard_storage._lovelace_dashboards_collection(hass, lovelace_data)
    dashboards = dashboard_storage._lovelace_dashboards(lovelace_data)
    assert collection is not None and dashboards is not None
    assert not [
        item
        for item in collection.async_items()
        if item["url_path"] == DASHBOARD_URL_PATH
    ]

    user_item = await collection.async_create_item(
        {
            "url_path": DASHBOARD_URL_PATH,
            "mode": "storage",
            "title": "My personal dashboard",
            "show_in_sidebar": True,
        }
    )
    await collection.store._async_callback_delayed_write()
    assert any(
        row["title"] == "My personal dashboard"
        for row in (await Store(hass, 1, "lovelace_dashboards").async_load())["items"]
        if row["id"] == user_item["id"]
    )
    dashboard = dashboards[DASHBOARD_URL_PATH]
    original_views = [
        {"title": "Personal", "cards": [{"type": "markdown", "content": "Keep me"}]}
    ]
    await dashboard.async_save({"views": original_views})
    assert (await dashboard.async_load(False))["views"] == original_views
    dashboard_storage_key = f"lovelace.{user_item['id']}"
    assert (await Store(hass, 1, dashboard_storage_key).async_load())["config"][
        "views"
    ] == original_views

    entry = await _setup_analyzer(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    created = await coordinator.async_create_dashboard()
    updated_item = next(
        item for item in collection.async_items() if item["id"] == user_item["id"]
    )
    retained = await dashboards[DASHBOARD_URL_PATH].async_load(False)
    assert created["action"] == "unavailable"
    assert created["reason"] == "dashboard_not_owned"
    assert updated_item["title"] == "My personal dashboard"
    assert retained["views"] == original_views
    assert (await Store(hass, 1, dashboard_storage_key).async_load())["config"][
        "views"
    ] == original_views
    await collection.store._async_callback_delayed_write()
    saved_collection = await Store(hass, 1, "lovelace_dashboards").async_load()
    assert any(
        row["title"] == "My personal dashboard"
        for row in saved_collection["items"]
        if row["id"] == user_item["id"]
    )

    removed = await coordinator.async_remove_dashboard()
    assert removed["action"] == "unavailable"
    assert removed["reason"] == "dashboard_not_owned"
    assert [
        item
        for item in collection.async_items()
        if item["url_path"] == DASHBOARD_URL_PATH
    ]
    assert DASHBOARD_URL_PATH in dashboards
    assert (await Store(hass, 1, dashboard_storage_key).async_load())["config"][
        "views"
    ] == original_views
    await collection.store._async_callback_delayed_write()
    assert any(
        row["title"] == "My personal dashboard"
        for row in (await Store(hass, 1, "lovelace_dashboards").async_load())["items"]
        if row["id"] == user_item["id"]
    )
