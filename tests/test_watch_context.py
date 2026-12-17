from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer import watch_context

NOW = datetime(2026, 12, 13, tzinfo=UTC)


def reading(value, unit="", age=0):
    return SimpleNamespace(
        state=str(value),
        attributes={"unit_of_measurement": unit},
        last_updated=NOW - timedelta(seconds=age),
    )


def test_explicit_context_converts_units_and_boolean_states():
    states = {
        "sensor.t": reading(32, "°F"),
        "binary_sensor.d": reading("on"),
        "sensor.p": reading(1, "bar"),
        "sensor.v": reading(2, "m³"),
        "sensor.h": reading(70, "%"),
        "binary_sensor.c": reading("off"),
        "sensor.f": reading(2, "gal/min"),
    }
    settings = dict(zip(watch_context.WATCH_CONTEXT_FIELDS, states, strict=False))
    settings["linked_flow_sensor_entities"] = ["sensor.f"]
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    result = watch_context.read_watch_context(hass, settings, NOW)
    assert result == pytest.approx(
        dict(
            temperature_c=0,
            door_open=1,
            pressure_kpa=100,
            volume_l=2000,
            humidity_pct=70,
            cycle_complete=0,
            flow_lpm=7.570823568,
        )
    )
    assert watch_context.watch_context_entities(settings) == tuple(states)


@pytest.mark.parametrize(
    "state",
    [
        reading("unknown"),
        reading("unavailable"),
        reading("nan", "°C"),
        reading(5, "°C", age=601),
        reading(5, "°C", age=-1),
        reading(5, "bogus"),
    ],
)
def test_invalid_context_is_neutral(state):
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: state))
    assert (
        watch_context.read_watch_context(
            hass, {"watch_temperature_entity": "sensor.t"}, NOW
        )
        == {}
    )


def test_unmapped_entities_are_never_inferred():
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: reading(2, "L/min")))
    assert watch_context.read_watch_context(hass, {}, NOW) == {}


def test_appliance_labels_abstain_on_stale_conflicting_and_self_references():
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitConfig,
        CircuitMode,
        SensorRef,
        SensorRole,
    )

    config = CircuitConfig(
        "ev",
        "Charger",
        ApplianceProfile.EV_CHARGER,
        CircuitMode.SINGLE_PHASE,
        sensors=(SensorRef("sensor.ct", SensorRole.REAL_POWER),),
    )
    states = {
        "sensor.ct": reading(7000, "W"),
        "sensor.power": reading(3.6, "kW"),
        "sensor.car": reading("Charging"),
    }
    hass = SimpleNamespace(states=states)
    settings = {"watch_charging_power_entity": "sensor.ct"}

    def label():
        return watch_context.activity_context(hass, settings, NOW, config)

    assert label() == {}
    settings["watch_charging_power_entity"] = "sensor.power"
    assert label() == {"activity": 1}
    settings["watch_status_entity"] = "sensor.car"
    states["sensor.car"] = reading("done")
    assert label() == {}
    states["sensor.power"] = reading(35, "kWh")
    assert label() == {"activity": 0}
    states["sensor.car"] = reading("Charging", age=601)
    assert label() == {}
    states["sensor.car"] = reading("unavailable")
    assert label() == {}


def test_appliance_operating_sensors_in_advanced_options():
    from custom_components.circuitsetup_energy_analyzer.config_flow import (
        SetupValidationError,
        _advanced_settings_from_input,
        _watch_context_fields,
    )

    for profile in ("dryer", "dishwasher", "washer", "ev_charger"):
        fields = {
            marker.schema for marker in _watch_context_fields({}, {"profile": profile})
        }
        assert "watch_status_entity" in fields
        assert ("watch_charging_power_entity" in fields) == (profile == "ev_charger")
    for entity in ("binary_sensor.running", "sensor.operation"):
        data = {"watch_status_entity": entity}
        assert _advanced_settings_from_input(data)["watch_status_entity"] == entity
    with pytest.raises(SetupValidationError):
        _advanced_settings_from_input({"watch_status_entity": "switch.dryer"})


