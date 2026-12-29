"""Exercise the coordinator hooks with real normalized meter readings."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.circuitsetup_energy_analyzer.coordinator import (
    EnergyAnalyzerCoordinator,
)
from custom_components.circuitsetup_energy_analyzer.panel import (
    appliance_detail_payload,
)

START = datetime(2026, 1, 1, tzinfo=UTC)


def make(enabled=True, mixed=False):
    states = {}
    now = [START]

    def put(entity, value, **attrs):
        states[entity] = SimpleNamespace(
            entity_id=entity,
            state=str(value),
            attributes=attrs,
            last_updated=now[0],
        )
        return states[entity]

    class States(dict):
        def async_all(self):
            return list(self.values())

    states = States()
    put("switch.pump", "off", friendly_name="Basement pump")
    put("light.skip", "off")
    put("sensor.branch", 10, unit_of_measurement="W")
    owner = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            data={}, states=states, entity_registry=SimpleNamespace(entities={})
        ),
        entry_id="test",
        now_fn=lambda: now[0],
        options={
            "sensor_associations_enabled": enabled,
            "sensor_associations_exclude": ["light.skip"],
        },
        entry_data={
            "circuits": [
                {
                    "circuit_id": "branch",
                    "name": "Branch",
                    "mode": "mixed" if mixed else "single_phase",
                    "appliance_profile": "mixed" if mixed else "water_pump",
                    "nilm_detection_enabled": mixed,
                    "sensors": [{"entity_id": "sensor.branch", "role": "real_power"}],
                }
            ]
        },
    )
    return owner, now, put


async def learn(monkeypatch, mixed=False):
    from custom_components.circuitsetup_energy_analyzer import association_runtime

    owner, now, put = make(mixed=mixed)
    runtime = owner.associations
    listeners = {}

    def listen(hass, ids, handler):
        listeners.update(dict.fromkeys(ids, handler))
        return listeners.clear

    monkeypatch.setattr(association_runtime, "async_track_state_change_event", listen)
    store = SimpleNamespace(
        async_save=AsyncMock(), async_load=AsyncMock(return_value=None)
    )
    runtime.store = store
    await runtime.async_start()
    assert list(listeners) == ["switch.pump"]
    for second in range(720):
        now[0] = START + timedelta(seconds=second)
        active = 10 <= second % 60 < 22
        if second % 60 in (10, 22):
            old = owner.hass.states["switch.pump"]
            new = put(
                "switch.pump", "on" if active else "off", friendly_name="Basement pump"
            )
            listeners["switch.pump"](
                SimpleNamespace(
                    data={
                        "entity_id": new.entity_id,
                        "old_state": old,
                        "new_state": new,
                    }
                )
            )
        put("sensor.branch", 22 if active else 10, unit_of_measurement="W")
        await owner.async_ingest_source_update()
    await runtime.async_drain()
    assert not owner.source_updates.pending_analysis_entities
    assert not owner.store_data.nilm_appliance_assignments_by_circuit
    assert not owner.store_data.alerts
    assert store.async_save.await_count <= 1
    return owner, listeners


async def test_disabled_collects_nothing():
    owner, _, _ = make(enabled=False)
    await owner.associations.async_start()
    await owner.async_ingest_source_update()
    assert (
        owner.runtime_performance_snapshot()["sensor_associations"]["subscribed"] == 0
    )
    assert not owner.associations.rows("branch")


async def test_separate_listener_no_per_sample_storage_and_unload(monkeypatch):
    owner, listeners = await learn(monkeypatch)
    runtime = owner.associations
    (row,) = runtime.rows("branch")
    assert row["assist"] and row["matches"] == 12
    assert row["name"] == "Basement pump"
    assert row["watts"] == 12
    assert row["can_map_status"]
    diag = owner.runtime_performance_snapshot()
    assert diag["executor_execution"]["sensor_associations"]["count"] == 1
    assert diag["sensor_associations"]["queue_depth"] == 0
    await runtime.async_stop()
    assert not listeners
    assert runtime.store.async_save.await_count == 1


async def test_direct_panel_review_and_ignore_restart(monkeypatch):
    owner, _ = await learn(monkeypatch)
    runtime = owner.associations
    (row,) = appliance_detail_payload([owner], circuit_id="branch")["detail"][
        "sensor_associations"
    ]
    assert row["entity_id"] == "switch.pump"
    with pytest.raises(ValueError):
        await runtime.review("branch", "missing", "confirm")
    await runtime.review("branch", row["id"], "ignore")
    (ignored,) = runtime.rows("branch")
    assert ignored["decision"] == "ignore" and not ignored["assist"]
    await runtime.async_stop()
    runtime.store.async_load.return_value = runtime.store.async_save.await_args.args[0]
    other, _, _ = make()
    other.associations.store = runtime.store
    other._now_fn = owner._now_fn
    await other.associations.async_start()
    assert other.associations.rows("branch")[0]["decision"] == "ignore"
    await other.associations.review("branch", row["id"], "restore")
    await other.associations.review("branch", row["id"], "confirm")
    assert other.associations.rows("branch")[0]["decision"] == "confirm"
    assert "advanced_settings" not in other.options
    await other.associations.async_stop()


async def test_workspace_assist_requires_one_compatible_unreviewed_signature(
    monkeypatch,
):
    from custom_components.circuitsetup_energy_analyzer.panel_nilm import (
        async_nilm_workspace_payload,
    )

    owner, _ = await learn(monkeypatch, mixed=True)
    owner.hass.async_add_executor_job = asyncio.to_thread
    signatures = [
        {"signature_id": "on-1", "typical_watts": 12, "direction": "on"},
        {"signature_id": "on-2", "typical_watts": 95, "direction": "on"},
    ]
    owner.store_data.nilm_signatures["branch"] = signatures

    async def payload():
        return await async_nilm_workspace_payload(
            owner.hass, [owner], circuit_id="branch", entry_id="test"
        )

    data = await payload()
    (row,) = data["sensor_associations"]
    assert row["signature_id"] == "on-1"
    suggested = [
        s.get("sensor_hint") for s in data["signatures"] if s.get("sensor_hint")
    ]
    assert suggested == ["Basement pump"]
    signatures = owner.store_data.nilm_signatures["branch"]
    assert "sensor_hint" not in signatures[0]
    assert not owner.store_data.nilm_appliance_assignments_by_circuit
    signatures[1]["typical_watts"] = 13
    assert not any(s.get("sensor_hint") for s in (await payload())["signatures"])
    signatures[1]["typical_watts"] = 95
    signatures[0]["user_label"] = "My motor"
    assert not any(s.get("sensor_hint") for s in (await payload())["signatures"])
    await owner.associations.async_stop()


async def test_explicit_operating_status_confirmation_preserves_settings(monkeypatch):
    owner, _ = await learn(monkeypatch)
    runtime = owner.associations
    (row,) = runtime.rows("branch")
    await runtime.review("branch", row["id"], "map_status")
    settings = owner.options["advanced_settings"]["branch"]
    assert settings["watch_status_entity"] == "switch.pump"
    with pytest.raises(ValueError):
        await runtime.review("branch", row["id"], "map_status")
    await runtime.async_stop()


async def test_ignore_survives_minor_watt_drift_and_relearn_clears(monkeypatch):
    owner, _ = await learn(monkeypatch)
    runtime = owner.associations
    (row,) = runtime.rows("branch")
    await runtime.review("branch", row["id"], "ignore")
    t = owner.current_time().timestamp()
    for i in range(14):
        when = t + i * 60
        runtime._enqueue("signal", "switch.pump", when, True)
        runtime._enqueue("step", "branch", when, 10, 13)
        runtime._enqueue("signal", "switch.pump", when + 12, False)
        runtime._enqueue("step", "branch", when + 12, 23, -13)
    owner._now_fn = lambda: datetime.fromtimestamp(when + 30, tz=UTC)
    await runtime.async_drain()
    (updated,) = runtime.rows("branch")
    assert updated["watts"] == 13 and updated["decision"] == "ignore"
    await runtime.reset("branch")
    assert not runtime.rows("branch")
    await runtime.async_stop()


@pytest.mark.parametrize("period", [20, 120])
async def test_no_small_load_self_suppression_or_votes_during_outage(
    monkeypatch, period
):
    from custom_components.circuitsetup_energy_analyzer import association_runtime

    owner, now, put = make()
    runtime = owner.associations
    monkeypatch.setattr(
        association_runtime, "async_track_state_change_event", lambda *_: lambda: None
    )
    await runtime.async_start()
    await owner.async_ingest_source_update()
    for i in range(1, 25):
        now[0] = START + timedelta(seconds=i * period)
        put("sensor.branch", 22 if i % 2 else 10, unit_of_measurement="W")
        runtime._enqueue("signal", "switch.pump", now[0].timestamp(), bool(i % 2))
        await owner.async_ingest_source_update()
    await runtime.async_drain()
    (row,) = runtime.rows("branch")
    assert row["matches"] == 12
    put("switch.pump", "unavailable")
    assert not runtime.rows("branch")
    await runtime.async_stop()


async def test_inventory_waits_for_ha_start_and_cancels_on_unload():
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState

    owner, _, _ = make()
    callbacks = {}

    def listen(event, callback):
        callbacks[event] = callback
        return lambda: callbacks.pop(event)

    owner.hass.state = CoreState.starting
    owner.hass.bus = SimpleNamespace(async_listen_once=listen)
    runtime = owner.associations
    await runtime.async_start()
    assert EVENT_HOMEASSISTANT_STARTED in callbacks and not runtime.subscribed
    await runtime.async_stop()
    assert not callbacks


async def test_storage_failure_does_not_break_unload(monkeypatch):
    owner, listeners = await learn(monkeypatch)
    runtime = owner.associations
    runtime.store.async_save.side_effect = OSError("storage unavailable")
    await runtime.async_stop()
    assert not listeners


async def test_malformed_checkpoint_kept_for_recovery(monkeypatch):
    from custom_components.circuitsetup_energy_analyzer import association_runtime

    owner, _, _ = make()
    runtime = owner.associations
    monkeypatch.setattr(
        association_runtime, "async_track_state_change_event", lambda *_: lambda: None
    )
    store = SimpleNamespace(
        async_save=AsyncMock(),
        async_load=AsyncMock(side_effect=RuntimeError("future store version")),
    )
    runtime.store = store
    await runtime.async_start()
    assert "switch.pump" in runtime.subscribed
    await runtime.reset("branch")
    await runtime.async_stop()
    store.async_save.assert_not_awaited()


async def test_failed_confirmation_cannot_change_operating_status(monkeypatch):
    owner, _ = await learn(monkeypatch)
    runtime = owner.associations
    (row,) = runtime.rows("branch")
    runtime.store.async_save.side_effect = OSError("full")
    with pytest.raises(ValueError):
        await runtime.review("branch", row["id"], "map_status")
    assert not owner.watch._advanced("branch").get("watch_status_entity")
    runtime.store.async_save.side_effect = None
    await runtime.async_stop()


async def test_ignored_sensor_does_not_hide_second_choice(monkeypatch):
    owner, _ = await learn(monkeypatch)
    runtime = owner.associations
    runtime.subscribed |= {"switch.backup"}
    owner.hass.states["switch.backup"] = SimpleNamespace(
        entity_id="switch.backup", state="off", attributes={}
    )
    for i in range(12):
        t = START.timestamp() + i * 60
        runtime._enqueue("signal", "switch.backup", t + 3, True)
        runtime._enqueue("signal", "switch.backup", t + 15, False)
    await runtime.async_drain()
    best = runtime.rows("branch")[0]
    assert best["entity_id"] == "switch.pump"
    pump = owner.hass.states.pop("switch.pump")
    (backup,) = runtime.rows("branch")
    assert backup["entity_id"] == "switch.backup" and backup["assist"]
    owner.hass.states["switch.pump"] = pump
    await runtime.review("branch", best["id"], "ignore")
    (choice,) = [r for r in runtime.rows("branch") if r["decision"] != "ignore"]
    assert choice["entity_id"] == "switch.backup" and choice["assist"]
    await runtime.async_stop()


@pytest.mark.parametrize("timed", [False, True])
async def test_maintenance_isolates_silent_meter_and_delayed_signals(
    monkeypatch, timed
):
    from custom_components.circuitsetup_energy_analyzer import association_runtime

    owner, now, put = make()
    runtime = owner.associations
    monkeypatch.setattr(
        association_runtime, "async_track_state_change_event", lambda *_: lambda: None
    )
    monkeypatch.setattr(owner, "refresh_maintenance_expiry_listener", lambda: None)
    await runtime.async_start()
    await owner.async_ingest_source_update()
    for i in range(6):
        now[0] = START + timedelta(seconds=10 + i * 500)
        await owner.async_start_maintenance(
            "branch", duration="00:00:10" if timed else None
        )
        now[0] += timedelta(seconds=5)
        runtime._enqueue("signal", "switch.pump", now[0].timestamp(), True)
        now[0] += timedelta(seconds=5)
        if timed:
            await owner.evidence_actions.async_expire_maintenance_if_due(now[0])
        else:
            await owner.async_end_maintenance("branch")
        # First fresh report is a baseline. The second rise must not match the
        # signal from the pause, even through the delayed response window.
        for watts in (110, 160, 10):
            now[0] += timedelta(seconds=2)
            put("sensor.branch", watts, unit_of_measurement="W")
            await owner.async_ingest_source_update()
    await runtime.async_drain()
    assert [r.delta for r in runtime._model.runs["branch"]] == [50] * 6
    assert not runtime.rows("branch")
    await runtime.async_stop()

@pytest.mark.parametrize(
    "availability", ["expired", "unavailable", "unsubscribed", "outside_rank"]
)
async def test_saved_sensor_association_can_be_restored_without_current_candidate(
    monkeypatch, availability
):
    owner, _ = await learn(monkeypatch)
    runtime = owner.associations
    (row,) = runtime.rows("branch")
    token = row["id"]
    await runtime.review("branch", token, "ignore")

    if availability == "expired":
        now = owner.current_time() + timedelta(days=365)
        owner._now_fn = lambda: now
    elif availability == "unavailable":
        owner.hass.states[row["entity_id"]].state = "unavailable"
    elif availability == "unsubscribed":
        # A saved decision must survive restart even if discovery finds no sensors.
        await runtime.async_stop()
        previous_store = runtime.store
        saved_checkpoint = previous_store.async_save.await_args.args[0]
        previous_store.async_load.return_value = saved_checkpoint
        owner, _, _ = make()
        owner.hass.states.pop(row["entity_id"])
        runtime = owner.associations
        runtime.store = previous_store
        await runtime.async_start()
    else:
        (candidate,) = runtime._rows
        for i in range(16):
            entity = f"switch.other_{i}"
            owner.hass.states[entity] = SimpleNamespace(
                entity_id=entity, state="off", attributes={}
            )
            runtime.subscribed |= {entity}
            runtime._rows.append(
                {**candidate, "entity_id": entity, "watts": 50 * (i + 1)}
            )

    rows = appliance_detail_payload([owner], circuit_id="branch")["detail"][
        "sensor_associations"
    ]
    (saved,) = [item for item in rows if item.get("saved_only")]
    assert saved["id"] == token and saved["entry_id"] == owner.entry_id
    assert saved["saved_only"] and saved["decision"] == "ignore"
    assert not saved["can_map_status"] and not saved["can_reference"]
    for circuit_id, candidate_id, action in (
        ("other", token, "restore"),
        ("branch", token + "0", "restore"),
        ("branch", token, "confirm"),
        ("branch", token, "map_status"),
    ):
        with pytest.raises(ValueError, match="Invalid sensor association"):
            await runtime.review(circuit_id, candidate_id, action)

    await runtime.review("branch", token, "restore")

    assert not any(item.get("saved_only") for item in runtime.rows("branch"))
    assert runtime.store.async_save.await_args.args[0]["decisions"] == {}
    await runtime.async_stop()
