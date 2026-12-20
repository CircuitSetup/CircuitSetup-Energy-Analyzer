from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.recorder.db_schema import StateAttributes
from homeassistant.core import Event
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from custom_components.circuitsetup_energy_analyzer import sensor
from custom_components.circuitsetup_energy_analyzer.entity import CircuitInfo


def make_sensor(hass, key="cost_cycle"):
    coordinator = DataUpdateCoordinator(
        hass, logging.getLogger(__name__), name="test", config_entry=None
    )
    coordinator.options = {"entity_detail_level": "expert"}
    coordinator.async_set_updated_data(
        SimpleNamespace(
            cost_cycle_by_circuit={"pump": 1.25},
            cost_cycle_status_by_circuit={"pump": "actual"},
            cost_evidence_by_circuit={
                "pump": {
                    "as_of": "first",
                    "sample_count": 100,
                    "current_power_w": 0,
                    "status": "ok",
                    "cycle_cost_status": "actual",
                    "items": [{"detail": "large"}],
                    "recommendations": [{"reason": "large"}],
                    "appliance_health_evidence": {"detail": "large"},
                }
            },
        )
    )
    description = next(item for item in sensor.SENSOR_DESCRIPTIONS if item.key == key)
    entity = sensor.CircuitAnalyzerSensor(
        coordinator,
        entry_id="entry",
        circuit=CircuitInfo("pump", "Pump"),
        description=description,
    )
    entity.entity_id = "sensor.pump_cost_cycle"
    return entity, coordinator


@pytest.mark.asyncio
async def test_recorder_exclusions_apply_to_real_sensor_state(hass):
    entity, _ = make_sensor(hass)
    component = EntityComponent(
        logging.getLogger(__name__), "sensor", hass, timedelta(seconds=30)
    )
    await component.async_add_entities([entity])
    state = hass.states.get(entity.entity_id)
    assert state.attributes["as_of"] == "first"
    event = Event("state_changed", {"new_state": state})
    recorded = StateAttributes.shared_attrs_bytes_from_event(event, None).decode()
    assert '"as_of"' not in recorded
    assert '"current_power_w"' not in recorded
    assert '"sample_count"' not in recorded
    assert '"items"' not in recorded
    assert '"recommendations"' not in recorded
    assert '"appliance_health_evidence"' not in recorded
    assert '"status":"ok"' in recorded
    assert state.state == "1.25"
    await entity.async_remove()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["cost_cycle", "cost_cycle_forecast"])
async def test_incomplete_cost_cycle_clears_and_recovers_immediately(hass, key):
    entity, coordinator = make_sensor(hass, key)
    coordinator.data.cost_cycle_forecast_by_circuit = {"pump": 3.75}
    component = EntityComponent(
        logging.getLogger(__name__), "sensor", hass, timedelta(seconds=30)
    )
    await component.async_add_entities([entity])
    try:
        assert float(hass.states.get(entity.entity_id).state) > 0
        for status in ("unavailable", "actual"):
            coordinator.data.cost_cycle_status_by_circuit["pump"] = status
            coordinator.data.cost_evidence_by_circuit["pump"]["cycle_cost_status"] = (
                status
            )
            if status == "actual":
                coordinator.data.cost_cycle_by_circuit["pump"] = 0.0
                coordinator.data.cost_cycle_forecast_by_circuit["pump"] = 0.0
            coordinator.async_set_updated_data(coordinator.data)
            state = hass.states.get(entity.entity_id)
            if status == "unavailable":
                assert state.state == "unknown"
            else:
                assert float(state.state) == 0.0
    finally:
        await entity.async_remove()


@pytest.mark.asyncio
async def test_redundant_attributes_coalesce_but_cost_and_status_publish_immediately(
    hass, monkeypatch
):
    entity, coordinator = make_sensor(hass)
    clock = [100.0]
    monkeypatch.setattr(sensor, "monotonic", lambda: clock[0], raising=False)
    writes = []
    monkeypatch.setattr(
        entity, "async_write_ha_state", lambda: writes.append(entity.native_value)
    )
    entity._handle_coordinator_update()
    evidence = coordinator.data.cost_evidence_by_circuit["pump"]
    evidence["as_of"] = "second"
    entity._handle_coordinator_update()
    assert writes == [1.25]
    evidence["sample_count"] = 101
    entity._handle_coordinator_update()
    assert writes == [1.25]
    clock[0] += 60
    entity._handle_coordinator_update()
    assert writes == [1.25, 1.25]
    coordinator.data.cost_cycle_by_circuit["pump"] = 1.26
    entity._handle_coordinator_update()
    evidence["status"] = "over_budget"
    entity._handle_coordinator_update()
    evidence["active_alert_count"] = 2
    entity._handle_coordinator_update()
    coordinator.last_update_success = False
    entity._handle_coordinator_update()
    assert writes == [1.25, 1.25, 1.26, 1.26, 1.26, 1.26]


@pytest.mark.asyncio
async def test_forecast_coalesces_but_status_publishes_immediately(hass, monkeypatch):
    entity, coordinator = make_sensor(hass, "cost_cycle_forecast")
    coordinator.data.cost_cycle_forecast_by_circuit = {"pump": 2.0}
    clock = [100.0]
    monkeypatch.setattr(sensor, "monotonic", lambda: clock[0], raising=False)
    writes = []
    monkeypatch.setattr(
        entity, "async_write_ha_state", lambda: writes.append(entity.native_value)
    )
    entity._handle_coordinator_update()
    coordinator.data.cost_cycle_forecast_by_circuit["pump"] = 2.01
    entity._handle_coordinator_update()
    assert writes == [2.0]
    clock[0] += 60
    entity._handle_coordinator_update()
    assert writes == [2.0, 2.01]
    coordinator.data.cost_evidence_by_circuit["pump"]["status"] = "over_budget"
    entity._handle_coordinator_update()
    assert writes == [2.0, 2.01, 2.01]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "field"),
    [
        ("daily_energy_usage", "daily_energy_usage_by_circuit"),
        ("always_on_power", "always_on_power_w_by_circuit"),
        ("monitored_power", "monitored_power_w_by_circuit"),
    ],
)
async def test_measured_numeric_states_keep_source_update_rate(
    hass, monkeypatch, key, field
):
    entity, coordinator = make_sensor(hass, key)
    setattr(coordinator.data, field, {"pump": 1.0})
    writes = []
    monkeypatch.setattr(
        entity, "async_write_ha_state", lambda: writes.append(entity.native_value)
    )
    for value in (1.0, 1.1, 1.2):
        getattr(coordinator.data, field)["pump"] = value
        entity._handle_coordinator_update()
    assert writes == [1.0, 1.1, 1.2]


@pytest.mark.asyncio
async def test_timestamp_only_updates_do_not_republish_after_detail_interval(
    hass, monkeypatch
):
    entity, coordinator = make_sensor(hass)
    clock = [0.0]
    monkeypatch.setattr(sensor, "monotonic", lambda: clock[0])
    writes = []
    monkeypatch.setattr(
        entity, "async_write_ha_state", lambda: writes.append(entity.native_value)
    )
    for sample in range(367):
        clock[0] = sample * 10.0
        coordinator.data.cost_evidence_by_circuit["pump"]["as_of"] = str(sample)
        entity._handle_coordinator_update()
    assert writes == [1.25]