def test_watch_mappings_validate_and_appear_only_for_relevant_profiles():
    from custom_components.circuitsetup_energy_analyzer.config_flow import (
        SetupValidationError,
        _advanced_settings_from_input,
        _watch_context_fields,
    )

    assert (
        _advanced_settings_from_input({"watch_temperature_entity": "sensor.fridge"})[
            "watch_temperature_entity"
        ]
        == "sensor.fridge"
    )
    with pytest.raises(SetupValidationError):
        _advanced_settings_from_input({"watch_door_entity": "sensor.temperature"})
    fridge = _watch_context_fields({}, {"profile": "refrigerator"})
    assert {marker.schema for marker in fridge} == {
        "watch_temperature_entity",
        "watch_door_entity",
    }
    assert _watch_context_fields({}, {"profile": "mixed"}) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submitted, expected",
    [
        ({"preset": "quiet"}, "sensor.fridge"),
        ({"watch_temperature_entity": ""}, None),
        ({"watch_settings": {"watch_temperature_entity": "sensor.new"}}, "sensor.new"),
        ({"watch_settings": {"reset_watch_settings_to_defaults": True}}, None),
        ({"reset_advanced_settings_to_defaults": True}, None),
    ],
)
async def test_mapping_survives_unrelated_save_and_can_be_cleared(submitted, expected):
    from custom_components.circuitsetup_energy_analyzer.config_flow import (
        CircuitSetupEnergyAnalyzerOptionsFlow,
    )

    entry = SimpleNamespace(
        data={
            "circuits": [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ]
        },
        options={
            "advanced_settings": {
                "fridge": {"watch_temperature_entity": "sensor.fridge"}
            }
        },
    )
    flow = CircuitSetupEnergyAnalyzerOptionsFlow(entry)
    await flow.async_step_select_advanced_circuit({"circuit_id": "fridge"})
    result = await flow.async_step_advanced_settings(submitted)
    assert result["type"] == "create_entry"
    assert (
        result["data"]["advanced_settings"]["fridge"].get("watch_temperature_entity")
        == expected
    )


def test_electrical_context_requires_power_aligned_last_updated():
    states = {
        "sensor.peak": reading(12, "A"),
        "sensor.angle": reading(0.5, "rad"),
        "sensor.harmonic": reading(0.1, "kW"),
    }
    settings = {
        "watch_peak_current_entity": "sensor.peak",
        "watch_phase_angle_entity": "sensor.angle",
        "watch_harmonic_power_entity": "sensor.harmonic",
    }
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    assert watch_context.read_watch_electrical(hass, settings, NOW) == pytest.approx(
        {"peak": 12, "phase_deg": 28.6478897565, "harmonic_w": 100}
    )
    states["sensor.peak"].last_updated = NOW - timedelta(seconds=3)
    states["sensor.peak"].last_reported = NOW
    assert "peak" not in watch_context.read_watch_electrical(hass, settings, NOW)
    assert watch_context.watch_context_entities(settings) == tuple(states)


def test_electrical_context_controls_only_direct_single_phase():
    from custom_components.circuitsetup_energy_analyzer.config_flow import (
        _watch_context_fields,
    )

    expected = {
        "watch_peak_current_entity",
        "watch_phase_angle_entity",
        "watch_harmonic_power_entity",
    }
    assert expected <= {
        m.schema
        for m in _watch_context_fields(
            {}, {"profile": "refrigerator", "mode": "single_phase"}
        )
    }
    assert not expected & {
        m.schema
        for m in _watch_context_fields(
            {}, {"profile": "refrigerator", "mode": "dual_phase"}
        )
    }


def test_electrical_signed_peak_and_harmonics_preserve_milli_units():
    states = {"sensor.p": reading(-5, "A"), "sensor.h": reading(-5.205, "mW")}
    settings = {
        "watch_peak_current_entity": "sensor.p",
        "watch_harmonic_power_entity": "sensor.h",
    }
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    assert watch_context.read_watch_electrical(hass, settings, NOW) == pytest.approx(
        {"peak": 5, "harmonic_w": -0.005205}
    )
    states["sensor.h"].attributes["unit_of_measurement"] = "MW"
    assert (
        watch_context.read_watch_electrical(hass, settings, NOW)["harmonic_w"]
        == -5205000
    )
