"""Run the bundled blueprints through Home Assistant's own trigger engine."""

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint import Blueprint, BlueprintInputs
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml_dict

from custom_components.circuitsetup_energy_analyzer.automation_library import TITLES


@pytest.fixture(autouse=True)
def component_path(monkeypatch):
    import custom_components

    monkeypatch.setattr(
        custom_components,
        "__path__",
        [str(Path(__file__).parents[1] / "custom_components")],
    )


def resolve(kind, **settings):
    path = (
        Path(__file__).parents[1]
        / "blueprints/automation/circuitsetup_energy_analyzer"
        / f"{kind}.yaml"
    )
    blueprint = Blueprint(
        load_yaml_dict(path),
        path=str(path),
        expected_domain="automation",
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    )
    inputs = BlueprintInputs(
        blueprint,
        {
            "use_blueprint": {
                "path": str(path),
                "input": {"source": "sensor.pump", **settings},
            }
        },
    )
    inputs.validate()
    return inputs.async_substitute()


def test_trigger_metadata_covers_the_bundled_automation_inputs():
    from homeassistant.helpers.selector import validate_selector

    component = (
        Path(__file__).parents[1] / "custom_components/circuitsetup_energy_analyzer"
    )
    fields = load_yaml_dict(component / "triggers.yaml")["_"]["fields"]
    translations = json.loads(
        (component / "translations/en.json").read_text(encoding="utf-8")
    )
    assert fields.keys() == translations["triggers"]["_"]["fields"].keys()
    for field in fields.values():
        validate_selector(field["selector"])
    kinds = fields["kind"]["selector"]["select"]
    assert set(kinds["options"]) == set(TITLES)
    assert translations["selector"][kinds["translation_key"]]["options"] == TITLES
    for kind in TITLES:
        trigger = resolve(kind)["triggers"][0]
        assert trigger.keys() - {"trigger"} == fields.keys()


async def test_bundled_triggers_and_delivery(hass, enable_custom_integrations):
    messages = []
    events = []

    async def record(call):
        messages.append((call.service, call.data))

    for service in ("mobile_app_first", "mobile_app_second", "send_message"):
        hass.services.async_register("notify", service, record)
    hass.bus.async_listen("analyzer_custom", events.append)
    hass.states.async_set("sensor.pump", "0", {"unit_of_measurement": "A"})
    config = resolve(
        "sump_pump",
        starts=2,
        recipients=["mobile_app_removed", "mobile_app_first", "mobile_app_second"],
        targets=["notify.family"],
        follow_up=[{"event": "analyzer_custom"}],
        link="/circuitsetup-energy-analyzer-evidence?appliance_detail=1",
    )
    assert await async_setup_component(
        hass,
        "automation",
        {"automation": [{"alias": "Pump notice", "id": "ea_pump", **config}]},
    )
    await hass.async_block_till_done()
    assert hass.states.is_state("automation.pump_notice", "on")
    for amps in ("2", "0", "3", "4"):
        hass.states.async_set("sensor.pump", amps, {"unit_of_measurement": "A"})
    # A batch of readings can be published before any event callback runs.
    await hass.async_block_till_done()
    assert [name for name, _ in messages] == [
        "mobile_app_first",
        "mobile_app_second",
        "send_message",
    ]
    assert "2 starts" in messages[0][1]["message"]
    assert messages[0][1]["data"]["actions"][0]["uri"] == "entityId:sensor.pump"
    assert messages[1][1]["data"]["clickAction"].endswith("appliance_detail=1")
    assert messages[2][1]["entity_id"] == ["notify.family"]
    assert len(events) == 1
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": "automation.pump_notice"}, blocking=True
    )
    for amps in ("0", "2", "0", "2"):
        hass.states.async_set("sensor.pump", amps)
        await hass.async_block_till_done()
    assert len(messages) == 3


async def test_pump_uses_concurrent_watts_and_power_factor_in_a_burst(
    hass, enable_custom_integrations
):
    events = []
    hass.bus.async_listen("pump_cycle", events.append)
    hass.states.async_set("sensor.pump", "0")
    hass.states.async_set("sensor.factor", "0.2")
    config = resolve(
        "pressure_pump",
        starts=1,
        runtime=0,
        start=160,
        stop=150,
        on_delay=0,
        off_delay=0,
        factor="sensor.factor",
        min_pf=0.6,
        follow_up=[{"event": "pump_cycle"}],
    )
    assert await async_setup_component(
        hass,
        "automation",
        {"automation": [{"alias": "Cycles", "id": "cycles", **config}]},
    )
    await hass.async_block_till_done()
    hass.states.async_set("sensor.pump", "200")
    hass.states.async_set("sensor.pump", "0")
    hass.states.async_set("sensor.factor", "0.8")
    await hass.async_block_till_done()
    assert not events
    hass.states.async_set("sensor.pump", "200")
    hass.states.async_set("sensor.factor", "0.2")
    await hass.async_block_till_done()
    assert len(events) == 1


async def test_debounce_deadlines_between_timer_ticks(hass, monkeypatch):
    from custom_components.circuitsetup_energy_analyzer import trigger

    callbacks = {}
    notices = []

    def subscribe(_hass, _entities, changed):
        callbacks["changed"] = changed
        return lambda: None

    async def record(data):
        notices.append(data["trigger"]["starts"])

    monkeypatch.setattr(trigger, "async_track_state_change_event", subscribe)
    hass.states.async_set("sensor.pump", "0")
    config = resolve(
        "pressure_pump",
        starts=1,
        runtime=0,
        start=160,
        stop=150,
        on_delay=2,
        off_delay=15,
        cooldown=0,
    )["triggers"][0]
    detach = await trigger.async_attach_trigger(
        hass, config, record, {"trigger_data": {}}
    )
    now = dt_util.utcnow()
    try:
        # Neither transition gets a timer tick at its exact confirmation time.
        for t, watts in ((0.1, 200), (2, 210), (2.2, 0), (17.3, 200), (19.4, 0)):
            at = now + timedelta(seconds=t)
            reading = SimpleNamespace(state=str(watts), last_reported=at, attributes={})
            callbacks["changed"](
                SimpleNamespace(
                    time_fired=at,
                    data={"entity_id": "sensor.pump", "new_state": reading},
                )
            )
        await hass.async_block_till_done()
        assert notices == [1, 2]
    finally:
        detach()


@pytest.mark.parametrize("kind", sorted(TITLES))
async def test_each_shipped_blueprint_matches_library_and_validates(
    hass, enable_custom_integrations, kind
):
    from homeassistant.components.automation.config import async_validate_config_item

    from custom_components.circuitsetup_energy_analyzer.automation_blueprints import (
        blueprint_yaml,
    )

    path = (
        Path(__file__).parents[1]
        / "blueprints/automation/circuitsetup_energy_analyzer"
        / f"{kind}.yaml"
    )
    assert path.read_text(encoding="utf-8") == blueprint_yaml(kind)
    params = (
        {"flow": "sensor.water", "start": 140, "stop": 100}
        if kind == "pressure_pump"
        else {}
    )
    await async_validate_config_item(hass, "check", resolve(kind, **params))
