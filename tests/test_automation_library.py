"""Exercise the pump thresholds with independent, timestamped source readings."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer import automation_library as library

START = datetime(2026, 1, 1, 12, tzinfo=UTC)


def monitor(kind="sump_pump", **options):
    return library.Monitor(kind, {"source": "sensor.input", **options})


def sample(rule, second, value, *, age=0, attrs=None, **extra):
    now = START + timedelta(seconds=second)
    states = {
        "sensor.input": SimpleNamespace(
            state=str(value),
            attributes=attrs or {},
            last_reported=now - timedelta(seconds=age),
        ),
        **{
            f"sensor.{key}": SimpleNamespace(
                state=str(reading),
                attributes={},
                last_reported=now,
            )
            for key, reading in extra.items()
        },
    }
    return rule.observe(states.get, now)


def test_sump_counts_edges_and_forgets_old_starts():
    rule = monitor()
    assert not sample(rule, 0, 0)
    for t in (1, 610, 630):
        assert not sample(rule, t, 2)
        assert not sample(rule, t + 1, 1)  # remains on in the hysteresis band
        assert not sample(rule, t + 2, 0)
    assert "3 starts" in sample(rule, 650, 2)["message"]
    assert not sample(rule, 651, 2)
    assert not sample(rule, 652, 0)
    assert not sample(rule, 653, 2)


def test_sump_run_requires_continuous_fresh_data_and_does_not_repeat():
    rule = monitor()
    assert not sample(rule, 0, 2)
    assert not sample(rule, 85, 2)
    assert not sample(rule, 120, 2, age=95)
    assert not sample(rule, 121, 2)
    assert not sample(rule, 180, 2)
    assert "2 min" in sample(rule, 241, 2)["message"]
    assert not sample(rule, 242, 2)


def test_persistent_second_run_notifies_when_the_cooldown_expires():
    rule = monitor(runtime=1, cooldown=2)
    assert not sample(rule, 0, 2)
    assert sample(rule, 60, 2)["reason"] == "run"
    assert not sample(rule, 61, 0)
    assert not sample(rule, 62, 2)
    assert not sample(rule, 122, 2)
    assert not sample(rule, 179, 2)
    assert sample(rule, 180, 2)["reason"] == "run"
    assert not sample(rule, 301, 2)


def test_adaptive_running_requires_valid_observations():
    rule = monitor(adaptive=True, activity="sensor.activity", runtime=1)
    signal = SimpleNamespace(state="on", attributes={}, last_reported=START)
    source = SimpleNamespace(state="2", attributes={})
    readings = {"sensor.input": source, "sensor.activity": signal}
    for second in (40, 100):
        source.last_reported = START + timedelta(seconds=second)
        assert not rule.observe(readings.get, source.last_reported)
    assert rule.running is None
    # Analyzer summaries only publish changes. A stable state can outlive
    # the measurement age limit while the electrical source is still fresh.
    signal.state = "Running"
    signal.attributes = {"is_running": True, "operating_state": "running"}
    assert not rule.observe(readings.get, source.last_reported)
    source.last_reported += timedelta(seconds=60)
    assert rule.observe(readings.get, source.last_reported)["reason"] == "run"
    signal.attributes["operating_state"] = "unavailable"
    assert not rule.observe(readings.get, source.last_reported)
    assert rule.running is None


def test_power_only_activity_does_not_count_as_a_pump_start_but_preserves_no_flow():
    rule = monitor(
        "pressure_pump",
        adaptive=True,
        activity="sensor.activity",
        starts=1,
        flow="sensor.flow",
        runtime=1,
        on_delay=0,
    )
    activity = SimpleNamespace(state="Idle", attributes={"is_running": False})
    readings = {
        "sensor.input": SimpleNamespace(state="200", attributes={}),
        "sensor.flow": SimpleNamespace(state="0", attributes={}),
        "sensor.activity": activity,
    }
    for t in (0, 1, 61):
        now = START + timedelta(seconds=t)
        for state in readings.values():
            state.last_reported = now
        if t:
            activity.state = "Running"
            activity.attributes = {"is_running": True, "pump_evidence": "power_only"}
        notice = rule.observe(readings.get, now)
        if t == 61:
            assert notice["reason"] == "run"
            assert notice["starts"] == 0
        else:
            assert not notice


def test_wrong_measurements_and_outages_cannot_complete_a_run():
    rule = monitor(runtime=1)
    for t in (0, 35, 70):
        assert not sample(rule, t, 100, attrs={"unit_of_measurement": "W"})
    for t in (80, 110):
        assert not sample(rule, t, 1500, attrs={"unit_of_measurement": "mA"})
    assert sample(rule, 140, 1500, attrs={"unit_of_measurement": "mA"})
    rule = monitor("finished", pause=1)
    for t, watts in ((0, 80), (60, 80), (61, "unavailable"), (62, 0), (125, 0)):
        assert not sample(rule, t, watts)


def test_flow_sensor_outage_does_not_prevent_cycling_or_imply_no_flow():
    rule = monitor(
        "pressure_pump", start=160, stop=150, starts=1, flow="sensor.flow", runtime=1
    )
    assert not sample(rule, 0, 0)
    assert not sample(rule, 1, 400)
    assert sample(rule, 3, 400)["reason"] == "cycling"
    assert not sample(rule, 33, 400, flow=0)
    assert not sample(rule, 62, 400, flow="unknown")
    assert not sample(rule, 93, 400, flow=0)
    assert sample(rule, 153, 400, flow=0)["reason"] == "run"


@pytest.mark.parametrize(
    ("entity", "reading", "expected"),
    [
        ("binary_sensor.flow", "off", True),
        ("binary_sensor.flow", "unknown", False),
        ("sensor.flow", "0", False),
    ],
)
def test_no_flow_distinguishes_event_indicators_from_meter_readings(
    entity, reading, expected
):
    rule = monitor("pressure_pump", start=160, stop=150, flow=entity)
    source = SimpleNamespace(state="200", attributes={})
    readings = {
        "sensor.input": source,
        entity: SimpleNamespace(state=reading, attributes={}, last_reported=START),
    }
    for t in range(0, 601, 30):
        source.last_reported = START + timedelta(seconds=t)
        notice = rule.observe(readings.get, source.last_reported)
        assert bool(notice) == (expected and t == 600)


def test_optional_flow_switch_must_agree_for_the_entire_no_flow_period():
    rule = monitor(
        "pressure_pump",
        start=160,
        stop=150,
        flow="sensor.flow",
        flowing="binary_sensor.flowing",
        runtime=1,
    )
    for t, state in (
        (0, "on"),
        (60, "off"),
        (90, "unavailable"),
        (120, "off"),
        (180, "off"),
    ):
        now = START + timedelta(seconds=t)
        states = {
            key: SimpleNamespace(state=value, attributes={}, last_reported=now)
            for key, value in (
                ("sensor.input", "200"),
                ("sensor.flow", "0"),
                ("binary_sensor.flowing", state),
            )
        }
        result = rule.observe(states.get, now)
        if t == 180:
            assert result["reason"] == "run"
        else:
            assert not result


def test_shared_load_requires_matching_pf_and_overlapping_no_flow():
    rule = monitor(
        "pressure_pump",
        factor="sensor.pf",
        flow="sensor.flow",
        start=160,
        stop=150,
        min_pf=0.58,
        split=230,
        upper_pf=0.62,
        bypass=300,
    )
    for t in range(0, 720, 30):
        assert not sample(rule, t, 200, pf=0.42, flow=0)
    for t in range(720, 1440, 30):
        assert not sample(rule, t, 200, pf=0.61, flow=int(t < 840))
    result = sample(rule, 1440, 200, pf=0.61, flow=0)
    assert "no measured flow" in result["message"]
    assert result["data"]["actions"][0]["uri"] == "entityId:sensor.flow"
    assert not sample(rule, 1441, 200, pf=0.61, flow=0)


def test_cycling_works_without_flow_and_filters_short_spikes():
    rule = monitor("pressure_pump", runtime=0, start=160, stop=150)
    assert not sample(rule, 0, 0)
    assert not sample(rule, 1, 500)
    assert not sample(rule, 2, 0)
    for t in range(5, 156, 30):
        assert not sample(rule, t, 500)
        notice = sample(rule, t + 2, 500)
        if t == 155:
            assert "6 starts" in notice["message"]
        else:
            assert not notice
        assert not sample(rule, t + 4, 0)
        assert not sample(rule, t + 19, 0)


@pytest.mark.parametrize("kind", ["pressure_pump", "sump_pump"])
def test_repeated_reports_and_cancelled_stops_never_manufacture_starts(kind):
    rule = monitor(
        kind,
        starts=6,
        window=5,
        runtime=0,
        on_delay=2,
        off_delay=15,
        start=160,
        stop=150,
    )
    assert not sample(rule, 0, 0)
    for run in range(6):
        t = 1 + 45 * run
        assert not sample(rule, t, 220)
        result = sample(rule, t + 2, 220)
        if run < 5:
            assert not result
        else:
            assert result["starts"] == 6
        for i in range(3, 26):
            assert not sample(rule, t + i, 0 if i % 5 == 0 else 220)
        assert not sample(rule, t + 26, 0)
        assert not sample(rule, t + 42, 0)
        if run == 1:
            assert len(rule.starts) == 2


def test_pressure_fixed_mode_needs_site_thresholds_and_stale_factor_suppresses():
    with pytest.raises(ValueError, match="threshold"):
        monitor("pressure_pump", runtime=0)
    rule = monitor(
        "pressure_pump",
        runtime=0,
        start=100,
        stop=90,
        factor="sensor.pf",
        min_pf=0.6,
        starts=1,
    )
    assert not sample(rule, 0, 0, pf=0.4)
    assert not sample(rule, 1, 800)
    assert not sample(rule, 3, 800)
    assert not sample(rule, 5, 800, pf=0.8)


def test_adaptive_does_not_treat_shared_background_as_pump_runtime():
    rule = monitor(
        "pressure_pump",
        adaptive=True,
        activity="sensor.activity",
        flow="sensor.flow",
        runtime=1,
    )
    for second in (0, 31, 62, 93):
        states = {
            key: SimpleNamespace(
                state=value,
                attributes=attrs,
                last_reported=START + timedelta(seconds=second),
            )
            for key, value, attrs in (
                ("sensor.input", "800", {}),
                ("sensor.flow", "0", {}),
                (
                    "sensor.activity",
                    "Running",
                    {"is_running": True, "pump_evidence": "background"},
                ),
            )
        }
        assert not rule.observe(states.get, START + timedelta(seconds=second))


def test_rejects_unsafe_or_inconsistent_settings():
    for options in (
        {"runtime": -1},
        {"starts": 0, "runtime": 0},
        {"stop": 1.3},
        {"source": "script.test"},
    ):
        with pytest.raises(ValueError):
            monitor(**options)
    with pytest.raises(ValueError, match="flow"):
        monitor("pressure_pump")


def test_adaptive_ignores_background_and_missing_evidence():
    rule = monitor(adaptive=True, activity="sensor.activity", starts=1)
    assert not sample(rule, 0, 2, activity="off")
    assert not sample(rule, 2, 2, activity="unavailable")
    assert not sample(rule, 4, 2, activity="on")  # no inferred start
    assert not sample(rule, 6, 2, activity="off")
    assert sample(rule, 8, 2, activity="on")["reason"] == "cycling"


@pytest.mark.parametrize(
    ("kind", "value", "settings", "reason"),
    [
        ("refrigeration", 0, {"idle": 1}, "idle"),
        ("hvac", 1200, {"runtime": 1}, "run"),
        ("water_heater", 4500, {"runtime": 1}, "run"),
        ("left_on", 50, {"runtime": 1}, "run"),
        ("power_quality", 136, {"hold": 1}, "voltage"),
        ("standby", 50, {"hold": 1, "from_hour": 0, "to_hour": 23}, "standby"),
        ("sump_pump", 0, {"rain": "sensor.rain", "rain_idle": 1}, "rain"),
    ],
)
def test_sustained_conditions(kind, value, settings, reason):
    rule = monitor(kind, **settings)
    assert not sample(rule, 0, value, rain="on")
    assert not sample(rule, 59, value, rain="on")
    assert sample(rule, 60, value, rain="on")["reason"] == reason
    assert not sample(rule, 75, value, rain="on")


@pytest.mark.parametrize("kind", ["finished", "ev_charging"])
def test_completion_ignores_pauses_and_short_charges(kind):
    rule = monitor(kind, pause=1, minimum=1)
    for t, watts in [
        (0, 0),
        (1, 3000),
        (15, 0),
        (75, 0),
        (90, 3000),
        (150, 3000),
        (151, 0),
        (190, 3000),
        (231, 0),
    ]:
        assert not sample(rule, t, watts)
    assert sample(rule, 291, 0)["reason"] == "finished"
    assert not sample(rule, 295, 0)


def test_budget_and_recovery_use_analyzer_attributes():
    budget = monitor("energy_budget", daily=10)
    assert not sample(budget, 0, "Normal", attrs={"daily_energy_usage_kwh": 8})
    assert sample(budget, 1, "High", attrs={"daily_energy_usage_kwh": 12})
    assert not sample(budget, 2, "High", attrs={"daily_energy_usage_kwh": 12})
    rule = monitor("recovery")
    assert not sample(rule, 0, "Normal", attrs={"alert_confirmed": False})
    assert not sample(rule, 1, "Warning", attrs={"alert_confirmed": True})
    assert (
        sample(rule, 2, "Normal", attrs={"alert_confirmed": False})["reason"]
        == "recovery"
    )


def test_imbalance_and_projected_budget():
    rule = monitor("power_quality", second_leg="sensor.other", hold=1)
    assert not sample(rule, 0, 114, other=126)
    assert sample(rule, 60, 114, other=126)["reason"] == "imbalance"
    rule = monitor("energy_budget", daily=0, monthly=400)
    assert sample(rule, 1, "Forecast", attrs={"billing_cycle_forecast_kwh": 410})


def test_recipient_defaults_survive_storage_and_pruning():
    from custom_components.circuitsetup_energy_analyzer.models import RetentionMode
    from custom_components.circuitsetup_energy_analyzer.storage import (
        FeatureStoreData,
        feature_store_data_from_dict,
        feature_store_data_to_dict,
        prune_events,
    )

    destinations = {"recipients": ["mobile_app_phone"], "targets": ["notify.family"]}
    data = FeatureStoreData(automation_defaults=destinations)
    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))
    assert (
        prune_events(restored, RetentionMode.STANDARD, START).automation_defaults
        == destinations
    )
    assert feature_store_data_from_dict({}).automation_defaults == {}


def test_meter_mapping_uses_registry_and_never_guesses_between_sources():
    from custom_components.circuitsetup_energy_analyzer.automation_panel import (
        circuit_choices,
    )
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitConfig,
        CircuitMode,
        SensorRef,
        SensorRole,
    )

    circuit = CircuitConfig(
        "pump",
        "Well",
        ApplianceProfile.WELL_PUMP,
        CircuitMode.SINGLE_PHASE,
        (
            SensorRef("sensor.watts", SensorRole.REAL_POWER),
            SensorRef("sensor.pf", SensorRole.POWER_FACTOR),
        ),
    )
    meter = SimpleNamespace(
        entry_id="m2",
        circuit_configs=[circuit],
        options={},
        entry_data={"rain_sensor_entity": "binary_sensor.rain"},
        hass=SimpleNamespace(states={"sensor.renamed": SimpleNamespace()}),
        associations=SimpleNamespace(rows=lambda _: []),
        settings_controller=SimpleNamespace(
            advanced_settings_for_circuit=lambda _: {
                "linked_flow_sensor_entities": ["sensor.a", "sensor.b"],
                "watch_pressure_entity": "sensor.psi",
            }
        ),
    )
    registry = SimpleNamespace(
        async_get_entity_id=lambda domain, integration, uid: {
            "m2_pump_activity_summary": "sensor.renamed",
        }.get(uid)
    )
    row = circuit_choices({"m2": meter}, "m2", registry)[0]
    assert row["kind"] == "pressure_pump"
    assert row["sources"]["activity"] == "sensor.renamed"
    assert row["activity_options"] == ["sensor.renamed"]
    assert not row["sources"].get("flow")
    assert row["sources"]["factor"] == "sensor.pf"
    assert row["sources"]["pressure"] == "sensor.psi"
    assert "entry_id=m2" in row["sources"]["link"]


def test_activity_choices_require_a_related_running_signal():
    from custom_components.circuitsetup_energy_analyzer.automation_panel import (
        circuit_choices,
    )

    circuit = SimpleNamespace(
        circuit_id="well",
        name="Pressure pump",
        appliance_profile="well_pump",
        sensors=[],
    )
    off = SimpleNamespace(state="off", attributes={})
    states = {
        "binary_sensor.well_running": off,
        "binary_sensor.pressure_pump_running": off,
        "binary_sensor.basement_motor": off,
        "binary_sensor.ignored": off,
        "binary_sensor.suggested": off,
        "binary_sensor.door": off,
        "binary_sensor.fault": SimpleNamespace(
            state="off", attributes={"device_class": "problem"}
        ),
        "sensor.custom": SimpleNamespace(
            state="Idle", attributes={"is_running": False}
        ),
        "sensor.raw_status": SimpleNamespace(state="rinsing", attributes={}),
        "switch.power": off,
    }
    associations = [
        {"entity_id": key, "decision": decision, "relationship": relationship}
        for key, decision, relationship in (
            ("binary_sensor.basement_motor", "confirm", "sustained"),
            ("binary_sensor.ignored", "ignore", "sustained"),
            ("binary_sensor.suggested", None, "sustained"),
            ("binary_sensor.door", "confirm", "associated"),
            ("binary_sensor.fault", "confirm", "sustained"),
            ("switch.power", "confirm", "sustained"),
            ("sensor.raw_status", "confirm", "sustained"),
        )
    ]
    settings = {"watch_status_entity": "sensor.custom"}
    meter = SimpleNamespace(
        entry_id="m1",
        circuit_configs=[circuit],
        options={},
        entry_data={},
        hass=SimpleNamespace(states=states),
        associations=SimpleNamespace(rows=lambda _: associations),
        settings_controller=SimpleNamespace(
            advanced_settings_for_circuit=lambda _: settings
        ),
    )
    registry = SimpleNamespace(async_get_entity_id=lambda *args: None)
    meters = {"m1": meter}
    row = circuit_choices(meters, "m1", registry)[0]
    assert not row["sources"]["activity"]  # Never auto-select a helper.
    assert row["activity_options"] == [
        "binary_sensor.basement_motor",
        "binary_sensor.pressure_pump_running",
        "binary_sensor.well_running",
        "sensor.custom",
    ]
    # Ambiguous helper names require an explicit mapping. Do not offer duplicates.
    meters["m2"] = SimpleNamespace(circuit_configs=[circuit])
    settings["watch_status_entity"] = "binary_sensor.basement_motor"
    assert circuit_choices(meters, "m1", registry)[0]["activity_options"] == [
        "binary_sensor.basement_motor"
    ]
