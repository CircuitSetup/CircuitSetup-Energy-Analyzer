"""Runtime contracts for passive, entry-scoped comparisons."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.circuitsetup_energy_analyzer import services
from custom_components.circuitsetup_energy_analyzer.const import DOMAIN
from custom_components.circuitsetup_energy_analyzer.coordinator import (
    EnergyAnalyzerCoordinator,
)
from custom_components.circuitsetup_energy_analyzer.panel import (
    appliance_detail_payload,
    async_set_appliance_expected_schedule,
    setup_health_payload,
)

START = datetime(2026, 12, 1, 10, tzinfo=UTC)


def make_coordinator(
    mode="single_phase", suffix="", *, profile="refrigerator", settings=None
):
    states = {}
    sensors = []
    now = [START]
    for name, value, unit, role in (
        ("active_power", 90, "W", "real_power"),
        ("power", 155, "VA", "real_power"),
        ("w", -16, "var", "real_power"),
        ("amps", 1.26, "A", "current"),
        ("power_factor", 0.58, None, "power_factor"),
    ):
        entity = f"sensor.cool{suffix}_{name}"
        sensors.append({"entity_id": entity, "role": role})
        states[entity] = SimpleNamespace(
            entity_id=entity,
            state=str(value),
            last_updated=START,
            attributes={"unit_of_measurement": unit},
        )
    config = {
        "circuit_id": "cold",
        "name": "Cold",
        "mode": mode,
        "appliance_profile": profile,
        "sensors": sensors,
    }
    return EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}, states=states),
        entry_data={
            "circuits": [config],
            "advanced_settings": {"cold": settings or {}},
        },
        now_fn=lambda: now[0],
    ), now


async def feed(coordinator, now, n):
    now[0] = START + timedelta(seconds=n * 10)
    for state in coordinator.hass.states.values():
        state.last_updated = now[0]
    await coordinator.async_ingest_source_update()


def test_guided_reassignment_repairs_legacy_role_before_saving():
    from custom_components.circuitsetup_energy_analyzer.config_flow import (
        assignment_groups_from_sources,
    )

    sensors = [
        {"entity_id": f"sensor.fridge_{suffix}", "role": "real_power"}
        for suffix in ("watts", "va", "var")
    ]
    (group,) = assignment_groups_from_sources(
        [s["entity_id"] for s in sensors],
        existing_circuits=[
            {
                "circuit_id": "fridge",
                "name": "Fridge",
                "appliance_profile": "refrigerator",
                "mode": "single_phase",
                "sensors": sensors,
            }
        ],
    )
    assert group["sensor_roles"]["sensor.fridge_va"] == "apparent_power"
    assert group["sensor_roles"]["sensor.fridge_var"] == "reactive_power"
    assert sensors[1]["role"] == "real_power"


async def test_ingest_before_latest_state_analysis_and_panel_evidence():
    c, now = make_coordinator()
    assert len(c.circuit_configs[0].sensors) == 5
    for n in range(18):
        await feed(c, now, n)
    c.refresh_source_values()
    detail = appliance_detail_payload([c], circuit_id="cold")["detail"]
    watch = detail["appliance_watch"]
    assert watch["samples_today"] == 18
    assert watch["stages_today"]["1"]["w"] == 90
    assert watch["stages_today"]["1"]["var"] == -16
    assert watch["notifications_enabled"] is False
    coverage = setup_health_payload([c])["measurement_coverage"]
    assert coverage[0]["name"] == "Cold"
    assert coverage[0]["cadence_s"] == 10
    assert "va" in coverage[0]["metrics_available"]
    assert "reference" not in watch
    assert not c.store_data.alerts


async def test_schedule_edit_preserves_unflushed_watch_and_replaces_schedule():
    c, now = make_coordinator()
    c.watch.store = AsyncMock()
    for n in range(12):
        await feed(c, now, n)
    await c.watch.async_flush(now[0], force=True)
    c.watch.store.async_load.return_value = deepcopy(
        c.watch.store.async_save.await_args.args[0]
    )
    for n in range(12, 24):
        await feed(c, now, n)
    c.started = True
    c.source_entities = ("sensor.cool_active_power", "schedule.old")
    try:
        result = await async_set_appliance_expected_schedule(
            [c],
            circuit_id="cold",
            assignment_id=None,
            values={"enabled": True, "schedule_entity_id": "schedule.new"},
        )
        assert result["status"] == "saved"
        assert c.watch.detail("cold")["samples_today"] == 24
        assert "schedule.new" in c.source_entities
        assert "schedule.old" not in c.source_entities
        assert "sensor.cool_active_power" in c.source_entities
    finally:
        await c.async_stop()


async def test_maintenance_selector_duration_expires_without_relearning(monkeypatch):
    from custom_components.circuitsetup_energy_analyzer import coordinator

    deadlines = []
    monkeypatch.setattr(
        coordinator,
        "async_track_point_in_time",
        lambda hass, handler, due: deadlines.append(due),
    )
    c, now = make_coordinator()
    c.hass.data[DOMAIN] = {"meter": c}
    c.async_relearn_baseline = AsyncMock()
    data = services.MAINTENANCE_START_SERVICE_SCHEMA(
        {
            "circuit_id": "cold",
            "duration": {"hours": 2, "minutes": 0, "seconds": 0},
            "relearn_on_end": "false",
        }
    )
    await services._dispatch_service(c.hass, "start_maintenance", data)
    assert c.evidence_actions.alerts_paused("cold")
    assert deadlines == [START + timedelta(hours=2)]
    now[0] += timedelta(hours=2)
    await c.evidence_actions.async_expire_maintenance_if_due(now[0])
    assert not c.evidence_actions.alerts_paused("cold")
    c.async_relearn_baseline.assert_not_awaited()


async def test_maintenance_string_false_does_not_erase_learning():
    c, _ = make_coordinator()
    c.hass.data[DOMAIN] = {"meter": c}
    c.async_relearn_baseline = AsyncMock()
    await c.async_start_maintenance("cold")
    await services._dispatch_service(
        c.hass, "end_maintenance", {"circuit_id": "cold", "relearn": "false"}
    )
    c.async_relearn_baseline.assert_not_awaited()


@pytest.mark.parametrize(
    "extra",
    [
        {"duration": {"hours": 0}},
        {"duration": "bad"},
        {"relearn_on_end": "invalid"},
    ],
)
async def test_invalid_maintenance_input_leaves_circuit_active(extra):
    c, _ = make_coordinator()
    c.hass.data[DOMAIN] = {"meter": c}
    with pytest.raises(services.ServiceValidationError):
        await services._dispatch_service(
            c.hass, "start_maintenance", {"circuit_id": "cold", **extra}
        )
    assert not c.evidence_actions.alerts_paused("cold")


async def test_separate_checkpoint_restart_maintenance_and_mapping_change():
    c, now = make_coordinator()
    disk = AsyncMock()
    c.watch.store = disk
    for n in range(12):
        await feed(c, now, n)
        await c.watch.async_flush(now[0])
    assert disk.async_save.await_count <= 1
    await c.watch.async_flush(now[0], force=True)
    persisted = deepcopy(disk.async_save.await_args.args[0])
    disk.async_load.return_value = persisted
    restart, restart_now = make_coordinator()
    restart.watch.store = disk
    await restart.watch.async_load(now[0])
    await feed(restart, restart_now, 11)
    assert restart.watch.detail("cold")["samples_today"] == 12
    restart.store_data.maintenance_by_circuit["cold"] = {"active": True}
    await feed(restart, restart_now, 12)
    assert restart.watch.detail("cold")["samples_today"] == 12
    assert restart.watch.detail("cold")["paused"]
    changed, _ = make_coordinator(suffix="_new")
    changed.watch.store = disk
    await changed.watch.async_load(now[0])
    assert changed.watch.detail("cold")["stage_count"] == 0
    await restart.async_relearn_baseline("cold")
    assert restart.watch.detail("cold")["stage_count"] == 0


async def test_mixed_loads_do_not_receive_appliance_health_attribution():
    c, now = make_coordinator("mixed")
    await feed(c, now, 1)
    assert c.watch.detail("cold") is None
    assert (
        "appliance_watch"
        not in appliance_detail_payload([c], circuit_id="cold")["detail"]
    )


async def test_dryer_latches_a_stage_across_restart_and_forgets_remapped_status():
    settings = {"watch_status_entity": "sensor.laundry"}
    c, now = make_coordinator(profile="dryer", settings=settings)
    disk = AsyncMock()
    c.watch.store = disk
    c.hass.states["sensor.laundry"] = SimpleNamespace(state="running", attributes={})
    for day in range(2):
        for n in range(12):
            await feed(c, now, day * 8640 + n)
        await c.watch.async_flush(now[0], force=True)
        # The open day cannot confirm its own label.
        assert "operating_patterns" not in c.watch.detail("cold")
    disk.async_load.return_value = deepcopy(disk.async_save.await_args.args[0])
    restart, clock = make_coordinator(profile="dryer", settings=settings)
    clock[0] = START + timedelta(days=2)
    restart.watch.store = disk
    await restart.watch.async_load(clock[0])
    assert restart.watch.detail("cold")["operating_patterns"] == {"1": "active"}
    # No live status source is present on restart.
    await feed(restart, clock, 2 * 8640)
    await restart.async_process_update()
    snapshot = restart.state.operating_state_snapshot_by_circuit["cold"]
    assert snapshot["operating_match"] == "active"
    await restart.async_replace_advanced_settings(
        "cold", {"watch_status_entity": "sensor.other"}
    )
    assert "operating_patterns" not in restart.watch.detail("cold")


async def test_shared_furnace_labels_fan_separately_without_exposing_direct_watch():
    settings = {
        "linked_thermostat_entities": ["climate.zone"],
        "blower_represents_gas_heat": True,
    }
    c, now = make_coordinator("mixed", profile="hvac_blower", settings=settings)
    thermostat = SimpleNamespace(state="heat", attributes={"hvac_action": "fan"})
    c.hass.states["climate.zone"] = thermostat
    for n in range(12):
        await feed(c, now, n)
    row = c.watch.trackers["cold"].today["stages"]["1"]
    assert row["idle_blocks"] == 2
    assert c.watch.detail("cold") is None
    assert not c.watch.coverage()
    await c.async_replace_advanced_settings(
        "cold", {"blower_represents_gas_heat": False}
    )
    assert "cold" not in c.watch.trackers
    await c.async_replace_advanced_settings("cold", settings)
    assert not c.watch.trackers["cold"].anchors


async def test_equipment_helper_fills_missing_furnace_action_without_overriding_it():
    settings = {
        "linked_thermostat_entities": ["climate.zone"],
        "blower_represents_gas_heat": True,
        "watch_status_entity": "binary_sensor.burner",
    }
    c, now = make_coordinator("mixed", profile="hvac_blower", settings=settings)
    thermostat = SimpleNamespace(state="heat", attributes={})
    c.hass.states.update(
        {
            "climate.zone": thermostat,
            "binary_sensor.burner": SimpleNamespace(state="on", attributes={}),
        }
    )
    for n in range(12):
        await feed(c, now, n)
    assert c.watch.trackers["cold"].today["stages"]["1"]["active_blocks"] == 2
    observations = c.context_builder.build(now[0]).thermostat_observations
    assert observations["cold|climate.zone"].action == "heating"
    thermostat.attributes["hvac_action"] = "idle"
    for n in range(12, 24):
        await feed(c, now, n)
    assert (
        c.context_builder.build(now[0])
        .thermostat_observations["cold|climate.zone"]
        .action
        == "idle"
    )
    # Conflicting readings abstain. Neither vote should increase.
    row = c.watch.trackers["cold"].today["stages"]["1"]
    assert row["active_blocks"] == 2 and "idle_blocks" not in row


async def test_dishwasher_respects_disabled_flow_and_binary_meter():
    settings = {"linked_flow_sensor_entities": ["binary_sensor.flow"]}
    c, now = make_coordinator(profile="dishwasher", settings=settings)
    c.hass.states["binary_sensor.flow"] = SimpleNamespace(state="on", attributes={})
    for n in range(6):
        await feed(c, now, n)
    row = c.watch.trackers["cold"].today["stages"]["1"]
    assert row["fill_blocks"] == 1
    assert "flow_lpm" not in row
    await c.async_replace_advanced_settings(
        "cold", {**settings, "water_flow_correlation_enabled": False}
    )
    for n in range(6, 12):
        await feed(c, now, n)
    assert "fill_blocks" not in c.watch.trackers["cold"].today["stages"]["1"]


async def test_malformed_watch_store_never_overwrites_the_original():
    c, now = make_coordinator()
    c.watch.store = AsyncMock()
    c.watch.store.async_load.return_value = ["unrecognized"]
    await c.watch.async_load(now[0])
    await feed(c, now, 1)
    await c.watch.async_flush(now[0], force=True)
    c.watch.store.async_save.assert_not_awaited()


async def test_maintenance_between_reports_and_mapping_updates_reset_evidence():
    c, now = make_coordinator()
    for n in range(12):
        await feed(c, now, n)
    await c.async_start_maintenance("cold")
    await c.async_end_maintenance("cold")
    await feed(c, now, 12)
    assert c.watch.trackers["cold"].today["excluded"]
    await c.async_replace_advanced_settings(
        "cold", {"watch_temperature_entity": "sensor.fridge_temp"}
    )
    assert c.watch.detail("cold")["stage_count"] == 0


async def test_stale_monitor_never_claims_a_current_change():
    c, now = make_coordinator()
    for n in range(12):
        await feed(c, now, n)
    c.watch.trackers["cold"].result["status"] = "possible_issue"
    now[0] += timedelta(minutes=10)
    detail = c.watch.detail("cold")
    assert detail["stale"] and detail["status"] == "learning"


async def test_split_phase_watch_needs_both_readings_aligned_for_each_role():
    sensors, states = [], {}
    for leg in ("a", "b"):
        for role, value, unit in (
            ("real_power", 90, "W"),
            ("apparent_power", 100, "VA"),
            ("reactive_power", 30, "var"),
        ):
            entity = f"sensor.dryer_{leg}_{role}"
            sensors.append({"entity_id": entity, "role": role, "leg": leg})
            states[entity] = SimpleNamespace(
                entity_id=entity,
                state=str(value),
                last_updated=START,
                attributes={"unit_of_measurement": unit},
            )
    now = [START]
    config = {
        "circuit_id": "dry",
        "name": "Dryer",
        "mode": "dual_phase",
        "appliance_profile": "dryer",
        "sensors": sensors,
    }
    c = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}, states=states),
        entry_data={"circuits": [config]},
        now_fn=lambda: now[0],
    )
    for n in range(6):
        for state in states.values():
            state.last_updated = START + timedelta(seconds=10 * n)
        now[0] = START + timedelta(seconds=10 * n + 5)
        # The older leg matches watts while the other comes from a later interval.
        states["sensor.dryer_b_reactive_power"].last_updated = now[0]
        await c.async_ingest_source_update()
    row = c.watch.detail("dry")["stages_today"]["1"]
    assert row["w"] == 180 and row["va"] == 200 and row["pf"] == 0.9
    assert "var" not in row


async def test_closed_days_learn_then_compare_and_survive_checkpoint():
    from custom_components.circuitsetup_energy_analyzer.models import SensorRole
    from custom_components.circuitsetup_energy_analyzer.normalize import (
        NormalizedCircuitSample,
    )

    c, now = make_coordinator()
    c.watch.store = AsyncMock()
    start = START.replace(hour=0)
    for day_index in range(18):
        for minute in range(1440 if day_index < 17 else 1):
            now[0] = start + timedelta(days=day_index, minutes=minute)
            c.watch.observe(
                c.circuit_configs[0],
                NormalizedCircuitSample(
                    circuit_id="cold",
                    timestamp=now[0],
                    real_power=110 if day_index >= 15 else 90,
                    source_updated_at_by_role=((SensorRole.REAL_POWER, now[0]),),
                ),
            )
        await c.watch.async_flush(now[0], force=True)
    detail = c.watch.detail("cold")
    assert detail["status"] == "watch" and detail["eligible_days"] == 17
    assert detail["metrics"][0]["recent"] == 110
    assert not c.store_data.alerts
    persisted = deepcopy(c.watch.store.async_save.await_args.args[0])
    restart, restart_now = make_coordinator()
    restart_now[0] = now[0] + timedelta(minutes=1)
    restart.watch.store = AsyncMock()
    restart.watch.store.async_load.return_value = persisted
    await restart.watch.async_load(restart_now[0])
    await feed(restart, restart_now, int((restart_now[0] - START).total_seconds() / 10))
    assert restart.watch.detail("cold")["status"] == "watch"
    assert restart.watch.detail("cold")["metrics"] == detail["metrics"]


async def test_checkpoint_with_future_date_is_preserved():
    c, now = make_coordinator()
    c.watch.store = AsyncMock()
    for n in range(12):
        await feed(c, now, n)
    await c.watch.async_flush(now[0], force=True)
    payload = deepcopy(c.watch.store.async_save.await_args.args[0])
    payload["cold"]["today"]["date"] = "2027-01-01"
    restart, restart_now = make_coordinator()
    restart.watch.store = AsyncMock()
    restart.watch.store.async_load.return_value = payload
    await restart.watch.async_load(now[0])
    await feed(restart, restart_now, 12)
    await restart.watch.async_flush(restart_now[0], force=True)
    restart.watch.store.async_save.assert_not_awaited()
