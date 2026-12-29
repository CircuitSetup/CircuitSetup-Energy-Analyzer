import asyncio
import sys
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from custom_components.circuitsetup_energy_analyzer import (
    notifications as notifications_module,
)
from custom_components.circuitsetup_energy_analyzer import repairs
from custom_components.circuitsetup_energy_analyzer.const import (
    CONF_ADVANCED_SETTINGS,
    CONF_CIRCUITS,
    CONF_ENABLE_EXPERIMENTAL_NILM,
    CONF_ENTITY_DETAIL_LEVEL,
    CONF_EXPECTS_WATER_FLOW,
    CONF_FLOW_MISMATCH_THRESHOLD_MINUTES,
    CONF_KNOWN_LOAD_CIRCUITS,
    CONF_LINKED_FLOW_SENSOR_ENTITIES,
    CONF_LINKED_THERMOSTAT_ENTITIES,
    CONF_MAINS_SOURCE_ENTITIES,
    CONF_NILM_DETECTION_ENABLED,
    CONF_OUTDOOR_TEMPERATURE_ENTITY,
    CONF_RAIN_ACTIVITY_DELTA_THRESHOLD_PCT,
    CONF_RAIN_INTENSITY_ENTITY,
    CONF_RAIN_PUMP_CORRELATION_ENABLED,
    CONF_RAIN_RESPONSE_WINDOW_MINUTES,
    CONF_RAIN_SENSOR_ENTITY,
    CONF_RETENTION_MODE,
    CONF_SENSITIVITY,
    CONF_SOURCE_ENTITIES,
    CONF_THERMOSTAT_ENTITIES,
    CONF_THERMOSTAT_TEMPERATURE_SENSOR_ENTITIES,
    CONF_THERMOSTAT_TEMPERATURE_SENSOR_MAP,
    CONF_UTILITY_COMPARISON_SETTINGS,
    CONF_WATER_FLOW_CORRELATION_ENABLED,
    CONF_WATER_FLOW_SENSOR_ENTITIES,
    DOMAIN,
    ENTITY_DETAIL_EXPERT,
    EVENT_HVAC_ASSOCIATION_UPDATED,
)
from custom_components.circuitsetup_energy_analyzer.coordinator import (
    AnalyzerState,
)
from custom_components.circuitsetup_energy_analyzer.managers.state_reducer import (
    apply_state_update as _apply_state_update,
)
from custom_components.circuitsetup_energy_analyzer.models import (
    AlertEvidence,
    ApplianceProfile,
    BaselineStats,
    CircuitConfig,
    CircuitEvent,
    CircuitMode,
    CircuitSample,
    EventType,
    PowerFlowMode,
    RetentionMode,
    SensorRef,
    SensorRole,
    Severity,
)
from custom_components.circuitsetup_energy_analyzer.operating_detection import (
    OPERATING_IDLE_SAMPLE_COUNT,
    OPERATING_IDLE_UPPER_W,
    OPERATING_RUNNING_LOWER_W,
    OPERATING_RUNNING_SAMPLE_COUNT,
)
from custom_components.circuitsetup_energy_analyzer.storage import FeatureStoreData
from tests.helpers import FakeConfigEntry as _ConfigEntry


@pytest.mark.asyncio
async def test_mark_circuit_mixed_persists_cleans_saves_then_reloads() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    circuits = [
        {
            "circuit_id": "fridge",
            "name": "Fridge",
            "mode": "single_phase",
            "appliance_profile": "refrigerator",
            "sensors": [],
        }
    ]
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}), entry_data={CONF_CIRCUITS: circuits}
    )
    calls = []
    coordinator.config_entry_controller.async_update_options = AsyncMock(
        side_effect=lambda updates: calls.append(("persist", updates))
    )
    coordinator.notification_controller.async_dismiss_circuit_alert_notifications = (
        AsyncMock(side_effect=lambda circuit_id: calls.append(("dismiss", circuit_id)))
    )
    coordinator.store_persistence.clear_direct_appliance_state_for_circuit = (
        lambda circuit_id, values: calls.append(("store", circuit_id)) or True
    )
    coordinator.state_reducer.clear_direct_appliance_state = lambda state, circuit_id: (
        calls.append(("state", circuit_id)) or True
    )
    coordinator.state_reducer.refresh_recent_activity_state = lambda *args: None
    coordinator.refresh_ux_state_for_circuit = lambda *args: None
    coordinator._async_save_store = AsyncMock(
        side_effect=lambda now: calls.append(("save", now))
    )
    coordinator.config_entry_controller.async_reload = AsyncMock(
        side_effect=lambda: calls.append(("reload", None))
    )

    await coordinator.async_mark_circuit_mixed("fridge")

    assert [call[0] for call in calls] == [
        "persist",
        "dismiss",
        "store",
        "state",
        "save",
        "reload",
    ]
    assert calls[0][1][CONF_CIRCUITS][0]["mode"] == "mixed"


def _mixed_transition_coordinator(mode: str = "single_phase", *, power_flow="load"):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    circuit = {
        "circuit_id": "fridge",
        "name": "Fridge",
        "mode": mode,
        "power_flow": power_flow,
        "appliance_profile": "refrigerator",
        "sensors": [],
    }
    return EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}), entry_data={CONF_CIRCUITS: [circuit]}
    )


def _spy_mixed_transition(coordinator):
    calls = []
    coordinator.config_entry_controller.async_update_options = AsyncMock(
        side_effect=lambda updates: calls.append("persist")
    )
    coordinator.notification_controller.async_dismiss_circuit_alert_notifications = (
        AsyncMock(side_effect=lambda circuit_id: calls.append("dismiss"))
    )
    coordinator.store_persistence.clear_direct_appliance_state_for_circuit = (
        lambda circuit_id, values: calls.append("cleanup") or True
    )
    coordinator.state_reducer.clear_direct_appliance_state = lambda *args: True
    coordinator.state_reducer.refresh_recent_activity_state = lambda *args: None
    coordinator.refresh_ux_state_for_circuit = lambda *args: None
    coordinator._async_save_store = AsyncMock(
        side_effect=lambda now: calls.append("save")
    )
    coordinator.config_entry_controller.async_reload = AsyncMock(
        side_effect=lambda: calls.append("reload")
    )
    return calls


def _nilm_publication_ready_fields() -> dict[str, object]:
    session_ids = [
        "publication-session-1",
        "publication-session-2",
        "publication-session-3",
    ]
    return {
        "session_ids": session_ids,
        "confirmed_session_ids": session_ids,
        "rejected_session_ids": [],
        "feedback_evidence_score": 0.9,
        "model_fit": 0.9,
        "validation_evaluable_session_count": 3,
        "validation_precision": 1.0,
        "false_positive_rate": 0.0,
    }


def _nilm_publication_ready_sessions(assignment_id: str) -> list[dict[str, object]]:
    return [
        {
            "session_id": f"publication-session-{index}",
            "assignment_id": assignment_id,
            "start": f"2026-05-{28 + index:02d}T12:00:00+00:00",
            "end": f"2026-05-{28 + index:02d}T12:20:00+00:00",
            "ambiguous": False,
            "energy_source": "residual_trace_measured",
            "known_source_coverage_min": 1.0,
            "known_source_coverage_time_weighted": 1.0,
            "stale_subtraction_prevented_count": 0,
            "partial_residual_point_count": 0,
            "negative_residual_point_count": 0,
        }
        for index in range(1, 4)
    ]


@pytest.mark.asyncio
async def test_mark_already_mixed_cleans_saves_and_reloads_without_write() -> None:
    coordinator = _mixed_transition_coordinator("mixed")
    calls = _spy_mixed_transition(coordinator)

    await coordinator.async_mark_circuit_mixed("fridge")

    assert calls == ["dismiss", "cleanup", "save", "reload"]


@pytest.mark.asyncio
async def test_mark_mixed_persistence_failure_stops_cleanup_and_reload() -> None:
    coordinator = _mixed_transition_coordinator()
    calls = _spy_mixed_transition(coordinator)
    coordinator.config_entry_controller.async_update_options.side_effect = RuntimeError(
        "persist failed"
    )

    with pytest.raises(RuntimeError, match="persist failed"):
        await coordinator.async_mark_circuit_mixed("fridge")

    assert calls == []


@pytest.mark.asyncio
async def test_mark_mixed_cleanup_failure_reloads_then_raises_cleanup() -> None:
    coordinator = _mixed_transition_coordinator()
    calls = _spy_mixed_transition(coordinator)

    def fail_cleanup(circuit_id, values):
        calls.append("cleanup")
        raise RuntimeError("cleanup failed")

    coordinator.store_persistence.clear_direct_appliance_state_for_circuit = (
        fail_cleanup
    )

    with pytest.raises(RuntimeError, match="cleanup failed"):
        await coordinator.async_mark_circuit_mixed("fridge")

    assert calls == ["persist", "dismiss", "cleanup", "reload"]


@pytest.mark.asyncio
async def test_mark_mixed_cleanup_remains_primary_when_reload_also_fails() -> None:
    coordinator = _mixed_transition_coordinator()
    _spy_mixed_transition(coordinator)

    def fail_cleanup(circuit_id, values):
        raise RuntimeError("cleanup failed")

    coordinator.store_persistence.clear_direct_appliance_state_for_circuit = (
        fail_cleanup
    )
    coordinator.config_entry_controller.async_reload.side_effect = RuntimeError(
        "reload failed"
    )

    with pytest.raises(RuntimeError, match="cleanup failed") as raised:
        await coordinator.async_mark_circuit_mixed("fridge")

    assert str(raised.value.__cause__) == "reload failed"


@pytest.mark.asyncio
async def test_mark_mixed_reload_failure_keeps_persisted_mixed_options() -> None:
    coordinator = _mixed_transition_coordinator()
    calls = _spy_mixed_transition(coordinator)

    async def persist(updates):
        coordinator.options.update(updates)
        calls.append("persist")

    coordinator.config_entry_controller.async_update_options.side_effect = persist
    coordinator.config_entry_controller.async_reload.side_effect = RuntimeError(
        "reload failed"
    )

    with pytest.raises(RuntimeError, match="reload failed"):
        await coordinator.async_mark_circuit_mixed("fridge")

    assert coordinator.options[CONF_CIRCUITS][0]["mode"] == "mixed"
    assert "save" in calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("circuit_id", "mode", "power_flow"),
    [
        ("unknown", "single_phase", "load"),
        ("fridge", "mains_nilm", "load"),
        ("fridge", "single_phase", "generation"),
        ("fridge", "dual_phase", "load"),
    ],
)
async def test_mark_mixed_rejects_ineligible_without_side_effects(
    circuit_id, mode, power_flow
) -> None:
    coordinator = _mixed_transition_coordinator(mode, power_flow=power_flow)
    calls = _spy_mixed_transition(coordinator)

    with pytest.raises(ValueError):
        await coordinator.async_mark_circuit_mixed(circuit_id)

    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "profile"),
    [("mixed", "refrigerator"), ("single_phase", "mixed")],
    ids=("mode", "legacy_profile"),
)
async def test_start_reconciles_saved_mixed_notifications_before_saving(
    monkeypatch,
    mode,
    profile,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 31, tzinfo=UTC)
    direct = AlertEvidence(
        now, "fridge", Severity.WARNING, "direct", feature="always_on_power"
    )
    aggregate = AlertEvidence(
        now, "fridge", Severity.WARNING, "aggregate", feature="circuit_capacity"
    )
    unrelated = AlertEvidence(
        now, "washer", Severity.WARNING, "unrelated", feature="always_on_power"
    )
    direct_id = notifications_module.notification_id_for_alert(direct)
    aggregate_id = notifications_module.notification_id_for_alert(aggregate)
    unrelated_id = notifications_module.notification_id_for_alert(unrelated)
    dismissed = []

    async def dismiss(_hass, alert_id):
        dismissed.append(alert_id)

    monkeypatch.setattr(
        notifications_module, "async_dismiss_persistent_notification", dismiss
    )
    store_data = FeatureStoreData(
        baselines={"fridge:run_cycle": BaselineStats("run_cycle", 1, 1, 0, 1, 1, 1)},
        alerts=[direct, aggregate, unrelated],
        standby_by_circuit={"fridge": {"samples": []}},
        energy_usage_by_circuit={"fridge": {"days": [{"date": "2026-07-31"}]}},
        notification_delivery_state={
            key: [
                {"alert_id": direct_id},
                {"alert_id": aggregate_id},
                {"alert_id": unrelated_id},
            ]
            for key in ("deferred", "daily", "weekly")
        }
        | {"summary_recovery_alert_ids": [direct_id, aggregate_id, unrelated_id]},
    )
    store = SimpleNamespace(data=None, async_save=AsyncMock())
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": mode,
                    "appliance_profile": profile,
                    "sensors": [],
                }
            ]
        },
        store=store,
        store_data=store_data,
    )
    coordinator.source_updates.async_start = AsyncMock()

    await coordinator.async_start(())

    assert store_data.baselines == {}
    assert store_data.standby_by_circuit == {}
    assert "fridge" in store_data.energy_usage_by_circuit
    assert dismissed == [
        notifications_module.alert_persistent_notification_id(
            direct_id, coordinator.entry_id
        )
    ]
    assert [alert.feature for alert in store_data.alerts] == [
        "circuit_capacity",
        "always_on_power",
    ]
    for key in ("deferred", "daily", "weekly"):
        queued_ids = [
            item["alert_id"] for item in store_data.notification_delivery_state[key]
        ]
        assert queued_ids == [aggregate_id, unrelated_id]
    assert store_data.notification_delivery_state["summary_recovery_alert_ids"] == [
        aggregate_id,
        unrelated_id,
    ]
    store.async_save.assert_awaited_once()

    await coordinator.async_start(())
    assert dismissed == [
        notifications_module.alert_persistent_notification_id(
            direct_id, coordinator.entry_id
        )
    ]
    store.async_save.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "profile"),
    [("mixed", "refrigerator"), ("single_phase", "mixed")],
    ids=("mode", "legacy_profile"),
)
async def test_start_dismissal_failure_keeps_alert_retriable(
    monkeypatch, mode, profile
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 31, tzinfo=UTC)
    direct = AlertEvidence(
        now, "fridge", Severity.WARNING, "direct", feature="always_on_power"
    )
    direct_id = notifications_module.notification_id_for_alert(direct)

    def stored_data():
        return FeatureStoreData(
            alerts=[direct],
            notification_delivery_state={
                key: [{"alert_id": direct_id}]
                for key in ("deferred", "daily", "weekly")
            },
        )

    async def fail_dismiss(_hass, _alert_id):
        raise RuntimeError("dismiss failed")

    monkeypatch.setattr(
        notifications_module, "async_dismiss_persistent_notification", fail_dismiss
    )
    store = SimpleNamespace(data=None, async_save=AsyncMock())
    entry_data = {
        CONF_CIRCUITS: [
            {
                "circuit_id": "fridge",
                "name": "Fridge",
                "mode": mode,
                "appliance_profile": profile,
                "sensors": [],
            }
        ]
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data=entry_data,
        store=store,
        store_data=stored_data(),
    )
    coordinator.source_updates.async_start = AsyncMock()

    with pytest.raises(RuntimeError, match="dismiss failed"):
        await coordinator.async_start(())
    store.async_save.assert_not_awaited()

    dismissed = []

    async def dismiss(_hass, alert_id):
        dismissed.append(alert_id)

    monkeypatch.setattr(
        notifications_module, "async_dismiss_persistent_notification", dismiss
    )
    retry_store = SimpleNamespace(data=None, async_save=AsyncMock())
    retry = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data=entry_data,
        store=retry_store,
        store_data=stored_data(),
    )
    retry.source_updates.async_start = AsyncMock()

    await retry.async_start(())

    assert dismissed == [
        notifications_module.alert_persistent_notification_id(direct_id, retry.entry_id)
    ]
    retry_store.async_save.assert_awaited_once()


@pytest.mark.asyncio
async def test_mark_mixed_dismissal_failure_retries_after_reconstruction(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 31, tzinfo=UTC)
    direct = AlertEvidence(
        now, "fridge", Severity.WARNING, "direct", feature="always_on_power"
    )
    direct_id = notifications_module.notification_id_for_alert(direct)
    circuits = [
        {
            "circuit_id": "fridge",
            "name": "Fridge",
            "mode": "single_phase",
            "appliance_profile": "refrigerator",
            "sensors": [],
        }
    ]
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={CONF_CIRCUITS: circuits},
        store_data=FeatureStoreData(alerts=[direct]),
    )
    persisted = {}
    reloaded = []

    async def persist(updates):
        persisted.update(updates)

    async def reload():
        reloaded.append(True)

    async def fail_dismiss(_hass, _alert_id):
        raise RuntimeError("dismiss failed")

    coordinator.config_entry_controller.async_update_options = persist
    coordinator.config_entry_controller.async_reload = reload
    monkeypatch.setattr(
        notifications_module, "async_dismiss_persistent_notification", fail_dismiss
    )

    with pytest.raises(RuntimeError, match="dismiss failed"):
        await coordinator.async_mark_circuit_mixed("fridge")
    assert reloaded == [True]
    assert persisted[CONF_CIRCUITS][0]["mode"] == "mixed"

    dismissed = []

    async def dismiss(_hass, alert_id):
        dismissed.append(alert_id)

    monkeypatch.setattr(
        notifications_module, "async_dismiss_persistent_notification", dismiss
    )
    store = SimpleNamespace(data=None, async_save=AsyncMock())
    retry = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={CONF_CIRCUITS: circuits},
        options=persisted,
        store=store,
        store_data=FeatureStoreData(alerts=[direct]),
    )
    retry.source_updates.async_start = AsyncMock()

    await retry.async_start(())

    assert dismissed == [
        notifications_module.alert_persistent_notification_id(direct_id, retry.entry_id)
    ]
    store.async_save.assert_awaited_once()


@pytest.mark.asyncio
async def test_mixed_result_boundary_keeps_only_aggregate_alerts() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors import FeatureResult

    now = datetime(2026, 7, 31, tzinfo=UTC)

    def alert(feature: str) -> AlertEvidence:
        return AlertEvidence(
            timestamp=now,
            circuit_id="mixed",
            severity=Severity.WARNING,
            message=feature,
            feature=feature,
        )

    direct_cycle = alert("cycle_duration_change")
    aggregate_energy = alert("daily_energy_usage_spike")
    direct_standby = alert("always_on_power")
    aggregate_capacity = alert("circuit_capacity")
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mixed",
                    "name": "Mixed",
                    "mode": "mixed",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ]
        },
    )
    coordinator.state.learning_by_circuit["mixed"] = False
    coordinator._notify_alert = AsyncMock()

    _events, active = await coordinator.async_apply_feature_result(
        FeatureResult(
            alerts=[direct_cycle, aggregate_energy],
            preserved_alerts=[direct_standby, aggregate_capacity],
            notifications=[direct_cycle, aggregate_energy],
        )
    )

    assert {item.feature for item in active} == {
        "daily_energy_usage_spike",
        "circuit_capacity",
    }
    notified = [
        call.args[0].feature for call in coordinator._notify_alert.await_args_list
    ]
    assert notified == ["daily_energy_usage_spike"]


def test_coordinator_fires_hvac_association_revision_event_once() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    events: list[tuple[str, dict[str, object]]] = []
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            bus=SimpleNamespace(
                async_fire=lambda event_type, data: events.append((event_type, data))
            )
        ),
        entry_id="entry-1",
    )
    coordinator.state.hvac_association_revision_by_circuit["heat_pump"] = 1

    coordinator.async_set_updated_data(coordinator.state)
    coordinator.async_set_updated_data(coordinator.state)

    assert events == [(EVENT_HVAC_ASSOCIATION_UPDATED, {"entry_id": "entry-1"})]


@pytest.mark.asyncio
async def test_appliance_health_expected_feedback_suppresses_delivery() -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        alert_feedback_fingerprint,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    previous = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="efficiency_degradation",
        value_metric="energy_per_runtime_hour",
        observed_value=1.5,
        baseline_value=1.0,
        change_ratio=0.5,
    )
    repeated = AlertEvidence(
        timestamp=now + timedelta(days=1),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue again",
        feature="efficiency_degradation",
        value_metric="energy_per_runtime_hour",
        observed_value=1.52,
        baseline_value=1.0,
        change_ratio=0.52,
    )
    fingerprint = alert_feedback_fingerprint(previous)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            alert_feedback={
                fingerprint: {
                    "fingerprint": fingerprint,
                    "status": "expected",
                    "action": "expected",
                    "created_at": now.isoformat(),
                    "decided_at": now.isoformat(),
                    "expires_at": (now + timedelta(days=90)).isoformat(),
                    "circuit_id": "fridge",
                    "feature": "efficiency_degradation",
                }
            }
        ),
        now_fn=lambda: now + timedelta(days=1),
    )
    coordinator.state.learning_by_circuit["fridge"] = False

    _, active_alerts = await coordinator.async_apply_feature_result(
        FeatureResult(alerts=[repeated], notifications=[repeated])
    )

    assert active_alerts == []
    assert coordinator.store_data.alerts[0].feedback_status == "expected"


def test_appliance_health_unhelpful_feedback_raises_repetition() -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        Observation,
        alert_feedback_fingerprint_for_observation,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    observation = Observation(
        circuit_id="fridge",
        feature="efficiency_degradation",
        score=2.5,
        baseline_confidence=1.0,
        observed_at=now,
        observed_value=1.5,
        baseline_value=1.0,
        value_metric="energy_per_runtime_hour",
    )
    fingerprint = alert_feedback_fingerprint_for_observation(observation)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            alert_feedback={
                fingerprint: {
                    "fingerprint": fingerprint,
                    "status": "unhelpful",
                    "action": "unhelpful",
                    "created_at": now.isoformat(),
                    "decided_at": now.isoformat(),
                    "expires_at": (now + timedelta(days=45)).isoformat(),
                    "circuit_id": "fridge",
                    "feature": "efficiency_degradation",
                }
            }
        ),
        now_fn=lambda: now,
    )
    policy = coordinator.alert_policies.cycle_alert_policy_for_circuit("fridge")

    for index in range(4):
        assert (
            policy.observe(
                replace(
                    observation,
                    observed_at=now + timedelta(days=index),
                    observation_key=f"efficiency_degradation:2026-07-{17 + index:02d}",
                )
            )
            is None
        )
    alert = policy.observe(
        replace(
            observation,
            observed_at=now + timedelta(days=4),
            observation_key="efficiency_degradation:2026-07-21",
        )
    )

    assert alert is not None
    assert alert.adjusted_min_repeated == 5


@pytest.mark.asyncio
async def test_relearn_clears_appliance_health_state_and_policy() -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import Observation
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        now_fn=lambda: now,
    )
    coordinator.notification_controller.async_dismiss_circuit_alert_notifications = (
        AsyncMock()
    )
    coordinator.refresh_ux_state_for_circuit = lambda circuit_id, refreshed_at: None
    coordinator.async_set_updated_data = lambda state: None
    coordinator._async_save_store = AsyncMock()
    coordinator.state.appliance_health_status_by_circuit["fridge"] = (
        "possible_degradation"
    )
    coordinator.state.appliance_health_evidence_by_circuit["fridge"] = {
        "feature": "efficiency_degradation"
    }
    old_policy = coordinator.settings_controller.cycle_alert_policy_for_circuit(
        "fridge"
    )
    settings = coordinator.settings_controller
    old_short_cycle_policy = (
        settings.appliance_health_short_cycle_alert_policy_for_circuit("fridge")
    )
    old_policy.observe(
        Observation(
            circuit_id="fridge",
            feature="efficiency_degradation",
            score=2.5,
            baseline_confidence=1.0,
            observed_at=now,
        )
    )

    await coordinator.async_relearn_baseline("fridge")

    new_policy = coordinator.settings_controller.cycle_alert_policy_for_circuit(
        "fridge"
    )
    new_short_cycle_policy = (
        settings.appliance_health_short_cycle_alert_policy_for_circuit("fridge")
    )
    assert new_policy is not old_policy
    assert new_short_cycle_policy is not old_short_cycle_policy
    assert coordinator.state.appliance_health_status_by_circuit == {}
    assert coordinator.state.appliance_health_evidence_by_circuit == {}


@pytest.mark.asyncio
async def test_relearn_discards_in_flight_operating_cycle() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    started_at = datetime(2026, 8, 4, 12, 0, tzinfo=UTC)
    clock = {"now": started_at}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": circuit_id,
                    "name": circuit_id.title(),
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
                for circuit_id in ("fridge", "freezer")
            ]
        },
        now_fn=lambda: clock["now"],
    )
    coordinator.notification_controller.async_dismiss_circuit_alert_notifications = (
        AsyncMock()
    )
    coordinator.refresh_ux_state_for_circuit = lambda *_args: None
    coordinator.async_set_updated_data = lambda _state: None
    coordinator._async_save_store = AsyncMock()
    config = coordinator.circuit_registry.config_for_circuit("fridge")
    assert config is not None
    context = coordinator.context_builder.build(started_at)

    def process(seconds: int, watts: float) -> None:
        result = coordinator._event_processor.process(
            CircuitSample(
                timestamp=started_at + timedelta(seconds=seconds),
                circuit_id="fridge",
                real_power=watts,
                voltage=120.0,
            ),
            config,
            context,
        )
        coordinator.store_data.events.extend(result.events)

    for seconds in range(4):
        process(seconds, 5.0)
    process(4, 50.0)
    process(15, 55.0)
    for seconds in range(16, 19):
        process(seconds, 80.0)
    old_detector = coordinator._detectors["fridge"]
    other_detector = coordinator._detectors["freezer"]

    clock["now"] = started_at + timedelta(seconds=20)
    await coordinator.async_relearn_baseline("fridge")
    process(21, 8.0)
    process(67, 7.0)

    current_epoch_events = coordinator.processor_runtime.learning_events_since_restart(
        config,
        started_at + timedelta(seconds=67),
    )
    assert all(event.event_type is not EventType.STOP for event in current_epoch_events)
    assert coordinator._detectors["fridge"] is not old_detector
    assert coordinator._detectors["freezer"] is other_detector


@pytest.mark.asyncio
async def test_relearn_waits_for_ordinary_processor_before_clearing_baseline() -> None:
    import threading

    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors import (
        power_quality,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office",
                    "name": "Office",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [],
                }
            ]
        },
    )
    coordinator.notification_controller.async_dismiss_circuit_alert_notifications = (
        AsyncMock()
    )
    coordinator._async_save_store = AsyncMock()
    entered = threading.Event()
    release = threading.Event()

    def delayed_baseline(_sample, _config, context):
        entered.set()
        assert release.wait(5)
        context.store_data.baselines["office:real_power"] = BaselineStats(
            "real_power", 20, 100.0, 5.0, 90.0, 110.0, 1.0
        )
        return power_quality.PowerQualityResult(store_dirty=True)

    coordinator._power_quality_processor.process = delayed_baseline
    update = asyncio.create_task(coordinator.async_process_update())
    assert await asyncio.to_thread(entered.wait, 5)
    reset = asyncio.create_task(coordinator.async_relearn_baseline("office"))
    await asyncio.sleep(0.01)
    reset_waited = not reset.done()
    release.set()
    await asyncio.gather(update, reset)

    assert reset_waited
    assert "office:real_power" not in coordinator.store_data.baselines


@pytest.mark.asyncio
async def test_relearn_preserves_active_hvac_call_as_excluded_marker() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.hvac_efficiency import (
        HvacResponseEpisode,
        episode_to_dict,
    )

    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        now_fn=lambda: now,
    )
    coordinator.notification_controller.async_dismiss_circuit_alert_notifications = (
        AsyncMock()
    )
    coordinator.refresh_ux_state_for_circuit = lambda circuit_id, refreshed_at: None
    coordinator.async_set_updated_data = lambda state: None
    coordinator._async_save_store = AsyncMock()
    stream_id = "heat_pump|climate.downstairs|cooling"
    coordinator.state.hvac_current_episode_by_stream[stream_id] = episode_to_dict(
        HvacResponseEpisode(
            stream_id=stream_id,
            circuit_id="heat_pump",
            thermostat_entity_id="climate.downstairs",
            mode="cooling",
            started_at=now - timedelta(minutes=20),
            ended_at=None,
            start_temperature_f=78.0,
            target_temperature_f=72.0,
            latest_temperature_f=76.0,
            elapsed_minutes=20.0,
            active_minutes=20.0,
            outdoor_temperature_f=90.0,
            season="summer",
            weather_mode="cooling",
            temperature_bin="very_hot",
            gap_bin="5F+",
            participant_signature=("heat_pump",),
            supporting_blower_ids=(),
            complete=False,
        ),
        allow_incomplete=True,
    )

    await coordinator.async_relearn_baseline("heat_pump")

    marker = coordinator.store_data.hvac_response_history_by_stream[stream_id][0]
    assert marker["ended_at"] == now.isoformat()
    assert marker["complete"] is False
    assert marker["excluded_from_baseline"] is True
    assert coordinator.state.hvac_current_episode_by_stream == {}


@pytest.mark.asyncio
async def test_relearn_starts_fresh_cold_storage_learning_epoch() -> None:
    from custom_components.circuitsetup_energy_analyzer.cold_storage import (
        COLD_STORAGE_BASELINE_FEATURES,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.normalize import (
        NormalizedCircuitSample,
    )

    window_start = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    relearned_at = window_start + timedelta(minutes=5)
    pending = [
        {
            "timestamp": (window_start - timedelta(minutes=30 * offset)).isoformat(),
            "feature": feature,
            "value": value,
            "context": {"cold_storage_window": "prior"},
            "source": "cold_storage_signature",
        }
        for offset in range(1, 96)
        for feature, value in zip(
            COLD_STORAGE_BASELINE_FEATURES,
            (0.26, 100.0, 1.2),
            strict=True,
        )
    ]
    store_data = FeatureStoreData(
        contextual_baseline_samples_by_circuit={"fridge": pending}
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=store_data,
        now_fn=lambda: relearned_at,
    )
    coordinator.notification_controller.async_dismiss_circuit_alert_notifications = (
        AsyncMock()
    )
    coordinator.refresh_ux_state_for_circuit = lambda circuit_id, refreshed_at: None
    coordinator.async_set_updated_data = lambda state: None
    coordinator._async_save_store = AsyncMock()
    config = CircuitConfig(
        circuit_id="fridge",
        name="Basement Fridge",
        appliance_profile=ApplianceProfile.REFRIGERATOR,
        mode=CircuitMode.SINGLE_PHASE,
    )

    def process(timestamp: datetime) -> None:
        minute = timestamp.minute
        coordinator._run_cycle_processor.process(
            NormalizedCircuitSample(
                timestamp=timestamp,
                circuit_id="fridge",
                real_power=160.0 if minute % 20 == 0 else 100.0,
                current=1.9 if minute % 20 == 0 else 1.2,
                power_factor=0.86 if minute % 20 == 0 else 0.60,
            ),
            config,
            coordinator.context_builder.build(timestamp),
        )

    process(window_start)
    await coordinator.async_relearn_baseline("fridge")
    for minute in (5, 10, 15, 20, 25, 29, 30):
        process(window_start + timedelta(minutes=minute))

    assert not any(
        key.startswith("fridge:cold_storage_") for key in store_data.baselines
    )
    assert not any(
        row.get("source") == "cold_storage_signature"
        for row in store_data.contextual_baseline_samples_by_circuit.get("fridge", [])
    )

    for minute in range(35, 30 + 95 * 30 + 1, 5):
        process(window_start + timedelta(minutes=minute))

    assert not any(
        key.startswith("fridge:cold_storage_") for key in store_data.baselines
    )
    assert sum(
        row.get("source") == "cold_storage_signature"
        for row in store_data.contextual_baseline_samples_by_circuit["fridge"]
    ) == 95 * len(COLD_STORAGE_BASELINE_FEATURES)

    for minute in range(30 + 95 * 30 + 5, 30 + 96 * 30 + 1, 5):
        process(window_start + timedelta(minutes=minute))

    assert all(
        store_data.baselines[f"fridge:{feature}"].sample_count == 96
        for feature in COLD_STORAGE_BASELINE_FEATURES
    )


def test_apply_state_update_rejects_unknown_root_path() -> None:
    state = AnalyzerState()

    with pytest.raises(ValueError, match="unknown root"):
        _apply_state_update(state, ("surprise_by_circuit", "fridge"), 1.0)

    assert not hasattr(state, "surprise_by_circuit")


def test_apply_state_update_rejects_non_dict_intermediate_path() -> None:
    state = AnalyzerState()
    state.learning_by_circuit["fridge"] = True

    with pytest.raises(TypeError, match="not a mapping"):
        _apply_state_update(
            state,
            ("learning_by_circuit", "fridge", "nested"),
            False,
        )

    assert state.learning_by_circuit == {"fridge": True}


def test_apply_state_update_names_bad_intermediate_segment() -> None:
    state = AnalyzerState()
    state.learning_by_circuit["fridge"] = True

    with pytest.raises(TypeError, match="fridge"):
        _apply_state_update(
            state,
            ("learning_by_circuit", "fridge", "nested", "leaf"),
            False,
        )


def test_apply_state_update_rejects_root_replacement() -> None:
    state = AnalyzerState()

    with pytest.raises(ValueError, match="destination key"):
        _apply_state_update(state, ("learning_by_circuit",), {"fridge": True})

    assert state.learning_by_circuit == {}


def test_apply_state_update_allows_known_state_dictionary_root() -> None:
    state = AnalyzerState()

    _apply_state_update(state, ("learning_by_circuit", "fridge"), True)

    assert state.learning_by_circuit == {"fridge": True}


def _settings_recommendation(advisor: Any, **overrides: Any) -> Any:
    values = {
        "recommendation_id": "hvac:daily_spike_ratio:v1",
        "unique_key": "hvac:daily_spike_ratio",
        "circuit_id": "hvac",
        "circuit_name": "HVAC",
        "setting_key": "daily_spike_ratio",
        "setting_label": "Daily Spike Ratio",
        "current_value": 0.25,
        "suggested_value": 0.3,
        "unit": "ratio",
        "feature": "energy_usage_spikes",
        "group": "Energy Usage",
        "confidence": 0.78,
        "reason": "Observed 7 complete days of energy usage.",
        "evidence": {"observed_days": 7, "p95_daily_kwh": 9.8},
        "apply_payload": {"daily_spike_ratio": 0.3},
        "status": advisor.RecommendationStatus.PENDING,
        "created_at": datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        "expires_at": datetime(2099, 7, 2, 12, 0, tzinfo=UTC),
    }
    values.update(overrides)
    return advisor.SettingRecommendation(**values)


def _hass_with_states(
    states: dict[str, Any],
    *,
    now: datetime,
) -> SimpleNamespace:
    class FakeStates:
        def get(self, entity_id: str) -> Any:
            value = states.get(entity_id)
            if value is None:
                return None
            if isinstance(value, SimpleNamespace):
                return value
            if isinstance(value, tuple):
                state, changed_minutes, *rest = value
                return SimpleNamespace(
                    state=str(state),
                    attributes=rest[0] if rest else {},
                    last_changed=now - timedelta(minutes=changed_minutes),
                    last_updated=now,
                )
            return SimpleNamespace(
                state=str(value),
                attributes={},
                last_changed=now,
                last_updated=now,
            )

    return SimpleNamespace(states=FakeStates(), config=SimpleNamespace())


def _completed_learning_events(
    circuit_id: str,
    now: datetime,
) -> list[CircuitEvent]:
    started_at = now - timedelta(days=8)
    return [
        CircuitEvent(started_at, circuit_id, EventType.START),
        CircuitEvent(started_at + timedelta(minutes=5), circuit_id, EventType.STOP),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("cycles, linked", [(1, True), (2, True), (2, False)])
async def test_shared_pump_background_survives_restart_and_no_flow_still_warns(
    monkeypatch,
    cycles,
    linked,
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.sensor import (
        activity_summary_attributes,
        activity_summary_value,
    )
    from custom_components.circuitsetup_energy_analyzer.storage import (
        feature_store_data_from_dict,
        feature_store_data_to_dict,
    )

    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    entry = {
        CONF_CIRCUITS: [
            {
                "circuit_id": "pump",
                "name": "Pressure pump",
                "appliance_profile": "water_pump",
                "mode": "single_phase",
                "sensors": [
                    {"entity_id": f"sensor.{role}", "role": role}
                    for role in ("real_power", "power_factor", "reactive_power")
                ],
            }
        ],
        CONF_WATER_FLOW_SENSOR_ENTITIES: ["sensor.flow"],
        CONF_ADVANCED_SETTINGS: {
            "pump": {
                CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                CONF_LINKED_FLOW_SENSOR_ENTITIES: ["sensor.flow"] if linked else [],
                "watch_pressure_entity": "sensor.pressure",
                CONF_FLOW_MISMATCH_THRESHOLD_MINUTES: 5,
            }
        },
    }
    store = FeatureStoreData(
        water_context_history_by_circuit={
            "pump": [
                {
                    "timestamp": (now - timedelta(days=i)).isoformat(),
                    "flow_status": "normal",
                }
                for i in range(1, 13)
            ],
        }
    )
    for index in range(16):
        start = now - timedelta(days=2) + timedelta(minutes=index * 35)
        store.events.extend(
            [
                CircuitEvent(start, "pump", EventType.START),
                # Other runs resembled today's residual in watts and power factor.
                CircuitEvent(
                    start + timedelta(minutes=5),
                    "pump",
                    EventType.STOP,
                    features={
                        "pump_running_w": 190,
                        "pump_running_pf": 0.52,
                        "pump_running_var": 290,
                    },
                ),
            ]
        )
    notify = AsyncMock()
    monkeypatch.setattr(notifications_module, "async_create_alert_notification", notify)

    def build(data):
        return EnergyAnalyzerCoordinator(
            _hass_with_states({}, now=now),
            entry_data=entry,
            store_data=data,
            now_fn=lambda: now,
        )

    last_flow = None
    changed = now

    async def feed(watts, pf, var, flow, count):
        nonlocal now, last_flow, changed
        for _ in range(count):
            now += timedelta(minutes=1)
            if flow != last_flow:
                last_flow, changed = flow, now
            states = {
                "sensor.real_power": watts,
                "sensor.power_factor": pf,
                "sensor.reactive_power": var,
                "sensor.flow": (flow, (now - changed).total_seconds() / 60),
                "sensor.pressure": (
                    52 if flow else 60,
                    0,
                    {"unit_of_measurement": "psi"},
                ),
            }
            coordinator.hass.states = _hass_with_states(states, now=now).states
            await coordinator.async_process_update()

    coordinator = build(store)
    await feed(50, 0.75, 16, 0, 2)
    for _ in range(cycles):
        await feed(410, 0.81, 279, 5, 6)
        await feed(177, 0.50, 296, 0, 8)
    assert (
        coordinator.state.run_cycle_runtime_seconds_by_circuit["pump"] == 360 * cycles
    )
    assert coordinator.state.run_cycle_count_by_circuit["pump"] == cycles
    assert "incident" not in store.pump_incidents_by_circuit["pump"]
    assert (
        sum(
            event.features.get("pump_water_support")
            == ("both" if linked else "pressure")
            for event in store.events
        )
        == cycles
    )

    coordinator = build(feature_store_data_from_dict(feature_store_data_to_dict(store)))
    await feed(177, 0.50, 296, 0, 2)
    assert activity_summary_value(coordinator.state, "pump") == "Circuit active"
    await feed(118, 0.84, 65, 0, 10)
    state = coordinator.state
    assert activity_summary_value(state, "pump") == "Circuit active"
    assert not activity_summary_attributes(state, "pump")["is_running"]
    assert state.water_flow_context_by_circuit["pump"]["status"] == "normal"
    assert state.run_cycle_count_by_circuit["pump"] == cycles
    assert not any(
        call.args[1].feature == "pump_incident_opened"
        for call in notify.await_args_list
    )

    await feed(410, 0.81, 279, 0, 10)
    assert activity_summary_value(state, "pump") == "Running"
    evidence = state.water_flow_context_by_circuit["pump"]
    assert evidence["status"] == "possible_load_without_flow", evidence
    expected = (
        "match the pump's running pattern"
        if cycles == 1
        else "supported by pressure or flow"
    )
    assert expected in evidence["friendly_summary"]
    notices = [
        call.args[1]
        for call in notify.await_args_list
        if call.args[1].feature == "pump_incident_opened"
    ]
    assert len(notices) == 1
    assert expected in notices[0].message
    assert "flow reads zero" in notices[0].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile", ["water_pump", "well_pump", "sump_pump", "pool_pump"]
)
async def test_pump_circuit_incident_delivers_only_open_and_clear(monkeypatch, profile):
    from custom_components.circuitsetup_energy_analyzer.appliance_detail import (
        appliance_detail_for_circuit,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    start = datetime(2026, 11, 30, 20, tzinfo=UTC)
    now = start
    states = {
        "sensor.pump_w": 0,
        "sensor.flow": "unavailable",
        "binary_sensor.basement": (
            "off",
            0,
            {"friendly_name": "Basement leak contact"},
        ),
    }
    binary_flows = {
        "binary_sensor.stale_flow": ("on", start - timedelta(hours=2)),
        "binary_sensor.future_flow": ("off", start + timedelta(hours=2)),
    }
    for entity_id, (value, reported) in binary_flows.items():
        states[entity_id] = SimpleNamespace(
            state=value, attributes={}, last_reported=reported, last_updated=start
        )
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(states, now=now),
        now_fn=lambda: now,
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "pump",
                    "name": "Well pump",
                    "appliance_profile": profile,
                    "mode": "single_phase",
                    "sensors": [{"entity_id": "sensor.pump_w", "role": "real_power"}],
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: [
                "sensor.house_flow"
                if profile in {"sump_pump", "pool_pump"}
                else "sensor.flow",
                *binary_flows,
            ],
            CONF_ADVANCED_SETTINGS: {
                "pump": {
                    "linked_leak_contacts": ["binary_sensor.basement"],
                    "linked_flow_sensor_entities": (
                        ["sensor.flow"] if profile == "sump_pump" else []
                    ),
                }
            },
        },
    )
    for cycle in range(16):
        began = start - timedelta(days=2) + timedelta(minutes=cycle * 35)
        coordinator.store_data.events.extend(
            [
                CircuitEvent(began, "pump", EventType.START),
                CircuitEvent(
                    began + timedelta(minutes=10),
                    "pump",
                    EventType.STOP,
                    features={"operating_running_lower_w": 740.0},
                ),
            ]
        )
    notify = AsyncMock()
    monkeypatch.setattr(notifications_module, "async_create_alert_notification", notify)
    for minute in range(60):
        now = start + timedelta(minutes=minute)
        states["sensor.pump_w"] = 155 if 1 <= minute < 52 else 0
        states["sensor.house_flow"] = 9
        if minute == 50:
            states["sensor.flow"] = (1.5, 0, {"unit_of_measurement": "gal/min"})
        coordinator.hass.states = _hass_with_states(states, now=now).states
        await coordinator.async_process_update()
    delivered = [
        call.args[1]
        for call in notify.await_args_list
        if call.args[1].feature.startswith("pump_incident_")
    ]
    assert [notice.feature for notice in delivered] == [
        "pump_incident_opened",
        "pump_incident_cleared",
    ]
    assert (
        "Water flow is unavailable. Basement leak contact is dry."
        in delivered[0].message
    )
    assert ("Water flow was observed" in delivered[1].message) is (
        profile != "pool_pump"
    )
    assert "typically runs for 10 min" in delivered[0].message
    assert "Wattage suggests pump activity" in delivered[0].message
    assert "below this pump circuit's learned running range" in delivered[0].message
    assert "740 W" in delivered[0].message
    detail = appliance_detail_for_circuit(coordinator, "pump").as_dict()
    timeline = detail["pump_incidents"][0]["timeline"]
    assert [row["phase"] for row in timeline if "phase" in row] == ["opened", "cleared"]
    if profile == "pool_pump":
        assert all(row["flow"] is None and not row["flow_readings"] for row in timeline)
    else:
        assert any(
            row["flow_readings"]["sensor.flow"]["value"] == 1.5 for row in timeline
        )
    if profile in {"water_pump", "well_pump"}:
        for row in timeline:
            assert all(
                row["flow_readings"][key]["active"] is None for key in binary_flows
            )


def _learned_real_power_baselines(
    circuit_id: str,
    real_power_w: float,
) -> dict[str, BaselineStats]:
    return {
        f"{circuit_id}:real_power": BaselineStats(
            feature="real_power",
            sample_count=20,
            median=real_power_w,
            mad=max(abs(real_power_w) * 0.05, 1.0),
            p10=real_power_w * 0.9,
            p90=real_power_w * 1.1,
            confidence=1.0,
        )
    }


def _completed_energy_learning_history(
    circuit_id: str,
    now: datetime,
    *,
    last_energy_kwh: float = 0.0,
) -> dict[str, dict[str, object]]:
    return {
        circuit_id: {
            "last_energy_kwh": last_energy_kwh,
            "last_sample_at": (now - timedelta(minutes=5)).isoformat(),
            "days": [
                {
                    "date": (now.date() - timedelta(days=offset)).isoformat(),
                    "usage_kwh": 100.0,
                    "complete": True,
                }
                for offset in range(1, 31)
            ],
        }
    }


@pytest.mark.asyncio
async def test_process_update_passes_prior_learning_state_to_lifecycle_controller() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"sensor.fridge_power": 0}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                        },
                    ],
                },
            ],
        },
        store_data=FeatureStoreData(),
        now_fn=lambda: now,
    )
    coordinator.state.learning_by_circuit["fridge"] = True
    coordinator.notification_controller.async_notify_learning_transitions = AsyncMock()

    await coordinator.async_process_update()

    coordinator.notification_controller.async_notify_learning_transitions.assert_awaited_once_with(
        {"fridge": True},
        now,
    )


@pytest.mark.asyncio
async def test_process_update_promotes_new_expected_schedule_alerts(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 7, 13, 12, 0, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="pool_pump",
        severity=Severity.WARNING,
        message="Missed three expected windows.",
        feature="expected_schedule_missed",
        repeated_count=3,
    )
    calls: list[datetime] = []
    notifications: list[AlertEvidence] = []

    def refresh(coordinator, timestamp):
        del coordinator
        calls.append(timestamp)
        return [alert]

    async def notify(hass, alert_to_create, **kwargs) -> None:
        del hass, kwargs
        notifications.append(alert_to_create)

    monkeypatch.setattr(
        coordinator_module,
        "refresh_expected_schedule_contexts",
        refresh,
        raising=False,
    )
    monkeypatch.setattr(notifications_module, "async_create_alert_notification", notify)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(get=lambda entity_id: None),
            data={},
            config=SimpleNamespace(time_zone="UTC"),
        ),
        store_data=FeatureStoreData(),
        now_fn=lambda: now,
    )

    coordinator.state.learning_by_circuit["pool_pump"] = False
    await coordinator.async_process_update()

    assert calls == [now]
    assert alert in coordinator.store_data.alerts
    assert notifications == [alert]


def test_process_events_into_state_tracks_latest_event_per_circuit() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        AnalyzerState,
        process_events_into_state,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    first = CircuitEvent(
        timestamp=now,
        circuit_id="fridge",
        event_type=EventType.START,
        features={"startup_power_w": 422.0},
    )
    later = CircuitEvent(
        timestamp=now + timedelta(minutes=8),
        circuit_id="fridge",
        event_type=EventType.STOP,
        severity=Severity.INFO,
        features={"run_duration_s": 480.0},
    )
    other = CircuitEvent(
        timestamp=now + timedelta(minutes=2),
        circuit_id="well_pump",
        event_type=EventType.VOLTAGE_SAG,
        severity=Severity.WARNING,
        features={"sag_ratio": 0.11},
    )

    state = process_events_into_state(AnalyzerState(), [later, first, other], [])

    assert state.last_event_by_circuit == {
        "fridge": later,
        "well_pump": other,
    }


def test_power_transition_does_not_replace_lifecycle_last_event() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        AnalyzerState,
        process_events_into_state,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    start = CircuitEvent(timestamp=now, circuit_id="fridge", event_type=EventType.START)
    step = CircuitEvent(
        timestamp=now + timedelta(minutes=2),
        circuit_id="fridge",
        event_type=EventType.POWER_TRANSITION,
        features={"transition_delta_w": 400.0},
    )

    state = process_events_into_state(AnalyzerState(), [start, step], [])

    assert state.last_event_by_circuit["fridge"] is start


def test_process_events_into_state_uses_strongest_absolute_alert_change_ratio() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        AnalyzerState,
        process_events_into_state,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    weaker = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Cycle is longer than learned baseline",
        feature="cycle_duration_s",
        observed_value=420.0,
        baseline_value=360.0,
        change_ratio=0.1667,
    )
    stronger_negative = AlertEvidence(
        timestamp=now + timedelta(minutes=5),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Startup power dropped from learned baseline",
        feature="startup_power_w",
        observed_value=250.0,
        baseline_value=500.0,
        change_ratio=-0.5,
    )

    state = process_events_into_state(
        AnalyzerState(),
        [],
        [weaker, stronger_negative],
    )

    assert state.active_alerts_by_circuit == {
        "fridge": [weaker, stronger_negative],
    }
    assert state.anomaly_score_by_circuit == {"fridge": 0.5}


def test_process_events_into_state_replaces_active_alert_set() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        AnalyzerState,
        process_events_into_state,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    old_alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Old active alert",
        change_ratio=0.4,
    )
    last_event = CircuitEvent(
        timestamp=now,
        circuit_id="fridge",
        event_type=EventType.START,
    )
    state = AnalyzerState(
        last_event_by_circuit={"fridge": last_event},
        active_alerts_by_circuit={"fridge": [old_alert]},
        anomaly_score_by_circuit={"fridge": 0.4},
    )

    updated = process_events_into_state(state, [], [])

    assert updated.active_alerts_by_circuit == {}
    assert updated.anomaly_score_by_circuit == {"fridge": 0.0}


def test_processing_context_uses_home_assistant_time_zone() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    hass = SimpleNamespace(
        data={DOMAIN: {}},
        config=SimpleNamespace(time_zone="America/New_York"),
    )
    coordinator = EnergyAnalyzerCoordinator(
        hass,
        entry_data={},
        store_data=FeatureStoreData(),
        now_fn=lambda: now,
    )

    context = coordinator.context_builder.build(now)

    assert context.time_zone == "America/New_York"


def test_coordinator_refreshes_rain_pump_context_from_rain_and_hvac() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(
            {
                "binary_sensor.rain": "on",
                "sensor.precipitation_rate": "0.35",
            },
            now=now,
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "appliance_profile": "sump_pump",
                    "mode": "single_phase",
                },
                {
                    "circuit_id": "hvac",
                    "name": "HVAC Compressor",
                    "appliance_profile": "hvac_compressor",
                    "mode": "dual_phase",
                },
            ],
            CONF_RAIN_SENSOR_ENTITY: "binary_sensor.rain",
            CONF_RAIN_INTENSITY_ENTITY: "sensor.precipitation_rate",
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {
                    CONF_RAIN_PUMP_CORRELATION_ENABLED: True,
                    CONF_RAIN_ACTIVITY_DELTA_THRESHOLD_PCT: 25.0,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["sump_pump"] = 27 * 60
    coordinator.state.run_cycle_runtime_seconds_by_circuit["hvac"] = 32 * 60
    coordinator.state.run_cycle_duty_cycle_by_circuit["hvac"] = 55.0

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.rain_pump_context_by_circuit["sump_pump"]
    assert evidence["status"] == "weather_explained"
    assert evidence["expected_runtime_minutes"] == pytest.approx(26.8)
    assert evidence["hvac_compressor_runtime_minutes"] == 32.0


def test_coordinator_normalizes_rain_intensity_units_to_mm_per_hour() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str) -> Any:
            values = {
                "binary_sensor.rain": ("on", {}),
                "sensor.precipitation_rate": (
                    "0.02",
                    {"unit_of_measurement": "in/h"},
                ),
            }
            value = values.get(entity_id)
            if value is None:
                return None
            state, attributes = value
            return SimpleNamespace(
                state=state,
                attributes=attributes,
                last_changed=now,
                last_updated=now,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), config=SimpleNamespace()),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "appliance_profile": "sump_pump",
                    "mode": "single_phase",
                }
            ],
            CONF_RAIN_SENSOR_ENTITY: "binary_sensor.rain",
            CONF_RAIN_INTENSITY_ENTITY: "sensor.precipitation_rate",
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {CONF_RAIN_PUMP_CORRELATION_ENABLED: True}
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["sump_pump"] = 18 * 60

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.rain_pump_context_by_circuit["sump_pump"]
    assert evidence["rain_intensity_per_hour"] == 0.02
    assert evidence["rain_intensity_unit"] == "in/h"
    assert evidence["rain_intensity_mm_per_hour"] == pytest.approx(0.508)
    assert evidence["rain_intensity_bin"] == "heavy"
    assert evidence["baseline_context"] == "heavy_rain, heavy"
    assert evidence["rain_context_issues"] == []


def test_coordinator_uses_weather_entity_and_outdoor_humidity_for_sump_context() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    weather_attributes = {
        "temperature": 84,
        "temperature_unit": "°F",
        "humidity": 85,
        "precipitation": 0.1,
        "precipitation_unit": "in/h",
    }
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(
            {"weather.home": ("rainy", 0, weather_attributes)},
            now=now,
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "appliance_profile": "sump_pump",
                    "mode": "single_phase",
                },
                {
                    "circuit_id": "hvac",
                    "name": "Air Conditioner",
                    "appliance_profile": "hvac_compressor",
                    "mode": "single_phase",
                },
            ],
            CONF_RAIN_SENSOR_ENTITY: "weather.home",
            CONF_OUTDOOR_TEMPERATURE_ENTITY: "weather.home",
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {CONF_RAIN_PUMP_CORRELATION_ENABLED: True}
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["sump_pump"] = 20 * 60
    coordinator.state.run_cycle_runtime_seconds_by_circuit["hvac"] = 60 * 60
    coordinator.state.run_cycle_duty_cycle_by_circuit["hvac"] = 50.0

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.rain_pump_context_by_circuit["sump_pump"]
    assert evidence["rain_sensor_active"] is True
    assert evidence["rain_intensity_per_hour"] == 0.1
    assert evidence["rain_intensity_unit"] == "in/h"
    assert evidence["outdoor_temperature_f"] == 84.0
    assert evidence["temperature_bin"] == "hot"
    assert evidence["outdoor_humidity_percent"] == 85.0
    assert evidence["outdoor_humidity_bin"] == "very_humid"
    assert "outdoor_temperature" in evidence["contributing_factors"]
    assert "outdoor_humidity" in evidence["contributing_factors"]


def test_coordinator_honors_rain_response_window_after_rain_stops() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    states = {"binary_sensor.rain": "on"}
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(states, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "appliance_profile": "sump_pump",
                    "mode": "single_phase",
                }
            ],
            CONF_RAIN_SENSOR_ENTITY: "binary_sensor.rain",
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {
                    CONF_RAIN_PUMP_CORRELATION_ENABLED: True,
                    CONF_RAIN_RESPONSE_WINDOW_MINUTES: 60,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["sump_pump"] = 18 * 60
    started_at = now - timedelta(minutes=30)

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        started_at,
    )
    states["binary_sensor.rain"] = "off"

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.rain_pump_context_by_circuit["sump_pump"]
    assert evidence["rain_sensor_active"] is False
    assert evidence["rain_response_active"] is True
    assert evidence["rain_last_active_at"] == now.isoformat()
    assert evidence["status"] == "rain_explained"

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now + timedelta(minutes=59),
    )

    assert (
        coordinator.state.rain_pump_context_by_circuit["sump_pump"][
            "rain_response_active"
        ]
        is True
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now + timedelta(minutes=61),
    )

    assert (
        coordinator.state.rain_pump_context_by_circuit["sump_pump"][
            "rain_response_active"
        ]
        is False
    )


def test_coordinator_does_not_extend_rain_window_for_ambiguous_rain() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    states = {
        "binary_sensor.rain": "on",
        "sensor.precipitation_rate": "0",
    }
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(states, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "appliance_profile": "sump_pump",
                    "mode": "single_phase",
                }
            ],
            CONF_RAIN_SENSOR_ENTITY: "binary_sensor.rain",
            CONF_RAIN_INTENSITY_ENTITY: "sensor.precipitation_rate",
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {
                    CONF_RAIN_PUMP_CORRELATION_ENABLED: True,
                    CONF_RAIN_RESPONSE_WINDOW_MINUTES: 60,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["sump_pump"] = 18 * 60
    started_at = now - timedelta(minutes=30)

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        started_at,
    )
    states["binary_sensor.rain"] = "off"
    states["sensor.precipitation_rate"] = "0.35"

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.rain_pump_context_by_circuit["sump_pump"]
    assert evidence["rain_last_active_at"] == started_at.isoformat()
    assert evidence["rain_response_active"] is False


def test_coordinator_starts_rain_window_when_ambiguous_rain_becomes_dry() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    states = {
        "binary_sensor.rain": ("on", 90),
        "sensor.precipitation_rate": (
            "0",
            90,
            {"unit_of_measurement": "mm/h"},
        ),
    }
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(states, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "appliance_profile": "sump_pump",
                    "mode": "single_phase",
                }
            ],
            CONF_RAIN_SENSOR_ENTITY: "binary_sensor.rain",
            CONF_RAIN_INTENSITY_ENTITY: "sensor.precipitation_rate",
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {
                    CONF_RAIN_PUMP_CORRELATION_ENABLED: True,
                    CONF_RAIN_RESPONSE_WINDOW_MINUTES: 60,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["sump_pump"] = 18 * 60

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now - timedelta(minutes=90),
    )
    states["binary_sensor.rain"] = ("off", 30)
    states["sensor.precipitation_rate"] = (
        "0.35",
        30,
        {"unit_of_measurement": "mm/h"},
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now - timedelta(minutes=30),
    )
    assert (
        coordinator.state.rain_pump_context_by_circuit["sump_pump"]["rain_state"]
        == "ambiguous"
    )
    states["sensor.precipitation_rate"] = (
        "0",
        0,
        {"unit_of_measurement": "mm/h"},
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.rain_pump_context_by_circuit["sump_pump"]
    assert evidence["rain_last_active_at"] == now.isoformat()
    assert evidence["rain_response_active"] is True


def test_coordinator_marks_positive_rain_intensity_with_missing_unit_unknown() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str) -> Any:
            if entity_id != "sensor.precipitation_rate":
                return None
            return SimpleNamespace(
                state="0.35",
                attributes={},
                last_changed=now,
                last_updated=now,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), config=SimpleNamespace()),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "appliance_profile": "sump_pump",
                    "mode": "single_phase",
                }
            ],
            CONF_RAIN_INTENSITY_ENTITY: "sensor.precipitation_rate",
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {CONF_RAIN_PUMP_CORRELATION_ENABLED: True}
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["sump_pump"] = 7 * 60

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.rain_pump_context_by_circuit["sump_pump"]
    assert evidence["rain_sensor_active"] is None
    assert evidence["rain_intensity_per_hour"] == 0.35
    assert evidence["rain_intensity_unit"] is None
    assert evidence["rain_intensity_mm_per_hour"] is None
    assert evidence["rain_intensity_bin"] == "unknown"
    assert evidence["baseline_context"] == "unknown"
    assert evidence["baseline_fallback_level"] == "unknown_rain_context"
    assert evidence["rain_context_issues"] == ["rain_intensity_unit_missing"]


def test_coordinator_refreshes_water_flow_context_for_flow_without_load() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"binary_sensor.water_flow": ("on", 14)}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["binary_sensor.water_flow"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {
                    CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                    CONF_LINKED_FLOW_SENSOR_ENTITIES: ["binary_sensor.water_flow"],
                    CONF_FLOW_MISMATCH_THRESHOLD_MINUTES: 5,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "normal",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["status"] == "possible_flow_without_load"
    assert evidence["mismatch_minutes"] == 14.0
    assert evidence["flow_sensor_entities"] == ["binary_sensor.water_flow"]


def test_coordinator_does_not_learn_flow_from_unconfigured_history() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"binary_sensor.water_flow": ("on", 14)}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["binary_sensor.water_flow"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {CONF_WATER_FLOW_CORRELATION_ENABLED: True}
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "unconfigured",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["status"] == "learning"


def test_coordinator_does_not_learn_flow_from_unavailable_history() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    states: dict[str, Any] = {"binary_sensor.water_flow": ("unavailable", 14)}
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(states, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["binary_sensor.water_flow"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {CONF_WATER_FLOW_CORRELATION_ENABLED: True}
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": (
                            "normal" if index < 9 else "sensor_unavailable"
                        ),
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    states["binary_sensor.water_flow"] = ("on", 14)

    evidence = coordinator.environment_context.water_flow_context_evidence(
        coordinator.circuit_configs[0],
        {CONF_WATER_FLOW_CORRELATION_ENABLED: True},
        now,
    )

    assert (
        evidence["status"],
        evidence["comparable_window_count"],
    ) == ("learning", 9)


def test_coordinator_treats_positive_numeric_flow_sensor_as_active() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"sensor.water_flow_rate": ("1.25", 9)}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {
                    CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                    CONF_LINKED_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
                    CONF_FLOW_MISMATCH_THRESHOLD_MINUTES: 5,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "normal",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["status"] == "possible_flow_without_load"
    assert evidence["flow_active_minutes"] == 9.0
    assert evidence["mismatch_minutes"] == 9.0
    assert evidence["flow_sensor_entities"] == ["sensor.water_flow_rate"]
    assert evidence["flow_sensor_active"] is True


def test_coordinator_treats_zero_numeric_flow_sensor_as_inactive() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"sensor.water_flow_rate": ("0", 9)}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {
                    CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                    CONF_LINKED_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
                    CONF_FLOW_MISMATCH_THRESHOLD_MINUTES: 5,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "normal",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["flow_active_minutes"] == 0.0
    assert evidence["status"] == "normal"


def test_coordinator_keeps_water_flow_unconfigured_without_source() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_ADVANCED_SETTINGS: {
                "washer": {CONF_WATER_FLOW_CORRELATION_ENABLED: True}
            },
        },
        now_fn=lambda: now,
    )

    evidence = coordinator.environment_context.water_flow_context_evidence(
        coordinator.circuit_configs[0],
        {CONF_WATER_FLOW_CORRELATION_ENABLED: True},
        now,
    )

    assert evidence["status"] == "unconfigured"
    assert evidence["flow_sensor_active"] is None


def test_coordinator_preserves_unavailable_flow_sensor_state() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(
            {"sensor.water_flow_rate": ("unavailable", 9)},
            now=now,
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {
                    CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                    CONF_LINKED_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "normal",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["flow_sensor_active"] is None
    assert (
        evidence["status"],
        evidence["friendly_summary"],
    ) == (
        "sensor_unavailable",
        "Configured water-flow sensors are currently unavailable.",
    )
    assert {
        "baseline_context",
        "baseline_fallback_level",
        "confidence",
        "contextual_baseline_confidence",
        "contextual_status",
        "flow_active_minutes",
        "mismatch_minutes",
        "recent_flow_explains_activity",
        "recent_related_runtime_minutes",
    }.isdisjoint(evidence)


def test_coordinator_keeps_disabled_flow_relationship_unconfigured() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states(
            {"sensor.water_flow_rate": ("unavailable", 9)},
            now=now,
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {
                    CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                    CONF_EXPECTS_WATER_FLOW: False,
                }
            },
        },
        now_fn=lambda: now,
    )

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["flow_sensor_active"] is None
    assert evidence["status"] == "unconfigured"


def test_coordinator_uses_active_cycle_not_daily_runtime_for_water_flow() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"sensor.water_flow_rate": ("0", 9)}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                }
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["sensor.water_flow_rate"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {
                    CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                    CONF_FLOW_MISMATCH_THRESHOLD_MINUTES: 5,
                }
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "normal",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_runtime_seconds_by_circuit["washer"] = 120 * 60
    coordinator.state.run_cycle_evidence_by_circuit["washer"] = {
        "status": "idle",
        "active_cycle_seconds": 0.0,
    }

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["appliance_runtime_minutes"] == 0.0


def test_coordinator_shared_flow_uses_another_active_appliance() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"binary_sensor.water_flow": ("on", 6)}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                },
                {
                    "circuit_id": "water_heater",
                    "name": "Water Heater",
                    "appliance_profile": "water_heater",
                    "mode": "single_phase",
                },
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["binary_sensor.water_flow"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {CONF_WATER_FLOW_CORRELATION_ENABLED: True},
                "water_heater": {CONF_WATER_FLOW_CORRELATION_ENABLED: True},
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "normal",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_evidence_by_circuit["water_heater"] = {
        "status": "running",
        "active_cycle_seconds": 6 * 60,
    }

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["status"] == "normal"
    assert evidence["mismatch_minutes"] == 0.0


def test_coordinator_linked_flow_does_not_use_another_appliance() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        _hass_with_states({"binary_sensor.water_flow": ("on", 6)}, now=now),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "appliance_profile": "washer",
                    "mode": "single_phase",
                },
                {
                    "circuit_id": "water_heater",
                    "name": "Water Heater",
                    "appliance_profile": "water_heater",
                    "mode": "single_phase",
                },
            ],
            CONF_WATER_FLOW_SENSOR_ENTITIES: ["binary_sensor.water_flow"],
            CONF_ADVANCED_SETTINGS: {
                "washer": {
                    CONF_WATER_FLOW_CORRELATION_ENABLED: True,
                    CONF_LINKED_FLOW_SENSOR_ENTITIES: ["binary_sensor.water_flow"],
                },
                "water_heater": {CONF_WATER_FLOW_CORRELATION_ENABLED: True},
            },
        },
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "washer": [
                    {
                        "timestamp": (now - timedelta(days=index + 1)).isoformat(),
                        "flow_status": "normal",
                    }
                    for index in range(12)
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_evidence_by_circuit["water_heater"] = {
        "status": "running",
        "active_cycle_seconds": 6 * 60,
    }

    coordinator.environment_context.refresh_water_context_state(
        coordinator.circuit_configs[0],
        now,
    )

    evidence = coordinator.state.water_flow_context_by_circuit["washer"]
    assert evidence["status"] == "possible_flow_without_load"
    assert evidence["mismatch_minutes"] == 6.0


def test_coordinator_exposes_source_update_manager() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.managers.source_updates import (
        SourceUpdateManager,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert isinstance(coordinator.source_updates, SourceUpdateManager)
    assert coordinator.source_entities == ()


def test_coordinator_exposes_processing_context_builder() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.managers.context import (
        ProcessingContextBuilder,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert isinstance(coordinator.context_builder, ProcessingContextBuilder)
    assert coordinator.context_builder.time_zone() is None


def test_processing_context_builder_uses_manager_boundaries() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.context import (
        ProcessingContextBuilder,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        state=SimpleNamespace(),
        store_data=FeatureStoreData(),
        options={},
        entry_data={},
        circuit_registry=SimpleNamespace(
            known_load_circuit_ids=frozenset({"fridge"}),
        ),
        settings_controller=SimpleNamespace(default_sensitivity="quiet"),
    )

    context = ProcessingContextBuilder(coordinator).build(now)

    assert context.known_load_circuit_ids == frozenset({"fridge"})
    assert context.sensitivity == "quiet"


def test_processing_context_builder_snapshots_configured_thermostats_only() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.context import (
        ProcessingContextBuilder,
    )

    now = datetime(2026, 7, 29, 12, tzinfo=UTC)
    accessed: list[str] = []
    states = {
        "climate.downstairs": SimpleNamespace(
            state="heat_cool",
            attributes={
                "current_temperature": 20.0,
                "target_temp_low": 21.0,
                "target_temp_high": 24.0,
                "hvac_action": "heating",
                "temperature_unit": "°C",
            },
        ),
        "sensor.downstairs_temperature": SimpleNamespace(
            state="19.5",
            attributes={"unit_of_measurement": "°C"},
        ),
        "sensor.unconfigured_temperature": SimpleNamespace(
            state="18.0",
            attributes={"unit_of_measurement": "°C"},
        ),
    }

    class FakeStates:
        def get(self, entity_id: str) -> Any:
            accessed.append(entity_id)
            return states.get(entity_id)

    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            states=FakeStates(),
            config=SimpleNamespace(
                time_zone="UTC",
                units=SimpleNamespace(temperature_unit="°C"),
            ),
        ),
        state=AnalyzerState(),
        store_data=FeatureStoreData(),
        options={},
        entry_data={
            CONF_THERMOSTAT_ENTITIES: ["climate.downstairs"],
            CONF_THERMOSTAT_TEMPERATURE_SENSOR_ENTITIES: [
                "sensor.downstairs_temperature"
            ],
            CONF_ADVANCED_SETTINGS: {
                "heat_pump": {
                    CONF_LINKED_THERMOSTAT_ENTITIES: ["climate.downstairs"],
                    CONF_THERMOSTAT_TEMPERATURE_SENSOR_MAP: {
                        "climate.downstairs": "sensor.downstairs_temperature"
                    },
                }
            },
        },
        circuit_configs=(
            CircuitConfig(
                circuit_id="heat_pump",
                name="Downstairs Heat Pump",
                appliance_profile=ApplianceProfile.HEAT_PUMP,
                mode=CircuitMode.DUAL_PHASE,
            ),
        ),
        circuit_registry=SimpleNamespace(known_load_circuit_ids=frozenset()),
        settings_controller=SimpleNamespace(default_sensitivity="balanced"),
    )

    context = ProcessingContextBuilder(coordinator).build(now)
    observation = context.thermostat_observations["heat_pump|climate.downstairs"]

    assert isinstance(context.thermostat_observations, MappingProxyType)
    assert observation.actual_temperature_f == pytest.approx(67.1)
    assert observation.target_temperature_f == pytest.approx(69.8)
    assert observation.mode == "heat_cool"
    assert observation.action == "heating"
    assert observation.temperature_entity_id == "sensor.downstairs_temperature"
    assert observation.available_capabilities == (
        "current_temperature",
        "hvac_action",
        "target_temp_high",
        "target_temp_low",
        "temperature_override",
    )
    assert set(accessed) == {
        "climate.downstairs",
        "sensor.downstairs_temperature",
    }
    assert "sensor.unconfigured_temperature" not in accessed


@pytest.mark.parametrize(
    ("actual", "expected"),
    [(68.0, 68.0), (74.0, 74.0)],
)
def test_range_thermostat_keeps_boundary_target_when_idle(
    actual: float,
    expected: float,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.context import (
        _thermostat_target,
    )

    assert (
        _thermostat_target(
            {"temperature": None, "target_temp_low": 68.0, "target_temp_high": 74.0},
            mode="heat_cool",
            action="idle",
            actual=actual,
        )
        == expected
    )


def test_thermostat_snapshot_resolves_single_range_and_unavailable_targets() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.context import (
        ProcessingContextBuilder,
    )

    states = {
        "climate.single": SimpleNamespace(
            state="cool",
            attributes={
                "current_temperature": 78.0,
                "temperature": 72.0,
                "hvac_action": "cooling",
                "temperature_unit": "°F",
            },
        ),
        "climate.range": SimpleNamespace(
            state="heat_cool",
            attributes={
                "current_temperature": 78.0,
                "target_temp_low": 68.0,
                "target_temp_high": 74.0,
                "hvac_action": "cooling",
                "temperature_unit": "°F",
            },
        ),
        "climate.unavailable": SimpleNamespace(
            state="unavailable",
            attributes={
                "current_temperature": 78.0,
                "temperature": 72.0,
                "temperature_unit": "°F",
            },
        ),
    }
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            states=SimpleNamespace(get=states.get),
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°F")),
        ),
        entry_data={
            CONF_THERMOSTAT_ENTITIES: [
                "climate.single",
                "climate.range",
                "climate.unavailable",
            ]
        },
        options={},
        circuit_configs=(),
    )

    observations = ProcessingContextBuilder(coordinator).thermostat_observations()

    assert observations["climate.single"].target_temperature_f == 72.0
    assert observations["climate.range"].target_temperature_f == 74.0
    unavailable = observations["climate.unavailable"]
    assert unavailable.actual_temperature_f is None
    assert unavailable.target_temperature_f is None
    assert unavailable.mode is None


def test_thermostat_snapshot_includes_unmapped_temperature_candidates() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.context import (
        ProcessingContextBuilder,
    )

    thermostat = "climate.downstairs"
    temperature = "sensor.downstairs_temperature"
    states = {
        thermostat: SimpleNamespace(
            state="cool",
            attributes={
                "current_temperature": 78.0,
                "temperature": 72.0,
                "hvac_action": "cooling",
                "temperature_unit": "°F",
            },
        ),
        temperature: SimpleNamespace(
            state="76.5",
            attributes={"unit_of_measurement": "°F"},
        ),
    }
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            states=SimpleNamespace(get=states.get),
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°F")),
        ),
        entry_data={
            CONF_THERMOSTAT_ENTITIES: [thermostat],
            CONF_THERMOSTAT_TEMPERATURE_SENSOR_ENTITIES: [temperature],
        },
        options={},
        circuit_configs=(),
    )

    observations = ProcessingContextBuilder(coordinator).thermostat_observations()
    candidate = observations[f"candidate|{thermostat}|{temperature}"]

    assert candidate.thermostat_entity_id == thermostat
    assert candidate.temperature_entity_id == temperature
    assert candidate.actual_temperature_f == 76.5
    assert "temperature_override" in candidate.available_capabilities

    states[temperature] = SimpleNamespace(
        state="unavailable",
        attributes={"unit_of_measurement": "°F"},
    )
    unavailable = ProcessingContextBuilder(coordinator).thermostat_observations()[
        f"candidate|{thermostat}|{temperature}"
    ]

    assert unavailable.temperature_entity_id == temperature
    assert unavailable.actual_temperature_f is None
    assert "temperature_override" not in unavailable.available_capabilities


def test_coordinator_exposes_processing_pipeline() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        processing_pipeline,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert isinstance(coordinator.pipeline, processing_pipeline.ProcessingPipeline)
    assert callable(coordinator.pipeline.async_process_circuit)
    assert callable(coordinator.pipeline.async_process_cross_circuit)


def test_coordinator_exposes_store_persistence_manager() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        store_persistence,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert isinstance(
        coordinator.store_persistence,
        store_persistence.StorePersistenceManager,
    )
    assert callable(coordinator.store_persistence.apply_retention)
    assert callable(coordinator.store_persistence.prune_events)
    assert callable(coordinator.store_persistence.prune_energy_usage)
    assert callable(coordinator.store_persistence.prune_demand)
    assert callable(coordinator.store_persistence.prune_standby)
    assert callable(coordinator.store_persistence.prune_weather_context)
    assert callable(coordinator.store_persistence.prune_water_context)
    assert callable(coordinator.store_persistence.prune_contextual_baseline_state)
    assert callable(coordinator.store_persistence.prune_alert_history)
    assert callable(coordinator.store_persistence.prune_nilm_history)
    assert callable(coordinator.store_persistence.prune_alert_feedback)
    assert callable(coordinator.store_persistence.prune_recommendation_history)
    assert coordinator._store_dirty is False


def test_coordinator_runtime_performance_is_bounded_and_rate_limits_warnings(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    warning_times = iter((100.0, 101.0, 500.0))
    monkeypatch.setattr(coordinator_module, "monotonic", lambda: next(warning_times))
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    with caplog.at_level("WARNING"):
        coordinator._record_runtime_performance("source_update", 0.025)
        coordinator._record_runtime_performance(
            "nilm", 0.125, circuit_id="hvac_1"
        )
        coordinator._record_runtime_performance(
            "nilm", 0.150, circuit_id="hvac_1"
        )
        coordinator._record_runtime_performance(
            "nilm", 0.175, circuit_id="hvac_1"
        )

    assert coordinator.runtime_performance_snapshot() == {
        "slow_operation_threshold_ms": 100.0,
        "sensor_associations": {
            "enabled": False, "subscribed": 0, "skipped": 0,
            "queue_depth": 0, "dropped": 0, "candidates": 0, "evaluations": 0,
            "busy_skipped": 0,
        },
        "event_loop_lag": {"count": 0, "last_ms": 0.0, "max_ms": 0.0},
        "executor_queue": {},
        "executor_execution": {},
        "synchronous": {},
        "source_ingest": {"count": 0, "last_ms": 0.0, "max_ms": 0.0},
        "source_update": {"count": 1, "last_ms": 25.0, "max_ms": 25.0},
        "nilm_by_circuit": {
            "hvac_1": {"count": 3, "last_ms": 175.0, "max_ms": 175.0}
        },
        "nilm_enabled_by_circuit": {},
        "processors": {},
        "analysis_pending": False,
    }
    warning_messages = [
        record.message for record in caplog.records if record.levelname == "WARNING"
    ]
    assert warning_messages == [
        "Slow CSEA nilm operation for hvac_1: 125.0 ms elapsed (includes waiting)",
        "Slow CSEA nilm operation for hvac_1: 175.0 ms elapsed (includes waiting)",
    ]


def test_runtime_performance_does_not_warn_at_threshold(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    monkeypatch.setattr(
        coordinator_module,
        "monotonic",
        lambda: pytest.fail("threshold duration should not emit a warning"),
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    with caplog.at_level("WARNING"):
        coordinator._record_runtime_performance("nilm", 0.1, circuit_id="hvac_1")

    assert not [
        record for record in caplog.records if record.levelname == "WARNING"
    ]


def test_background_runtime_performance_remains_observable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(SimpleNamespace())

    with caplog.at_level("WARNING"):
        coordinator._record_runtime_performance("source_update", 2.0)
        coordinator._record_runtime_performance("processor:events", 1.0)
        coordinator._record_runtime_performance(
            "nilm", 2.5, circuit_id="mains"
        )

    performance = coordinator.runtime_performance_snapshot()
    assert performance["source_update"]["max_ms"] == 2000.0
    assert performance["processors"]["events"]["max_ms"] == 1000.0
    assert performance["nilm_by_circuit"]["mains"]["max_ms"] == 2500.0
    assert [
        record.message for record in caplog.records if record.levelname == "WARNING"
    ] == [
        "Slow CSEA source_update operation: 2000.0 ms elapsed (includes waiting)",
        "Slow CSEA processor:events operation: 1000.0 ms elapsed (includes waiting)",
        "Slow CSEA nilm operation for mains: 2500.0 ms elapsed (includes waiting)",
    ]


@pytest.mark.asyncio
async def test_runtime_performance_identifies_each_processor() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office",
                    "name": "Office",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [],
                }
            ]
        },
    )

    await coordinator.async_process_update()

    performance = coordinator.runtime_performance_snapshot()
    assert performance["processors"]["events"]["count"] == 1
    assert performance["processors"]["energy_usage"]["count"] == 1
    assert performance["nilm_by_circuit"] == {}


@pytest.mark.asyncio
async def test_source_update_manager_records_pipeline_duration() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.source_updates import (
        SourceUpdateManager,
    )

    recorded: list[tuple[str, float]] = []
    coordinator = SimpleNamespace(
        started=True,
        async_process_update=AsyncMock(),
        _record_runtime_performance=lambda operation, duration: recorded.append(
            (operation, duration)
        ),
    )
    manager = SourceUpdateManager(
        coordinator,
        track_state_change_event=None,
        debounce_seconds=0.0,
    )
    manager._pending_source_update_entities.add("sensor.office_power")

    await manager.async_process_debounced_source_update()

    assert coordinator.async_process_update.await_args.kwargs == {
        "changed_entities": ("sensor.office_power",)
    }
    assert len(recorded) == 1
    assert recorded[0][0] == "source_update"
    assert recorded[0][1] >= 0.0


@pytest.mark.asyncio
async def test_source_update_manager_defers_analysis_after_fast_ingest() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.source_updates import (
        SourceUpdateManager,
    )

    coordinator = SimpleNamespace(
        started=True,
        async_ingest_source_update=AsyncMock(),
        async_process_update=AsyncMock(),
        _record_runtime_performance=lambda *_args, **_kwargs: None,
    )
    manager = SourceUpdateManager(
        coordinator,
        track_state_change_event=None,
        debounce_seconds=0.0,
        analysis_interval_seconds=0.02,
    )
    manager._pending_source_update_entities.add("sensor.office_power")

    await manager.async_process_debounced_source_update()

    coordinator.async_ingest_source_update.assert_awaited_once_with(
        changed_entities=("sensor.office_power",)
    )
    coordinator.async_process_update.assert_not_awaited()
    assert manager.analysis_update_task is not None

    await asyncio.wait_for(manager.analysis_update_task, timeout=1)

    coordinator.async_process_update.assert_awaited_once_with(
        changed_entities=("sensor.office_power",)
    )


@pytest.mark.asyncio
async def test_source_update_manager_coalesces_pending_analysis() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.source_updates import (
        SourceUpdateManager,
    )

    coordinator = SimpleNamespace(
        started=True,
        async_ingest_source_update=AsyncMock(),
        async_process_update=AsyncMock(),
        _record_runtime_performance=lambda *_args, **_kwargs: None,
    )
    manager = SourceUpdateManager(
        coordinator,
        track_state_change_event=None,
        debounce_seconds=0.0,
        analysis_interval_seconds=0.02,
    )
    manager._pending_source_update_entities.add("sensor.office_power")
    await manager.async_process_debounced_source_update()
    analysis_task = manager.analysis_update_task

    manager._pending_source_update_entities.add("sensor.kitchen_power")
    await manager.async_process_debounced_source_update()

    assert manager.analysis_update_task is analysis_task
    assert analysis_task is not None
    await asyncio.wait_for(analysis_task, timeout=1)
    coordinator.async_process_update.assert_awaited_once_with(
        changed_entities=("sensor.kitchen_power", "sensor.office_power")
    )


@pytest.mark.asyncio
async def test_source_update_manager_stop_cancels_pending_analysis() -> None:
    from custom_components.circuitsetup_energy_analyzer.managers.source_updates import (
        SourceUpdateManager,
    )

    coordinator = SimpleNamespace(
        started=True,
        async_ingest_source_update=AsyncMock(),
        async_process_update=AsyncMock(),
        _record_runtime_performance=lambda *_args, **_kwargs: None,
    )
    manager = SourceUpdateManager(
        coordinator,
        track_state_change_event=None,
        debounce_seconds=0.0,
        analysis_interval_seconds=60.0,
    )
    manager._pending_source_update_entities.add("sensor.office_power")
    await manager.async_process_debounced_source_update()
    analysis_task = manager.analysis_update_task

    await manager.async_stop()

    assert analysis_task is not None
    assert analysis_task.cancelled()
    assert manager.analysis_update_task is None
    assert manager.pending_analysis_entities == ()
    coordinator.async_process_update.assert_not_awaited()


@pytest.mark.asyncio
async def test_fast_source_ingest_publishes_power_without_running_processors() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    observed_at = datetime(2026, 8, 20, tzinfo=UTC)
    source = SimpleNamespace(
        state="125",
        attributes={"unit_of_measurement": "W"},
        last_updated=observed_at,
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda entity_id: source
                if entity_id == "sensor.office_power"
                else None
            ),
            data={},
        ),
        now_fn=lambda: observed_at,
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office",
                    "name": "Office",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [
                        {
                            "entity_id": "sensor.office_power",
                            "role": "real_power",
                        }
                    ],
                }
            ]
        },
    )

    await coordinator.async_ingest_source_update(
        changed_entities=("sensor.office_power",)
    )

    assert coordinator.state.latest_real_power_w_by_circuit == {"office": 125.0}
    assert coordinator.runtime_performance_snapshot()["processors"] == {}


@pytest.mark.asyncio
async def test_enabled_nilm_processing_records_circuit_duration() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac_1",
                    "name": "HVAC 1",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    CONF_NILM_DETECTION_ENABLED: True,
                    "sensors": [],
                }
            ]
        },
    )
    recorded: list[tuple[str, str | None, float]] = []
    coordinator._record_runtime_performance = (
        lambda operation, duration, *, circuit_id=None: recorded.append(
            (operation, circuit_id, duration)
        )
    )

    await coordinator.async_process_update()

    nilm_records = [record for record in recorded if record[0] == "nilm"]
    assert len(nilm_records) == 1
    assert nilm_records[0][0:2] == ("nilm", "hvac_1")
    assert nilm_records[0][2] >= 0.0


@pytest.mark.asyncio
async def test_enabled_nilm_processing_keeps_event_loop_responsive() -> None:
    import threading
    import time

    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    CONF_NILM_DETECTION_ENABLED: True,
                    "sensors": [],
                }
            ]
        },
    )
    nilm_running = threading.Event()
    event_loop_ran_during_nilm = asyncio.Event()

    live_store = coordinator.store_data
    live_state = coordinator.state

    def slow_process_sample(
        _sample: Any,
        _config: Any,
        context: Any,
        **_kwargs: Any,
    ) -> FeatureResult:
        assert threading.current_thread() is not threading.main_thread()
        assert context.store_data is not live_store
        assert context.state is not live_state
        assert context.hass is None
        nilm_running.set()
        time.sleep(0.05)
        nilm_running.clear()
        return FeatureResult()

    async def heartbeat() -> None:
        while not event_loop_ran_during_nilm.is_set():
            await asyncio.sleep(0.005)
            if nilm_running.is_set():
                event_loop_ran_during_nilm.set()

    coordinator.nilm_controller._sample_processor.process = slow_process_sample
    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        await coordinator.async_process_update()
        assert event_loop_ran_during_nilm.is_set()
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_nilm_worker_does_not_apply_partial_state() -> None:
    import threading

    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    CONF_NILM_DETECTION_ENABLED: True,
                    "sensors": [],
                }
            ]
        },
    )
    worker_started = threading.Event()
    release_worker = threading.Event()

    def mutate_detached_store(
        _sample: Any,
        _config: Any,
        context: Any,
        **_kwargs: Any,
    ) -> FeatureResult:
        context.store_data.nilm_signatures["mains"] = [{"signature_id": "partial"}]
        worker_started.set()
        release_worker.wait(timeout=1.0)
        return FeatureResult(store_dirty=True)

    coordinator.nilm_controller._sample_processor.process = mutate_detached_store
    update = asyncio.create_task(coordinator.async_process_update())
    assert await asyncio.to_thread(worker_started.wait, 1.0)
    update.cancel()
    release_worker.set()

    with pytest.raises(asyncio.CancelledError):
        await update

    assert coordinator.store_data.nilm_signatures == {}


@pytest.mark.asyncio
async def test_max_retention_nilm_hydration_keeps_event_loop_responsive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        nilm_controller as nilm_controller_module,
    )

    NilmController = nilm_controller_module.NilmController

    now = datetime(2026, 8, 21, 12, 0, tzinfo=UTC)
    sessions = [
        {
            "session_id": f"session-{index}",
            "assignment_id": "washer",
            "start": (now - timedelta(minutes=index + 1)).isoformat(),
            "end": (now - timedelta(minutes=index)).isoformat(),
            "median_power_w": 500.0,
            "estimated_energy_kwh": 0.0083,
        }
        for index in range(2000)
    ]
    original_refresh_state = NilmController.refresh_state
    synchronous_refreshes: list[str] = []
    monkeypatch.setattr(
        NilmController,
        "refresh_state",
        lambda _self, circuit_id, _context=None: synchronous_refreshes.append(
            circuit_id
        ),
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={"mains": [{"signature_id": "washer-on"}]},
            nilm_session_history_by_circuit={"mains": sessions},
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "washer",
                        "signature_fingerprints": ["washer-on"],
                        "confirmed_session_ids": [
                            session["session_id"] for session in sessions
                        ],
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )
    assert synchronous_refreshes == []
    monkeypatch.setattr(NilmController, "refresh_state", original_refresh_state)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    original_rebuild = coordinator.nilm_controller._rebuilt_assignment_models

    def blocked_rebuild(*args: Any) -> Any:
        assert threading.get_ident() != main_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)
        return original_rebuild(*args)

    main_thread = threading.get_ident()
    coordinator.nilm_controller._rebuilt_assignment_models = blocked_rebuild
    hydration = asyncio.create_task(
        coordinator.nilm_controller.async_hydrate_state_from_store()
    )
    entered_task = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait(
            (hydration, entered_task),
            timeout=10,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if hydration in done:
            await hydration
        assert entered.is_set()
        assert not hydration.done()
    finally:
        release.set()
        entered_task.cancel()
        await asyncio.gather(entered_task, return_exceptions=True)
        if not hydration.done():
            await hydration

    assert coordinator.state.nilm_signature_count_by_circuit["mains"] == 1

@pytest.mark.asyncio
async def test_regular_energy_processing_keeps_event_loop_responsive() -> None:
    import threading
    import time

    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office",
                    "name": "Office",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [],
                }
            ]
        },
    )
    processor_running = threading.Event()
    heartbeat_ran = asyncio.Event()

    def slow_event_processor(*_args: Any, **_kwargs: Any) -> FeatureResult:
        assert threading.current_thread() is not threading.main_thread()
        processor_running.set()
        time.sleep(0.05)
        processor_running.clear()
        return FeatureResult()

    async def heartbeat() -> None:
        while not heartbeat_ran.is_set():
            await asyncio.sleep(0.005)
            if processor_running.is_set():
                heartbeat_ran.set()

    coordinator.pipeline._event_processor.process = slow_event_processor
    heartbeat_task = asyncio.create_task(heartbeat())
    try:
        await coordinator.async_process_update()
        assert heartbeat_ran.is_set()
    finally:
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_disabled_nilm_processing_is_not_invoked() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    CONF_NILM_DETECTION_ENABLED: False,
                    "sensors": [],
                }
            ]
        },
    )

    def fail_if_called(*_args, **_kwargs):
        pytest.fail("disabled NILM processing must not be invoked")

    coordinator.nilm_controller.process_sample = fail_if_called

    await coordinator.async_process_update()

    performance = coordinator.runtime_performance_snapshot()
    assert performance["nilm_by_circuit"] == {}
    assert performance["nilm_enabled_by_circuit"] == {"mains": False}


def test_coordinator_exposes_notification_controller() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        notification_controller,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert isinstance(
        coordinator.notification_controller,
        notification_controller.NotificationController,
    )
    assert coordinator.notification_controller.notified_alert_ids == set()
    assert callable(
        coordinator.notification_controller.async_notify_nilm_virtual_appliances
    )


def test_coordinator_exposes_setup_health_aggregator() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        setup_health,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert isinstance(
        coordinator.setup_health,
        setup_health.SetupHealthAggregator,
    )
    assert coordinator._active_repair_issues == set()


def test_coordinator_exposes_nilm_controller() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        nilm_controller,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert isinstance(
        coordinator.nilm_controller,
        nilm_controller.NilmController,
    )
    assert callable(coordinator.nilm_controller.upsert_assignment)


def test_nilm_controller_exposes_assignment_edit_actions() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert callable(coordinator.nilm_controller.async_rename_nilm_appliance)
    assert callable(coordinator.nilm_controller.async_change_nilm_appliance_profile)
    assert callable(coordinator.nilm_controller.async_merge_nilm_assignments)


def test_nilm_controller_exposes_label_and_assignment_actions() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert callable(coordinator.nilm_controller.async_label_nilm_signature)
    assert callable(coordinator.nilm_controller.async_label_nilm_interval)
    assert callable(coordinator.nilm_controller.async_delete_nilm_label_interval)
    assert callable(coordinator.nilm_controller.async_assign_nilm_signature)
    assert callable(coordinator.nilm_controller.async_assign_nilm_session)
    assert callable(coordinator.nilm_controller.async_assign_nilm_interval)
    assert callable(coordinator.nilm_controller.async_save_nilm_interval_changes)
    assert callable(coordinator.nilm_controller.async_delete_nilm_appliance_assignment)


def test_nilm_controller_exposes_session_validation_actions() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert callable(coordinator.nilm_controller.async_validate_nilm_session)
    assert callable(coordinator.nilm_controller.async_reject_nilm_session)
    assert callable(coordinator.nilm_controller.assignment_for_session)


def test_nilm_controller_exposes_signature_review_actions() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert callable(coordinator.nilm_controller.async_ignore_nilm_signature)
    assert not hasattr(
        coordinator.nilm_controller,
        "async_mark_nilm_signature_expected",
    )
    assert not hasattr(coordinator, "async_mark_nilm_signature_expected")
    assert callable(coordinator.nilm_controller.async_merge_nilm_signatures)
    assert callable(coordinator.nilm_controller.signature_for_review)


def test_nilm_controller_exposes_history_validation_action() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    assert callable(coordinator.nilm_controller.async_validate_nilm_assignment_history)


def test_nilm_controller_requires_circuit_level_enablement() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
    )
    mains_config = CircuitConfig(
        circuit_id="mains",
        name="Mains NILM",
        appliance_profile=ApplianceProfile.MAINS_NILM,
        mode=CircuitMode.MAINS_NILM,
        nilm_detection_enabled=False,
    )
    enabled_mains_config = replace(mains_config, nilm_detection_enabled=True)
    direct_config = CircuitConfig(
        circuit_id="fridge",
        name="Fridge",
        appliance_profile=ApplianceProfile.REFRIGERATOR,
        mode=CircuitMode.SINGLE_PHASE,
        nilm_detection_enabled=True,
    )

    assert coordinator.nilm_controller.enabled_for_config(mains_config) is False
    assert coordinator.nilm_controller.enabled_for_config(enabled_mains_config) is True
    assert coordinator.nilm_controller.enabled_for_config(direct_config) is False


def test_coordinator_discards_disabled_nilm_state_before_hydration() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    circuits = [
        {
            "circuit_id": circuit_id,
            "name": circuit_id,
            "mode": "mixed",
            "appliance_profile": "mixed",
            CONF_NILM_DETECTION_ENABLED: enabled,
            "sensors": [],
        }
        for circuit_id, enabled in (("office_1", False), ("hvac_1", True))
    ]
    store_data = FeatureStoreData(
        nilm_signatures={"office_1": [{}], "hvac_1": [{}]},
        nilm_session_history_by_circuit={
            "office_1": [{"session_id": "discard"}],
            "hvac_1": [{"session_id": "retain"}],
        },
        demand_by_circuit={"office_1": {"peak": 20.0}},
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=store_data,
        entry_data={CONF_CIRCUITS: circuits},
    )

    assert set(store_data.nilm_signatures) == {"hvac_1"}
    assert set(store_data.nilm_session_history_by_circuit) == {"hvac_1"}
    assert "office_1" in store_data.demand_by_circuit
    assert coordinator._startup_store_dirty is True


@pytest.mark.parametrize(
    "stored_value",
    (None, 0, "", []),
    ids=("none", "zero", "empty-string", "empty-list"),
)
def test_coordinator_preserves_nilm_state_for_non_boolean_falsey_values(
    stored_value: Any,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    store_data = FeatureStoreData(nilm_signatures={"office_1": [{}]})

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=store_data,
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office_1",
                    "name": "Office 1",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    CONF_NILM_DETECTION_ENABLED: stored_value,
                    "sensors": [],
                }
            ]
        },
    )

    assert set(store_data.nilm_signatures) == {"office_1"}
    assert coordinator._startup_store_dirty is False


@pytest.mark.asyncio
async def test_start_dismisses_notifications_for_purged_nilm_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 8, 14, 12, 0, tzinfo=UTC)
    nilm_alert = AlertEvidence(
        now,
        "office_1",
        Severity.WARNING,
        "Unknown load",
        feature="nilm_unknown_load",
    )
    alert_id = notifications_module.notification_id_for_alert(nilm_alert)
    dismissed: list[str] = []

    async def dismiss(_hass: Any, notification_id: str) -> None:
        dismissed.append(notification_id)

    monkeypatch.setattr(
        notifications_module,
        "async_dismiss_persistent_notification",
        dismiss,
    )
    store_data = FeatureStoreData(
        nilm_signatures={"office_1": [{}]},
        alerts=[nilm_alert],
        notification_delivery_state={
            "deferred": [{"alert_id": alert_id}],
            "daily": [{"alert_id": alert_id}],
            "weekly": [{"alert_id": alert_id}],
            "summary_recovery_alert_ids": [alert_id],
        },
    )
    store = SimpleNamespace(data=None, async_save=AsyncMock())
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store=store,
        store_data=store_data,
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office_1",
                    "name": "Office 1",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    CONF_NILM_DETECTION_ENABLED: False,
                    "sensors": [],
                }
            ]
        },
    )
    coordinator.source_updates.async_start = AsyncMock()

    await coordinator.async_start(())

    assert dismissed == [
        notifications_module.alert_persistent_notification_id(
            alert_id, coordinator.entry_id
        )
    ]
    assert store_data.notification_delivery_state == {
        "deferred": [],
        "daily": [],
        "weekly": [],
        "summary_recovery_alert_ids": [],
    }
    store.async_save.assert_awaited_once()


def test_nilm_controller_clears_topology_state_and_policy() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.alerting import Observation

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        now_fn=lambda: now,
    )
    coordinator.state.nilm_topology_status_by_circuit["fridge"] = "topology_mismatch"
    coordinator.state.nilm_topology_evidence_by_circuit["fridge"] = {
        "status": "topology_mismatch",
    }
    cached_policy = (
        coordinator.settings_controller.nilm_topology_alert_policy_for_circuit("fridge")
    )
    cached_policy.observe(
        Observation(
            circuit_id="fridge",
            feature="nilm_topology_mismatch",
            score=1.0,
            baseline_confidence=1.0,
            observed_at=now,
        )
    )

    coordinator.nilm_controller.clear_topology_state("fridge")

    assert "fridge" not in coordinator.state.nilm_topology_status_by_circuit
    assert "fridge" not in coordinator.state.nilm_topology_evidence_by_circuit
    assert (
        coordinator.settings_controller.nilm_topology_alert_policy_for_circuit("fridge")
        is not cached_policy
    )


def test_nilm_controller_refresh_state_applies_processor_updates() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
        StateUpdate,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        now_fn=lambda: now,
    )
    calls: list[tuple[str, datetime]] = []

    class _Processor:
        def refresh_state(self, circuit_id: str, context: Any) -> FeatureResult:
            calls.append((circuit_id, context.now))
            return FeatureResult(
                state_updates=[
                    StateUpdate(("nilm_signature_count_by_circuit", circuit_id), 2)
                ]
            )

    coordinator.nilm_controller.configure_processors(
        sample_processor=_Processor(),
        topology_processor=coordinator._nilm_topology_processor,
        total_events_by_circuit=coordinator._nilm_total_events_by_circuit,
        unmatched_edges_by_circuit=coordinator._nilm_unmatched_edges,
    )

    coordinator.nilm_controller.refresh_state("mains")

    assert calls == [("mains", now)]
    assert coordinator.state.nilm_signature_count_by_circuit["mains"] == 2


def test_nilm_controller_builds_signature_payloads_with_processing_context() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        now_fn=lambda: now,
    )
    calls: list[tuple[str, list[dict[str, Any]], datetime]] = []
    signatures = [{"signature_id": "sig-1"}]
    payloads = [{"signature_id": "sig-1", "confidence": 0.8}]

    class _Processor:
        def _nilm_signature_payloads(
            self,
            circuit_id: str,
            raw_signatures: list[dict[str, Any]],
            context: Any,
        ) -> list[dict[str, Any]]:
            calls.append((circuit_id, raw_signatures, context.now))
            return payloads

    coordinator.nilm_controller.configure_processors(
        sample_processor=_Processor(),
        topology_processor=coordinator._nilm_topology_processor,
        total_events_by_circuit=coordinator._nilm_total_events_by_circuit,
        unmatched_edges_by_circuit=coordinator._nilm_unmatched_edges,
    )

    assert coordinator.nilm_controller.signature_payloads("mains", signatures) is (
        payloads
    )
    assert calls == [("mains", signatures, now)]


def test_nilm_controller_process_sample_applies_updates_and_dirty_flag() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
        StateUpdate,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        now_fn=lambda: now,
    )
    config = CircuitConfig(
        circuit_id="mains",
        name="Mains NILM",
        appliance_profile=ApplianceProfile.MAINS_NILM,
        mode=CircuitMode.MAINS_NILM,
    )
    sample = SimpleNamespace(timestamp=now)
    event = CircuitEvent(
        timestamp=now,
        circuit_id="fridge",
        event_type=EventType.START,
    )
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="mains",
        severity=Severity.INFO,
        message="NILM alert",
        feature="nilm_signature",
    )
    calls: list[tuple[Any, str, datetime, list[CircuitEvent]]] = []

    class _Processor:
        def process(
            self,
            raw_sample: Any,
            raw_config: CircuitConfig,
            context: Any,
            *,
            events: list[CircuitEvent],
        ) -> FeatureResult:
            calls.append((raw_sample, raw_config.circuit_id, context.now, events))
            return FeatureResult(
                alerts=[alert],
                state_updates=[
                    StateUpdate(("nilm_signature_count_by_circuit", "mains"), 3)
                ],
                store_dirty=True,
            )

    coordinator.nilm_controller.configure_processors(
        sample_processor=_Processor(),
        topology_processor=coordinator._nilm_topology_processor,
        total_events_by_circuit=coordinator._nilm_total_events_by_circuit,
        unmatched_edges_by_circuit=coordinator._nilm_unmatched_edges,
    )

    assert coordinator.nilm_controller.process_sample(config, sample, [event]) == [
        alert
    ]
    assert calls == [(sample, "mains", now, [event])]
    assert coordinator.state.nilm_signature_count_by_circuit["mains"] == 3
    assert coordinator._store_dirty is True


def test_nilm_controller_observes_known_load_topology() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
        StateUpdate,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        now_fn=lambda: now,
    )
    config = CircuitConfig(
        circuit_id="mains",
        name="Mains NILM",
        appliance_profile=ApplianceProfile.MAINS_NILM,
        mode=CircuitMode.MAINS_NILM,
    )
    match = SimpleNamespace(edge=SimpleNamespace(timestamp=now))
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Topology mismatch",
        feature="nilm_topology_mismatch",
    )
    calls: list[tuple[str, Any, datetime]] = []

    class _Processor:
        def process(
            self,
            raw_config: CircuitConfig,
            raw_match: Any,
            context: Any,
        ) -> FeatureResult:
            calls.append((raw_config.circuit_id, raw_match, context.now))
            return FeatureResult(
                alerts=[alert],
                state_updates=[
                    StateUpdate(
                        ("nilm_topology_status_by_circuit", "fridge"),
                        "topology_mismatch",
                    )
                ],
            )

    coordinator.nilm_controller.configure_processors(
        sample_processor=coordinator._nilm_sample_processor,
        topology_processor=_Processor(),
        total_events_by_circuit=coordinator._nilm_total_events_by_circuit,
        unmatched_edges_by_circuit=coordinator._nilm_unmatched_edges,
    )

    assert coordinator.nilm_controller.observe_known_load_topology(config, match) == (
        alert
    )
    assert calls == [("mains", match, now)]
    assert coordinator.state.nilm_topology_status_by_circuit["fridge"] == (
        "topology_mismatch"
    )


def test_nilm_controller_hydrates_ignored_signatures_from_store() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
        StateUpdate,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {"signature_id": "sig-1", "ignored": True},
                    {"signature_id": "sig-2", "ignored": False},
                ]
            }
        ),
        now_fn=lambda: now,
    )
    calls: list[str] = []

    class _Processor:
        def refresh_state(self, circuit_id: str, context: Any) -> FeatureResult:
            calls.append(circuit_id)
            return FeatureResult(
                state_updates=[
                    StateUpdate(("nilm_signature_count_by_circuit", circuit_id), 1)
                ]
            )

    coordinator.nilm_controller.configure_processors(
        sample_processor=_Processor(),
        topology_processor=coordinator._nilm_topology_processor,
        total_events_by_circuit=coordinator._nilm_total_events_by_circuit,
        unmatched_edges_by_circuit=coordinator._nilm_unmatched_edges,
    )

    coordinator.nilm_controller.hydrate_state_from_store()

    assert coordinator.ignored_nilm_signatures == {("mains", "sig-1")}
    assert calls == ["mains"]
    assert coordinator.state.nilm_signature_count_by_circuit["mains"] == 1


def test_coordinator_hydrates_todays_energy_usage_from_store() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 7, 24, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ]
        },
        store_data=FeatureStoreData(
            energy_usage_by_circuit={
                "fridge": {
                    "days": [
                        {"date": "2026-07-23", "usage_kwh": 4.2},
                        {"date": "2026-07-24", "usage_kwh": 5.1},
                    ]
                }
            }
        ),
        now_fn=lambda: now,
    )

    assert coordinator.state.daily_energy_usage_by_circuit["fridge"] == 5.1


def test_nilm_controller_filters_known_load_events() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [],
                }
            ]
        },
        options={CONF_KNOWN_LOAD_CIRCUITS: ["fridge"]},
        now_fn=lambda: now,
    )
    mains_event = CircuitEvent(
        timestamp=now,
        circuit_id="mains",
        event_type=EventType.START,
    )
    fridge_event = CircuitEvent(
        timestamp=now,
        circuit_id="fridge",
        event_type=EventType.START,
    )
    hvac_event = CircuitEvent(
        timestamp=now,
        circuit_id="hvac",
        event_type=EventType.START,
    )

    assert tuple(
        coordinator.nilm_controller.known_load_events(
            "mains",
            [mains_event, fridge_event, hvac_event],
        )
    ) == (fridge_event,)


@pytest.mark.asyncio
async def test_coordinator_start_replaces_existing_subscription(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    unsubscribed: list[str] = []

    def fake_track_state_change_event(hass, entity_ids, callback):
        unsubscribe_id = ",".join(entity_ids)

        def unsubscribe() -> None:
            unsubscribed.append(unsubscribe_id)

        return unsubscribe

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())

    await coordinator.async_start(["sensor.fridge_power"])
    await coordinator.async_start(["sensor.well_pump_power"])

    assert unsubscribed == ["sensor.fridge_power"]
    assert coordinator.source_entities == ("sensor.well_pump_power",)
    await coordinator.async_stop()
    assert unsubscribed == ["sensor.fridge_power", "sensor.well_pump_power"]


@pytest.mark.asyncio
async def test_coordinator_listens_for_configured_schedule_entities(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    subscriptions: list[list[str]] = []

    def fake_track_state_change_event(hass, entity_ids, callback):
        del hass, callback
        subscriptions.append(entity_ids)
        return lambda: None

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store_data=FeatureStoreData(
            appliance_schedule_settings={
                "circuit:pool_pump": {
                    "enabled": True,
                    "schedule_entity_id": "schedule.pool_pump",
                }
            }
        ),
    )

    await coordinator.async_start(["sensor.pool_pump_power"])

    assert subscriptions == [["sensor.pool_pump_power", "schedule.pool_pump"]]
    assert coordinator.source_entities == (
        "sensor.pool_pump_power",
        "schedule.pool_pump",
    )
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_coordinator_periodically_evaluates_local_schedule_boundaries(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    tracked: list[tuple[timedelta, Any]] = []
    unsubscribed: list[bool] = []

    def track_interval(hass, callback, interval):
        del hass
        tracked.append((interval, callback))
        return lambda: unsubscribed.append(True)

    monkeypatch.setattr(
        coordinator_module,
        "async_track_time_interval",
        track_interval,
        raising=False,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store_data=FeatureStoreData(
            appliance_schedule_settings={
                "circuit:pool_pump": {
                    "enabled": True,
                    "windows": [
                        {
                            "start": "08:00",
                            "end": "10:00",
                            "weekdays": [0, 1, 2, 3, 4],
                        }
                    ],
                }
            }
        ),
    )
    coordinator.async_refresh_expected_schedules = AsyncMock()

    await coordinator.async_start(["sensor.pool_pump_power"])

    assert tracked[0][0] == timedelta(minutes=5)
    await tracked[0][1](datetime(2026, 7, 13, 10, 0, tzinfo=UTC))
    coordinator.async_refresh_expected_schedules.assert_awaited_once()
    await coordinator.async_stop()
    assert unsubscribed == [True]


@pytest.mark.asyncio
async def test_schedule_timer_rechecks_source_freshness_before_recording_miss() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 13, 12, 0, tzinfo=UTC)
    stale = now - timedelta(minutes=30)

    class FakeStates:
        def get(self, entity_id: str) -> Any:
            if entity_id != "sensor.pool_pump_power":
                return None
            return SimpleNamespace(
                state="0",
                attributes={"unit_of_measurement": "W"},
                last_changed=stale,
                last_updated=stale,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=FakeStates(),
            data={},
            config=SimpleNamespace(time_zone="America/New_York"),
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "pool_pump",
                    "name": "Pool Pump",
                    "mode": "single_phase",
                    "appliance_profile": "pool_pump",
                    "sensors": [
                        {
                            "entity_id": "sensor.pool_pump_power",
                            "role": "real_power",
                        }
                    ],
                }
            ]
        },
        store_data=FeatureStoreData(
            appliance_schedule_settings={
                "circuit:pool_pump": {
                    "enabled": True,
                    "windows": [
                        {
                            "start": "08:00",
                            "end": "10:00",
                            "weekdays": [0],
                        }
                    ],
                    "minimum_duration_minutes": 30,
                }
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.operating_state_by_circuit["pool_pump"] = "off"
    coordinator.state.data_quality_checklist_by_circuit["pool_pump"] = {
        "required_sensors_present": True,
        "source_data_fresh": True,
        "numeric_states_valid": True,
    }
    coordinator._async_save_store = AsyncMock()

    await coordinator.async_refresh_expected_schedules(now)

    assert coordinator.store_data.appliance_schedule_evidence == {}
    assert (
        coordinator.state.expected_schedule_by_appliance["circuit:pool_pump"][
            "suppressed_reason"
        ]
        == "source_unavailable"
    )


@pytest.mark.asyncio
async def test_schedule_refresh_preserves_alert_until_context_clears(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 7, 13, 12, tzinfo=UTC)
    alert_ready = {"value": True}
    alert = AlertEvidence(
        timestamp=now - timedelta(minutes=5),
        circuit_id="pool_pump",
        severity=Severity.WARNING,
        message="Pool pump missed its expected schedule.",
        feature="expected_schedule_missed",
        features={"appliance_key": "circuit:pool_pump"},
    )

    def refresh(coordinator, timestamp):
        del timestamp
        coordinator.state.expected_schedule_by_appliance = {
            "circuit:pool_pump": {"alert_ready": alert_ready["value"]}
        }
        return []

    monkeypatch.setattr(
        coordinator_module,
        "refresh_expected_schedule_contexts",
        refresh,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store_data=FeatureStoreData(
            appliance_schedule_settings={"circuit:pool_pump": {"enabled": True}},
            alerts=[alert],
        ),
        now_fn=lambda: now,
    )
    coordinator.state.learning_by_circuit["pool_pump"] = False
    coordinator.state.active_alerts_by_circuit = {"pool_pump": [alert]}
    coordinator.notification_controller.async_sync_alert_notifications = AsyncMock()
    coordinator._async_save_store = AsyncMock()

    await coordinator.async_refresh_expected_schedules(now)
    assert coordinator.state.active_alerts_by_circuit == {"pool_pump": [alert]}

    alert_ready["value"] = False
    await coordinator.async_refresh_expected_schedules(now)
    assert coordinator.state.active_alerts_by_circuit == {}


@pytest.mark.asyncio
async def test_coordinator_coalesces_rapid_source_state_changes(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    callbacks = []
    process_calls = 0

    def fake_track_state_change_event(hass, entity_ids, callback):
        callbacks.append(callback)
        return lambda: None

    async def fake_process_update(self, *, changed_entities=None):
        nonlocal process_calls
        process_calls += 1
        return self.state

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_DEBOUNCE_SECONDS",
        0.01,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_MAX_BATCH_SECONDS",
        0.01,
    )
    monkeypatch.setattr(coordinator_module, "SOURCE_ANALYSIS_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        coordinator_module.EnergyAnalyzerCoordinator,
        "async_process_update",
        fake_process_update,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    await coordinator.async_start(["sensor.fridge_power"])

    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_power"}))
    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_current"}))
    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_var"}))
    assert coordinator.source_updates.source_update_task is not None
    await asyncio.wait_for(coordinator.source_updates.source_update_task, timeout=1)

    assert process_calls == 1
    assert coordinator.pending_source_update_entities == ()
    assert coordinator.last_source_update_entities == (
        "sensor.fridge_current",
        "sensor.fridge_power",
        "sensor.fridge_var",
    )
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_coordinator_waits_for_quiet_source_state_changes(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    callbacks = []
    changed_entity_batches: list[tuple[str, ...] | None] = []

    def fake_track_state_change_event(hass, entity_ids, callback):
        callbacks.append(callback)
        return lambda: None

    async def fake_process_update(self, *, changed_entities=None):
        changed_entity_batches.append(changed_entities)
        return self.state

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_DEBOUNCE_SECONDS",
        0.2,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_MAX_BATCH_SECONDS",
        1.0,
        raising=False,
    )
    monkeypatch.setattr(coordinator_module, "SOURCE_ANALYSIS_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        coordinator_module.EnergyAnalyzerCoordinator,
        "async_process_update",
        fake_process_update,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    await coordinator.async_start(["sensor.fridge_power"])

    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_power"}))
    await asyncio.sleep(0.15)
    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_current"}))
    await asyncio.sleep(0.1)

    assert changed_entity_batches == []

    for _ in range(20):
        if changed_entity_batches:
            break
        await asyncio.sleep(0.01)

    assert changed_entity_batches == [("sensor.fridge_current", "sensor.fridge_power")]
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_coordinator_max_source_update_batch_window(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    callbacks = []
    changed_entity_batches: list[tuple[str, ...] | None] = []

    def fake_track_state_change_event(hass, entity_ids, callback):
        callbacks.append(callback)
        return lambda: None

    async def fake_process_update(self, *, changed_entities=None):
        changed_entity_batches.append(changed_entities)
        return self.state

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_DEBOUNCE_SECONDS",
        0.05,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_MAX_BATCH_SECONDS",
        0.08,
        raising=False,
    )
    monkeypatch.setattr(coordinator_module, "SOURCE_ANALYSIS_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        coordinator_module.EnergyAnalyzerCoordinator,
        "async_process_update",
        fake_process_update,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    await coordinator.async_start(["sensor.fridge_power"])

    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_power"}))
    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_current"}))
    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_var"}))
    coordinator.source_updates._batch_started_at = (
        asyncio.get_running_loop().time() - 0.08
    )

    assert coordinator.source_updates.source_update_task is not None
    await asyncio.wait_for(coordinator.source_updates.source_update_task, timeout=1)

    assert changed_entity_batches == [
        ("sensor.fridge_current", "sensor.fridge_power", "sensor.fridge_var")
    ]
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_coordinator_passes_changed_source_entities_to_process_update(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    callbacks = []
    changed_entity_batches: list[tuple[str, ...] | None] = []

    def fake_track_state_change_event(hass, entity_ids, callback):
        callbacks.append(callback)
        return lambda: None

    async def fake_process_update(self, *, changed_entities=None):
        changed_entity_batches.append(changed_entities)
        return self.state

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_DEBOUNCE_SECONDS",
        0.01,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_MAX_BATCH_SECONDS",
        0.01,
    )
    monkeypatch.setattr(coordinator_module, "SOURCE_ANALYSIS_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        coordinator_module.EnergyAnalyzerCoordinator,
        "async_process_update",
        fake_process_update,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    await coordinator.async_start(["sensor.fridge_power"])

    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_power"}))
    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_current"}))
    assert coordinator.source_updates.source_update_task is not None
    await asyncio.wait_for(coordinator.source_updates.source_update_task, timeout=1)

    assert changed_entity_batches == [("sensor.fridge_current", "sensor.fridge_power")]
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_coordinator_reschedules_source_update_added_during_processing(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    callbacks = []
    process_calls = 0
    first_update_started = asyncio.Event()
    release_first_update = asyncio.Event()

    def fake_track_state_change_event(hass, entity_ids, callback):
        callbacks.append(callback)
        return lambda: None

    async def fake_process_update(self, *, changed_entities=None):
        nonlocal process_calls
        process_calls += 1
        if process_calls == 1:
            first_update_started.set()
            await release_first_update.wait()
        return self.state

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_DEBOUNCE_SECONDS",
        0.01,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_MAX_BATCH_SECONDS",
        0.01,
    )
    monkeypatch.setattr(coordinator_module, "SOURCE_ANALYSIS_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(
        coordinator_module.EnergyAnalyzerCoordinator,
        "async_process_update",
        fake_process_update,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    await coordinator.async_start(["sensor.fridge_power"])

    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_power"}))
    await asyncio.wait_for(first_update_started.wait(), timeout=1)

    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_current"}))
    assert coordinator.pending_source_update_entities == ("sensor.fridge_current",)

    release_first_update.set()
    await asyncio.sleep(0.05)

    assert process_calls == 2
    assert coordinator.pending_source_update_entities == ()
    assert coordinator.last_source_update_entities == ("sensor.fridge_current",)
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_coordinator_stop_cancels_pending_source_state_update(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    callbacks = []
    process_calls = 0

    def fake_track_state_change_event(hass, entity_ids, callback):
        callbacks.append(callback)
        return lambda: None

    async def fake_process_update(self, *, changed_entities=None):
        nonlocal process_calls
        process_calls += 1
        return self.state

    monkeypatch.setattr(
        coordinator_module,
        "async_track_state_change_event",
        fake_track_state_change_event,
    )
    monkeypatch.setattr(
        coordinator_module,
        "SOURCE_STATE_UPDATE_DEBOUNCE_SECONDS",
        5.0,
    )
    monkeypatch.setattr(
        coordinator_module.EnergyAnalyzerCoordinator,
        "async_process_update",
        fake_process_update,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    await coordinator.async_start(["sensor.fridge_power"])
    await callbacks[0](SimpleNamespace(data={"entity_id": "sensor.fridge_power"}))

    await coordinator.async_stop()
    await asyncio.sleep(0)

    assert process_calls == 0
    assert coordinator.pending_source_update_entities == ()
    assert coordinator.last_source_update_entities == ()


@pytest.mark.asyncio
async def test_coordinator_stop_force_saves_dirty_store() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    saved = 0

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            nonlocal saved
            saved += 1

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store=FakeStore(),
        store_data=FeatureStoreData(),
    )
    coordinator.store_persistence.mark_dirty()

    await coordinator.async_stop()

    assert saved == 1
    assert coordinator.store_persistence.dirty is False


@pytest.mark.asyncio
async def test_coordinator_stop_waits_for_source_update_before_final_save() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    processing_started = asyncio.Event()
    cancellation_finished = asyncio.Event()
    saved = 0

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            nonlocal saved
            assert cancellation_finished.is_set()
            saved += 1

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store=FakeStore(),
        store_data=FeatureStoreData(),
    )

    async def slow_update(*, changed_entities=None):
        del changed_entities
        processing_started.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            coordinator.store_persistence.mark_dirty()
            cancellation_finished.set()

    coordinator.async_process_update = slow_update
    coordinator.started = True
    coordinator.source_updates._pending_source_update_entities.add(
        "sensor.office_power"
    )
    loop_time = asyncio.get_running_loop().time()
    coordinator.source_updates._batch_started_at = loop_time
    coordinator.source_updates._latest_source_update_at = loop_time - 1.0
    task = asyncio.create_task(
        coordinator.source_updates.async_process_debounced_source_update()
    )
    coordinator.source_updates._source_update_task = task
    await processing_started.wait()

    await coordinator.async_stop()

    assert task.done()
    assert cancellation_finished.is_set()
    assert saved == 1


def _source_scoped_coordinator(
    coordinator_module: Any,
    now_holder: dict[str, datetime],
    *,
    include_mains_nilm: bool = False,
) -> Any:
    circuit_values = {
        "sensor.fridge_power": 125,
        "sensor.hvac_power": 1800,
        "sensor.well_pump_power": 700,
        "sensor.mains_power": 2625,
    }

    class FakeStates:
        def get(self, entity_id: str):
            value = circuit_values.get(entity_id)
            if value is None:
                return None
            return SimpleNamespace(
                state=str(value),
                attributes={"unit_of_measurement": "W"},
                last_updated=now_holder.get(entity_id, now_holder["value"]),
            )

    circuits = [
        {
            "circuit_id": "fridge",
            "name": "Fridge",
            "mode": "single_phase",
            "appliance_profile": "refrigerator",
            "sensors": [{"entity_id": "sensor.fridge_power", "role": "real_power"}],
        },
        {
            "circuit_id": "hvac",
            "name": "HVAC",
            "mode": "single_phase",
            "appliance_profile": "hvac",
            "sensors": [{"entity_id": "sensor.hvac_power", "role": "real_power"}],
        },
        {
            "circuit_id": "well_pump",
            "name": "Well Pump",
            "mode": "single_phase",
            "appliance_profile": "well_pump",
            "sensors": [{"entity_id": "sensor.well_pump_power", "role": "real_power"}],
        },
    ]
    if include_mains_nilm:
        circuits.insert(
            0,
            {
                "circuit_id": "mains",
                "name": "Mains NILM",
                "mode": "mains_nilm",
                "appliance_profile": "mains_nilm",
                "sensors": [{"entity_id": "sensor.mains_power", "role": "real_power"}],
            },
        )

    options = {CONF_ENABLE_EXPERIMENTAL_NILM: True} if include_mains_nilm else {}
    return coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={CONF_CIRCUITS: circuits},
        options=options,
        store_data=FeatureStoreData(),
        now_fn=lambda: now_holder["value"],
    )


def _record_source_scoped_update_work(coordinator: Any) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {
        "pipeline": [],
        "nilm": [],
        "cross_samples": [],
        "recommendation_rebuilds": [],
        "recommendation_notifications": [],
    }

    async def fake_process_circuit(config, sample, context):
        calls["pipeline"].append(config.circuit_id)
        return [], []

    async def fake_cross_circuit(samples, now_or_context):
        calls["cross_samples"].append(
            [config.circuit_id for config, _sample in samples]
        )
        return []

    async def fake_process_sample(config, sample, events, context=None):
        calls["nilm"].append(config.circuit_id)
        return []

    def fake_rebuild_settings(now, *, circuit_id=None):
        calls["recommendation_rebuilds"].append((now, circuit_id))
        return False

    async def fake_notify_settings():
        calls["recommendation_notifications"].append(coordinator.current_time())

    async def fake_sync_repairs(*args):
        return None

    coordinator.pipeline.async_process_circuit = fake_process_circuit
    coordinator.pipeline.async_process_cross_circuit = fake_cross_circuit
    coordinator.nilm_controller.async_process_sample = fake_process_sample
    coordinator._rebuild_setting_recommendations = fake_rebuild_settings
    notify_settings = "async_notify_settings_recommendations_if_needed"
    setattr(coordinator.notification_controller, notify_settings, fake_notify_settings)
    coordinator._sync_data_quality_repairs = fake_sync_repairs
    coordinator._sync_setup_health_repairs = fake_sync_repairs
    coordinator.environment_context.observe_water_context = lambda _config, _now: None
    return calls


@pytest.mark.asyncio
async def test_source_update_processes_only_changed_circuit_pipeline() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 6, 2, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(coordinator_module, now_holder)
    calls = _record_source_scoped_update_work(coordinator)
    untouched_alert = AlertEvidence(
        timestamp=now_holder["value"],
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="HVAC runtime changed.",
        feature="run_cycle_duration_s",
        change_ratio=0.4,
    )
    coordinator.state.active_alerts_by_circuit = {"hvac": [untouched_alert]}
    coordinator.state.anomaly_score_by_circuit = {"hvac": 0.4}
    coordinator.store_data.alerts.append(untouched_alert)

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert calls["pipeline"] == ["fridge"]
    assert calls["nilm"] == []
    assert calls["cross_samples"] == [["fridge", "hvac", "well_pump"]]
    assert coordinator.state.latest_real_power_w_by_circuit == {
        "fridge": 125.0,
        "hvac": 1800.0,
        "well_pump": 700.0,
    }
    assert coordinator.state.active_alerts_by_circuit == {"hvac": [untouched_alert]}
    assert coordinator.state.anomaly_score_by_circuit["hvac"] == 0.4


@pytest.mark.asyncio
async def test_source_update_clears_overlapping_schedule_and_utility_alerts(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 7, 13, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(coordinator_module, now_holder)
    _record_source_scoped_update_work(coordinator)
    coordinator.store_data.appliance_schedule_settings = {
        "circuit:hvac": {"enabled": True}
    }
    coordinator.store_data.utility_comparison_settings_by_circuit = {"hvac": {}}
    schedule_alert = AlertEvidence(
        timestamp=now_holder["value"] - timedelta(minutes=5),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="HVAC ran outside its expected schedule.",
        feature="running_outside_expected_schedule",
    )
    utility_alert = AlertEvidence(
        timestamp=now_holder["value"] - timedelta(minutes=5),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="Utility comparison mismatch.",
        feature="utility_energy_mismatch",
    )
    runtime_alert = AlertEvidence(
        timestamp=now_holder["value"] - timedelta(minutes=5),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="HVAC runtime changed.",
        feature="run_cycle_duration_s",
    )
    coordinator.state.active_alerts_by_circuit = {
        "hvac": [schedule_alert, utility_alert, runtime_alert]
    }
    coordinator.store_data.alerts.extend((schedule_alert, utility_alert, runtime_alert))
    sync_notifications = AsyncMock()
    coordinator.notification_controller.async_sync_alert_notifications = (
        sync_notifications
    )
    monkeypatch.setattr(
        coordinator_module,
        "refresh_expected_schedule_contexts",
        lambda coordinator, now: [],
    )

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert coordinator.state.active_alerts_by_circuit["hvac"] == [runtime_alert]
    sync_notifications.assert_awaited_once_with({"fridge", "hvac"})


@pytest.mark.asyncio
async def test_source_update_preserves_ongoing_schedule_alert(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 7, 13, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(coordinator_module, now_holder)
    _record_source_scoped_update_work(coordinator)
    coordinator.store_data.appliance_schedule_settings = {
        "circuit:fridge": {"enabled": True}
    }
    alert = AlertEvidence(
        timestamp=now_holder["value"] - timedelta(minutes=5),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Fridge missed its expected schedule.",
        feature="expected_schedule_missed",
        features={"appliance_key": "circuit:fridge"},
    )
    coordinator.state.learning_by_circuit["fridge"] = False
    coordinator.state.active_alerts_by_circuit = {"fridge": [alert]}
    coordinator.store_data.alerts.append(alert)

    def refresh(current_coordinator, timestamp):
        del timestamp
        current_coordinator.state.expected_schedule_by_appliance = {
            "circuit:fridge": {"alert_ready": True}
        }
        return []

    monkeypatch.setattr(
        coordinator_module,
        "refresh_expected_schedule_contexts",
        refresh,
    )
    coordinator.notification_controller.async_sync_alert_notifications = AsyncMock()

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert coordinator.state.active_alerts_by_circuit["fridge"] == [alert]


@pytest.mark.asyncio
async def test_source_update_clears_utility_alerts_for_all_comparison_circuits() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 7, 13, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(coordinator_module, now_holder)
    _record_source_scoped_update_work(coordinator)
    coordinator.store_data.utility_comparison_settings_by_circuit = {"hvac": {}}
    utility_alert = AlertEvidence(
        timestamp=now_holder["value"] - timedelta(minutes=5),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="Utility comparison mismatch.",
        feature="utility_energy_mismatch",
    )
    runtime_alert = AlertEvidence(
        timestamp=now_holder["value"] - timedelta(minutes=5),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="HVAC runtime changed.",
        feature="run_cycle_duration_s",
    )
    coordinator.state.active_alerts_by_circuit = {
        "hvac": [utility_alert, runtime_alert]
    }
    coordinator.store_data.alerts.extend((utility_alert, runtime_alert))
    sync_notifications = AsyncMock()
    coordinator.notification_controller.async_sync_alert_notifications = (
        sync_notifications
    )

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert coordinator.state.active_alerts_by_circuit["hvac"] == [runtime_alert]
    sync_notifications.assert_awaited_once_with({"fridge", "hvac"})


@pytest.mark.asyncio
async def test_source_update_yields_between_ux_circuit_refreshes() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 7, 18, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(coordinator_module, now_holder)
    _record_source_scoped_update_work(coordinator)
    calls: list[str] = []

    def fake_refresh_ux_state(config, sample, now, context=None, **history):
        del sample, now, context, history
        calls.append(config.circuit_id)
        asyncio.get_running_loop().call_soon(
            calls.append,
            f"tick:{config.circuit_id}",
        )

    coordinator._refresh_ux_state = fake_refresh_ux_state

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert calls == [
        "fridge",
        "tick:fridge",
        "hvac",
        "tick:hvac",
        "well_pump",
        "tick:well_pump",
    ]


@pytest.mark.asyncio
async def test_source_update_reuses_per_circuit_ux_history() -> None:
    """Catch every UX refresh rescanning the full retained event list."""
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 7, 25, 12, 0, tzinfo=UTC)
    coordinator = _source_scoped_coordinator(
        coordinator_module,
        {"value": now},
    )
    _record_source_scoped_update_work(coordinator)

    class CountingEvents(list[CircuitEvent]):
        iterations = 0

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    retained_events = CountingEvents(
        [
            CircuitEvent(
                timestamp=now - timedelta(minutes=10),
                circuit_id="fridge",
                event_type=EventType.START,
            ),
            CircuitEvent(
                timestamp=now - timedelta(minutes=5),
                circuit_id="hvac",
                event_type=EventType.STOP,
            ),
        ]
    )
    coordinator.store_data.events = retained_events
    coordinator.store_data.alerts = [
        AlertEvidence(
            timestamp=now - timedelta(minutes=2),
            circuit_id="hvac",
            severity=Severity.WARNING,
            message="HVAC alert",
        )
    ]
    captured_events: dict[str, list[CircuitEvent]] = {}
    captured_alerts: dict[str, list[AlertEvidence]] = {}

    def fake_refresh_ux_state(
        config,
        sample,
        timestamp,
        context=None,
        *,
        circuit_events=None,
        circuit_alerts=None,
        baseline_inputs=None,
    ):
        del sample, timestamp, context, baseline_inputs
        captured_events[config.circuit_id] = list(circuit_events or [])
        captured_alerts[config.circuit_id] = list(circuit_alerts or [])

    coordinator._refresh_ux_state = fake_refresh_ux_state

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert retained_events.iterations == 1
    assert {
        circuit_id: [event.circuit_id for event in events]
        for circuit_id, events in captured_events.items()
    } == {
        "fridge": ["fridge"],
        "hvac": ["hvac"],
        "well_pump": [],
    }
    assert {
        circuit_id: [alert.circuit_id for alert in alerts]
        for circuit_id, alerts in captured_alerts.items()
    } == {
        "fridge": [],
        "hvac": ["hvac"],
        "well_pump": [],
    }


@pytest.mark.asyncio
async def test_source_update_unknown_entity_falls_back_to_full_processing() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 6, 2, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(coordinator_module, now_holder)
    calls = _record_source_scoped_update_work(coordinator)

    await coordinator.async_process_update(
        changed_entities=("sensor.outdoor_temperature",),
    )

    assert calls["pipeline"] == ["fridge", "hvac", "well_pump"]
    assert calls["nilm"] == []
    assert calls["cross_samples"] == [["fridge", "hvac", "well_pump"]]


@pytest.mark.asyncio
async def test_source_update_includes_mains_nilm_when_known_load_changes() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 6, 2, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(
        coordinator_module,
        now_holder,
        include_mains_nilm=True,
    )
    calls = _record_source_scoped_update_work(coordinator)

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert calls["pipeline"] == ["mains", "fridge"]
    assert calls["nilm"] == ["mains"]
    assert calls["cross_samples"] == [["mains", "fridge", "hvac", "well_pump"]]


@pytest.mark.asyncio
async def test_direct_update_does_not_append_residual_trace_without_mains_update(
) -> None:
    """The coordinator must not relabel an unchanged mains sample as current."""
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    now_holder = {
        "value": now,
        "sensor.mains_power": now,
        "sensor.fridge_power": now,
    }
    coordinator = _source_scoped_coordinator(
        coordinator_module,
        now_holder,
        include_mains_nilm=True,
    )

    await coordinator.async_process_update(
        changed_entities=("sensor.mains_power",),
    )
    processor = coordinator.nilm_controller._sample_processor  # noqa: SLF001
    trace = processor._residual_power_trace_by_circuit["mains"]  # noqa: SLF001
    assert len(trace) == 1
    first_point = trace[0]

    now_holder["value"] = now + timedelta(seconds=10)
    now_holder["sensor.fridge_power"] = now_holder["value"]
    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    trace = processor._residual_power_trace_by_circuit["mains"]  # noqa: SLF001
    assert tuple(trace) == (first_point,)


@pytest.mark.asyncio
async def test_source_update_reuses_processing_context_for_runtime_processors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now_holder = {"value": datetime(2026, 6, 2, 12, 0, tzinfo=UTC)}
    coordinator = _source_scoped_coordinator(
        coordinator_module,
        now_holder,
        include_mains_nilm=True,
    )
    original_build = coordinator.context_builder.build
    build_calls: list[datetime] = []

    def counting_build(now: datetime):
        build_calls.append(now)
        return original_build(now)

    async def fake_process_circuit(config, sample, context):
        return [], []

    async def fake_notify_settings():
        return None

    async def fake_sync_repairs(*args):
        return None

    coordinator.context_builder.build = counting_build
    coordinator.pipeline.async_process_circuit = fake_process_circuit
    coordinator._rebuild_setting_recommendations = lambda _now, *, circuit_id=None: (
        False
    )
    notify_settings = "async_notify_settings_recommendations_if_needed"
    monkeypatch.setattr(
        coordinator.notification_controller,
        notify_settings,
        fake_notify_settings,
    )
    coordinator._sync_data_quality_repairs = fake_sync_repairs
    coordinator._sync_setup_health_repairs = fake_sync_repairs
    coordinator.environment_context.observe_water_context = lambda _config, _now: None

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert build_calls == [now_holder["value"]]


@pytest.mark.asyncio
async def test_frequent_source_updates_throttle_recommendation_work() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    now_holder = {"value": now}
    coordinator = _source_scoped_coordinator(coordinator_module, now_holder)
    calls = _record_source_scoped_update_work(coordinator)

    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )
    now_holder["value"] = now + timedelta(seconds=5)
    await coordinator.async_process_update(
        changed_entities=("sensor.fridge_power",),
    )

    assert calls["recommendation_rebuilds"] == [(now, None)]
    assert calls["recommendation_notifications"] == [now]


@pytest.mark.asyncio
async def test_dirty_store_save_throttles_retention_but_direct_apply_still_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    store_data = FeatureStoreData()
    saved = 0

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            nonlocal saved
            saved += 1

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        store=FakeStore(),
        store_data=store_data,
        now_fn=lambda: now,
    )
    retention_calls: list[datetime] = []

    def fake_apply_retention(timestamp: datetime) -> None:
        retention_calls.append(timestamp)

    monkeypatch.setattr(
        coordinator.store_persistence,
        "apply_retention",
        fake_apply_retention,
    )

    coordinator.store_persistence.mark_dirty()
    await coordinator.store_persistence.async_save_if_dirty(now)
    coordinator.store_persistence.mark_dirty()
    await coordinator.store_persistence.async_save_if_dirty(now + timedelta(seconds=5))
    coordinator._apply_retention(now + timedelta(seconds=10))
    coordinator.store_persistence.mark_dirty()
    await coordinator.store_persistence.async_save_if_dirty(now + timedelta(seconds=75))

    assert saved == 3
    assert retention_calls == [
        now,
        now + timedelta(seconds=10),
        now + timedelta(seconds=75),
    ]


@pytest.mark.asyncio
async def test_source_dirty_store_save_is_throttled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    saved = 0

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            nonlocal saved
            saved += 1

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        store=FakeStore(),
        store_data=FeatureStoreData(),
        now_fn=lambda: now,
    )
    retention_calls: list[datetime] = []

    monkeypatch.setattr(
        coordinator.store_persistence,
        "apply_retention",
        lambda timestamp: retention_calls.append(timestamp),
    )

    coordinator.store_persistence.mark_dirty()
    await coordinator.store_persistence.async_save_if_dirty(now, force=False)
    coordinator.store_persistence.mark_dirty()
    await coordinator.store_persistence.async_save_if_dirty(
        now + timedelta(seconds=5),
        force=False,
    )
    await coordinator.store_persistence.async_save_if_dirty(
        now + timedelta(seconds=35),
        force=False,
    )
    assert saved == 1
    assert coordinator.store_persistence.dirty is True
    await coordinator.store_persistence.async_save_if_dirty(
        now + timedelta(seconds=120),
        force=False,
    )

    assert saved == 2
    assert retention_calls == [now, now + timedelta(seconds=120)]
    assert coordinator.store_persistence.dirty is False


@pytest.mark.asyncio
async def test_quiet_source_flushes_throttled_data_and_retries(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        store_persistence,
    )

    monkeypatch.setattr(
        store_persistence, "STORE_DIRTY_SAVE_INTERVAL", timedelta(milliseconds=20)
    )
    flushed = asyncio.Event()
    snapshots = []

    class Store:
        async def async_save(self):
            snapshots.append(dict(self.data.learning_started_at_by_circuit))
            if len(snapshots) == 2:
                raise OSError("transient failure")
            if len(snapshots) == 3:
                flushed.set()

    coordinator = EnergyAnalyzerCoordinator(SimpleNamespace(data={}), store=Store())
    manager = coordinator.store_persistence
    now = coordinator.current_time()
    manager.mark_dirty()
    await manager.async_save_if_dirty(now)
    coordinator.store_data.learning_started_at_by_circuit["fridge"] = now.isoformat()
    for _ in range(2):
        manager.mark_dirty()
        await manager.async_save_if_dirty(now, force=False)
    assert snapshots == [{}]
    await asyncio.wait_for(flushed.wait(), 1)
    assert snapshots[1:] == [{"fridge": now.isoformat()}] * 2
    assert not manager.dirty


@pytest.mark.asyncio
async def test_dirty_store_retries_when_data_changes_during_save() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    first_save_started = asyncio.Event()
    release_first_save = asyncio.Event()
    saved: list[dict[str, str]] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(dict(self.data.learning_started_at_by_circuit))
            if len(saved) == 1:
                first_save_started.set()
                await release_first_save.wait()
                raise RuntimeError("dictionary changed size during iteration")

    store_data = FeatureStoreData()
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        store=FakeStore(),
        store_data=store_data,
        now_fn=lambda: now,
    )
    coordinator.store_persistence.mark_dirty()
    save_task = asyncio.create_task(
        coordinator.store_persistence.async_save_if_dirty(now),
    )
    await first_save_started.wait()

    store_data.learning_started_at_by_circuit["fridge"] = now.isoformat()
    coordinator.store_persistence.mark_dirty()
    release_first_save.set()
    await save_task

    assert saved == [{}, {"fridge": now.isoformat()}]
    assert coordinator.store_persistence.dirty is False


@pytest.mark.asyncio
async def test_setup_entry_stores_and_unload_stops_coordinator_without_ha() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        async_setup_entry,
        async_unload_entry,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    class FakeConfigEntries:
        def __init__(self) -> None:
            self.forwarded = []
            self.unloaded = []

        async def async_forward_entry_setups(self, entry, platforms) -> None:
            self.forwarded.append((entry, platforms))

        async def async_unload_platforms(self, entry, platforms) -> bool:
            self.unloaded.append((entry, platforms))
            return True

    hass = SimpleNamespace(data={}, config_entries=FakeConfigEntries())
    entry = _ConfigEntry(
        entry_id="entry-1",
        data={CONF_SOURCE_ENTITIES: ["sensor.fridge_power"]},
    )

    assert await async_setup_entry(hass, entry) is True

    coordinator = hass.data[DOMAIN]["entry-1"]
    assert isinstance(coordinator, EnergyAnalyzerCoordinator)
    assert coordinator.source_entities == ("sensor.fridge_power",)
    assert coordinator.started is True
    assert hass.config_entries.forwarded

    assert await async_unload_entry(hass, entry) is True

    assert coordinator.started is False
    assert hass.data[DOMAIN] == {}
    assert hass.config_entries.unloaded


@pytest.mark.asyncio
async def test_setup_entry_rolls_back_forwarding_failure() -> None:
    from custom_components.circuitsetup_energy_analyzer import async_setup_entry

    class FakeConfigEntries:
        async def async_forward_entry_setups(self, entry, platforms) -> None:
            raise RuntimeError("forward failed")

    hass = SimpleNamespace(data={}, config_entries=FakeConfigEntries())
    entry = _ConfigEntry(
        entry_id="entry-1",
        data={CONF_SOURCE_ENTITIES: ["sensor.fridge_power"]},
    )

    with pytest.raises(RuntimeError, match="forward failed"):
        await async_setup_entry(hass, entry)

    assert hass.data[DOMAIN] == {}


@pytest.mark.asyncio
async def test_setup_entry_listens_to_synthetic_mains_source_entities() -> None:
    from custom_components.circuitsetup_energy_analyzer import async_setup_entry

    class FakeConfigEntries:
        async def async_forward_entry_setups(self, entry, platforms) -> None:
            return None

        async def async_unload_platforms(self, entry, platforms) -> bool:
            return True

    hass = SimpleNamespace(data={}, config_entries=FakeConfigEntries())
    entry = _ConfigEntry(
        entry_id="entry-1",
        data={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        options={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_MAINS_SOURCE_ENTITIES: ["sensor.mains_l1_power"],
        },
    )

    assert await async_setup_entry(hass, entry) is True

    coordinator = hass.data[DOMAIN]["entry-1"]
    assert coordinator.source_entities == ("sensor.mains_l1_power",)
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_setup_entry_listens_to_outdoor_temperature_entity() -> None:
    from custom_components.circuitsetup_energy_analyzer import async_setup_entry

    class FakeConfigEntries:
        async def async_forward_entry_setups(self, entry, platforms) -> None:
            return None

        async def async_unload_platforms(self, entry, platforms) -> bool:
            return True

    hass = SimpleNamespace(data={}, config_entries=FakeConfigEntries())
    entry = _ConfigEntry(
        entry_id="entry-1",
        data={
            CONF_SOURCE_ENTITIES: ["sensor.hvac_power"],
            CONF_OUTDOOR_TEMPERATURE_ENTITY: "sensor.outdoor_temperature",
        },
    )

    assert await async_setup_entry(hass, entry) is True

    coordinator = hass.data[DOMAIN]["entry-1"]
    assert coordinator.source_entities == (
        "sensor.hvac_power",
        "sensor.outdoor_temperature",
    )
    await coordinator.async_stop()


def test_coordinator_imports_configured_utility_and_advanced_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "refrigerator",
                    "name": "Refrigerator",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                },
                {
                    "circuit_id": "mains",
                    "name": "Mains NILM",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [],
                },
            ],
            CONF_UTILITY_COMPARISON_SETTINGS: {
                "mains": {
                    "utility_energy_entity": "sensor.opower_current_bill_usage",
                    "utility_statistic_id": "opower:utility_elec_consumption",
                    "utility_source_type": "statistics",
                    "utility_statistic_period": "day",
                    "measured_energy_entities": ["sensor.panel_import_energy"],
                    "tolerance_percent": 8.5,
                },
            },
            CONF_ADVANCED_SETTINGS: {
                "refrigerator": {
                    "preset": "sensitive",
                    "operating_on_threshold_w": 30.0,
                    "operating_off_threshold_w": 12.0,
                    "operating_on_dwell_seconds": 14.0,
                    "operating_off_dwell_seconds": 50.0,
                    "operating_merge_gap_seconds": 95.0,
                    "window_days": 14,
                    "daily_spike_ratio": 0.35,
                    "daily_goal_kwh": 2.5,
                    "goal_alert_ratio": 0.9,
                    "max_active_minutes": 120,
                    "max_idle_minutes": 480,
                    "cycle_start_day": 15,
                    "budget_kwh": 90.0,
                    "budget_alert_ratio": 0.85,
                    "min_elapsed_days": 5,
                    "default_rate_per_kwh": 0.18,
                    "tou_rate_per_kwh": 0.42,
                    "tou_start": "16:00",
                    "tou_end": "21:00",
                    "tou_weekdays": "0,1,2,3,4",
                    "tou_name": "Peak",
                    "window_minutes": 30,
                    "demand_limit_w": 1200.0,
                    "breaker_amps": 20.0,
                    "warning_ratio": 0.8,
                    "window_hours": 72,
                    "standby_threshold_w": 6.0,
                    "always_on_alert_w": 12.0,
                    "min_samples": 36,
                    "leg_imbalance_warning_ratio": 0.4,
                    "leg_imbalance_min_total_power_w": 800.0,
                    "apparent_power_tolerance_percent": 12.0,
                    "power_factor_tolerance": 0.08,
                    "minimum_apparent_power_va": 120.0,
                    "balance_negative_tolerance_w": 250.0,
                    "solar_export_tolerance_w": 150.0,
                    "solar_surplus_threshold_w": 750.0,
                    "high_solar_surplus_threshold_w": 2000.0,
                    "flexible_load_running_threshold_w": 175.0,
                },
            },
        },
    )

    assert coordinator.store_data.utility_comparison_settings_by_circuit["mains"] == {
        "utility_energy_entity": "sensor.opower_current_bill_usage",
        "utility_statistic_id": "opower:utility_elec_consumption",
        "utility_source_type": "statistics",
        "utility_statistic_period": "day",
        "measured_energy_entities": ["sensor.panel_import_energy"],
        "tolerance_percent": 8.5,
    }
    assert coordinator.store_data.sensitivity_by_circuit["refrigerator"] == "sensitive"
    assert coordinator.store_data.operating_detection_settings_by_circuit[
        "refrigerator"
    ] == {
        "operating_on_threshold_w": 30.0,
        "operating_off_threshold_w": 12.0,
        "operating_on_dwell_seconds": 14.0,
        "operating_off_dwell_seconds": 50.0,
        "operating_merge_gap_seconds": 95.0,
    }
    assert coordinator.store_data.energy_usage_settings_by_circuit["refrigerator"] == {
        "window_days": 14,
        "daily_spike_ratio": 0.35,
    }
    assert coordinator.store_data.energy_goal_settings_by_circuit["refrigerator"] == {
        "daily_goal_kwh": 2.5,
        "goal_alert_ratio": 0.9,
    }
    assert coordinator.store_data.activity_alert_settings_by_circuit[
        "refrigerator"
    ] == {
        "max_active_minutes": 120,
        "max_idle_minutes": 480,
    }
    assert coordinator.store_data.billing_settings_by_circuit["refrigerator"] == {
        "cycle_start_day": 15,
        "budget_kwh": 90.0,
        "budget_alert_ratio": 0.85,
        "min_elapsed_days": 5,
    }
    assert coordinator.store_data.cost_settings_by_circuit["refrigerator"] == {
        "cycle_start_day": 15,
        "default_rate_per_kwh": 0.18,
        "tou_rate_per_kwh": 0.42,
        "tou_start": "16:00",
        "tou_end": "21:00",
        "tou_weekdays": "0,1,2,3,4",
        "tou_name": "Peak",
    }
    assert coordinator.store_data.demand_settings_by_circuit["refrigerator"] == {
        "window_minutes": 30,
        "demand_limit_w": 1200.0,
    }
    assert coordinator.store_data.capacity_settings_by_circuit["refrigerator"] == {
        "breaker_amps": 20.0,
        "warning_ratio": 0.8,
    }
    assert coordinator.store_data.standby_settings_by_circuit["refrigerator"] == {
        "window_hours": 72,
        "standby_threshold_w": 6.0,
        "always_on_alert_w": 12.0,
        "min_samples": 36,
    }
    assert coordinator.store_data.leg_imbalance_settings_by_circuit["refrigerator"] == {
        "warning_ratio": 0.4,
        "minimum_total_power_w": 800.0,
    }
    assert coordinator.store_data.metric_consistency_settings_by_circuit[
        "refrigerator"
    ] == {
        "apparent_power_tolerance_percent": 12.0,
        "power_factor_tolerance": 0.08,
        "minimum_apparent_power_va": 120.0,
    }
    assert coordinator.store_data.balance_settings_by_circuit["refrigerator"] == {
        "negative_tolerance_w": 250.0,
    }
    assert coordinator.store_data.solar_flow_settings_by_circuit["refrigerator"] == {
        "export_tolerance_w": 150.0,
        "solar_surplus_threshold_w": 750.0,
        "high_solar_surplus_threshold_w": 2000.0,
        "flexible_load_running_threshold_w": 175.0,
    }


def test_coordinator_replaces_store_advanced_settings_after_section_reset() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "refrigerator",
                    "name": "Refrigerator",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "refrigerator": {
                    "preset": "balanced",
                    "standby_threshold_w": 7.0,
                }
            },
        },
        store_data=FeatureStoreData(
            sensitivity_by_circuit={
                "refrigerator": "sensitive",
                "freezer": "quiet",
            },
            operating_detection_settings_by_circuit={
                "refrigerator": {"operating_off_threshold_w": 10.0},
                "freezer": {"operating_off_threshold_w": 8.0},
            },
            energy_usage_settings_by_circuit={
                "refrigerator": {"daily_spike_ratio": 0.35},
                "freezer": {"daily_spike_ratio": 0.4},
            },
            standby_settings_by_circuit={
                "refrigerator": {"standby_threshold_w": 6.0},
                "freezer": {"standby_threshold_w": 5.0},
            },
        ),
    )

    assert coordinator.store_data.sensitivity_by_circuit == {
        "refrigerator": "balanced",
        "freezer": "quiet",
    }
    assert coordinator.store_data.operating_detection_settings_by_circuit == {
        "freezer": {"operating_off_threshold_w": 8.0},
    }
    assert coordinator.store_data.energy_usage_settings_by_circuit == {
        "freezer": {"daily_spike_ratio": 0.4},
    }
    assert coordinator.store_data.standby_settings_by_circuit == {
        "refrigerator": {"standby_threshold_w": 7.0},
        "freezer": {"standby_threshold_w": 5.0},
    }


def test_coordinator_clears_store_advanced_settings_after_full_reset() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "refrigerator",
                    "name": "Refrigerator",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        options={CONF_ADVANCED_SETTINGS: {"refrigerator": {}}},
        store_data=FeatureStoreData(
            sensitivity_by_circuit={
                "refrigerator": "sensitive",
                "freezer": "quiet",
            },
            operating_detection_settings_by_circuit={
                "refrigerator": {"operating_off_threshold_w": 10.0},
            },
            energy_usage_settings_by_circuit={
                "refrigerator": {"daily_spike_ratio": 0.35},
                "freezer": {"daily_spike_ratio": 0.4},
            },
            energy_goal_settings_by_circuit={
                "refrigerator": {"daily_goal_kwh": 2.5},
            },
            activity_alert_settings_by_circuit={
                "refrigerator": {"max_active_minutes": 120},
            },
            billing_settings_by_circuit={
                "refrigerator": {"budget_kwh": 90.0},
            },
            cost_settings_by_circuit={
                "refrigerator": {"default_rate_per_kwh": 0.18},
            },
            demand_settings_by_circuit={
                "refrigerator": {"demand_limit_w": 1200.0},
            },
            capacity_settings_by_circuit={
                "refrigerator": {"warning_ratio": 0.8},
            },
            standby_settings_by_circuit={
                "refrigerator": {"standby_threshold_w": 6.0},
            },
            leg_imbalance_settings_by_circuit={
                "refrigerator": {"warning_ratio": 0.4},
            },
            metric_consistency_settings_by_circuit={
                "refrigerator": {"power_factor_tolerance": 0.08},
            },
            balance_settings_by_circuit={
                "refrigerator": {"negative_tolerance_w": 250.0},
            },
            solar_flow_settings_by_circuit={
                "refrigerator": {"solar_surplus_threshold_w": 750.0},
            },
        ),
    )

    assert coordinator.store_data.sensitivity_by_circuit == {"freezer": "quiet"}
    assert coordinator.store_data.energy_usage_settings_by_circuit == {
        "freezer": {"daily_spike_ratio": 0.4},
    }
    assert (
        "refrigerator"
        not in coordinator.store_data.operating_detection_settings_by_circuit
    )
    assert "refrigerator" not in coordinator.store_data.energy_goal_settings_by_circuit
    assert (
        "refrigerator" not in coordinator.store_data.activity_alert_settings_by_circuit
    )
    assert "refrigerator" not in coordinator.store_data.billing_settings_by_circuit
    assert "refrigerator" not in coordinator.store_data.cost_settings_by_circuit
    assert "refrigerator" not in coordinator.store_data.demand_settings_by_circuit
    assert "refrigerator" not in coordinator.store_data.capacity_settings_by_circuit
    assert "refrigerator" not in coordinator.store_data.standby_settings_by_circuit
    assert (
        "refrigerator" not in coordinator.store_data.leg_imbalance_settings_by_circuit
    )
    assert (
        "refrigerator"
        not in coordinator.store_data.metric_consistency_settings_by_circuit
    )
    assert "refrigerator" not in coordinator.store_data.balance_settings_by_circuit
    assert "refrigerator" not in coordinator.store_data.solar_flow_settings_by_circuit


@pytest.mark.asyncio
async def test_runtime_update_tracks_mature_real_power_without_alert(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    now_holder = {"value": now}
    notifications: list[AlertEvidence] = []
    notification_kwargs: list[dict[str, object]] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)
        notification_kwargs.append(kwargs)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def __init__(self) -> None:
            self._states = {
                "sensor.fridge_power": SimpleNamespace(
                    state="170",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=now,
                )
            }

        def get(self, entity_id: str):
            state = self._states[entity_id]
            state.last_updated = now_holder["value"]
            return state

    hass = SimpleNamespace(states=FakeStates(), data={DOMAIN: {}})
    store_data = FeatureStoreData(
        events=[
            CircuitEvent(
                timestamp=now - timedelta(hours=cycle_index + 1),
                circuit_id="fridge",
                event_type=EventType.START,
            )
            for cycle_index in range(20)
        ],
        baselines={
            "fridge:real_power": BaselineStats(
                feature="real_power",
                sample_count=20,
                median=100.0,
                mad=5.0,
                p10=90.0,
                p90=110.0,
                confidence=1.0,
            )
        },
        energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        hass,
        entry_id="entry-1",
        entry_data={
            CONF_SOURCE_ENTITIES: ["sensor.fridge_power"],
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                            "unit": "W",
                        }
                    ],
                    "retention_mode": RetentionMode.STANDARD.value,
                }
            ],
        },
        store_data=store_data,
        now_fn=lambda: now_holder["value"],
    )

    await coordinator.async_process_update()
    now_holder["value"] = now + timedelta(minutes=1)
    await coordinator.async_process_update()
    now_holder["value"] = now + timedelta(minutes=2)
    await coordinator.async_process_update()

    assert "fridge" not in coordinator.state.last_event_by_circuit
    assert coordinator.state.operating_state_by_circuit["fridge"] == "running"
    assert coordinator.state.learning_by_circuit["fridge"] is False
    assert coordinator.state.anomaly_score_by_circuit.get("fridge", 0.0) == 0.0
    assert coordinator.state.active_alerts_by_circuit.get("fridge", []) == []
    assert notifications == []
    assert notification_kwargs == []


@pytest.mark.asyncio
async def test_runtime_tracks_latest_real_power_for_running_binary_sensors() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.washer_power"
            return SimpleNamespace(
                state="35",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "mode": "single_phase",
                    "appliance_profile": "washer",
                    "sensors": [
                        {
                            "entity_id": "sensor.washer_power",
                            "role": "real_power",
                            "unit": "W",
                        }
                    ],
                    "retention_mode": RetentionMode.STANDARD.value,
                }
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.latest_real_power_w_by_circuit == {"washer": 35.0}


@pytest.mark.asyncio
async def test_runtime_tracks_config_metadata_for_dashboard_sensors() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.solar_power"
            return SimpleNamespace(
                state="-1200",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "solar",
                    "name": "Solar Inverter",
                    "mode": "dual_phase",
                    "appliance_profile": "solar_inverter",
                    "power_flow": "generation",
                    "sensors": [
                        {
                            "entity_id": "sensor.solar_power",
                            "role": "real_power",
                            "unit": "W",
                        }
                    ],
                    "retention_mode": RetentionMode.STANDARD.value,
                }
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.circuit_mode_by_circuit == {
        "solar": "Dual Phase",
    }
    assert coordinator.state.power_flow_by_circuit == {
        "solar": "Generation / Solar Export",
    }


@pytest.mark.asyncio
async def test_runtime_refreshes_recent_activity_timeline_from_store() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 18, 0, tzinfo=UTC)
    event = CircuitEvent(
        timestamp=now - timedelta(minutes=20),
        circuit_id="fridge",
        event_type=EventType.START,
        severity=Severity.INFO,
    )
    old_event = CircuitEvent(
        timestamp=now - timedelta(days=3),
        circuit_id="fridge",
        event_type=EventType.STOP,
        severity=Severity.INFO,
    )
    alert = AlertEvidence(
        timestamp=now - timedelta(minutes=5),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue: Fridge cycle duration changed.",
        feature="cycle_duration",
        observed_value=45.0,
        baseline_value=30.0,
        change_ratio=0.5,
        repeated_count=3,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(events=[old_event, event], alerts=[alert]),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert (
        coordinator.state.recent_activity_by_circuit["fridge"]
        == "Possible issue: Cycle Duration"
    )
    assert coordinator.state.recent_activity_count_by_circuit["fridge"] == 2
    assert coordinator.state.recent_activity_timeline_by_circuit["fridge"] == {
        "status": "activity",
        "window_hours": 24,
        "total_count": 2,
        "event_count": 1,
        "alert_count": 1,
        "observation_count": 0,
        "latest_title": "Possible issue: Cycle Duration",
        "latest_timestamp": alert.timestamp.isoformat(),
        "items": [
            {
                "timestamp": alert.timestamp.isoformat(),
                "kind": "alert",
                "title": "Possible issue: Cycle Duration",
                "detail": "Possible issue: Fridge cycle duration changed.",
                "severity": "warning",
                "feature": "cycle_duration",
                "feature_name": "Cycle Duration",
                "event_type": None,
                "observed_value": 45.0,
                "baseline_value": 30.0,
                "change_ratio": 0.5,
                "repeated_count": 3,
            },
            {
                "timestamp": event.timestamp.isoformat(),
                "kind": "event",
                "title": "Start",
                "detail": "Observed start event.",
                "severity": "info",
                "feature": None,
                "event_type": "start",
                "observed_value": None,
                "baseline_value": None,
                "change_ratio": None,
                "repeated_count": None,
            },
        ],
    }


@pytest.mark.asyncio
async def test_runtime_retains_recent_observations_across_refreshes() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.alerting import Observation
    from custom_components.circuitsetup_energy_analyzer.const import CONF_CIRCUITS
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )
    from custom_components.circuitsetup_energy_analyzer.storage import FeatureStoreData

    now_holder = {"value": datetime(2026, 6, 18, 12, 0, tzinfo=UTC)}

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.fridge_power"
            return SimpleNamespace(
                state="5",
                attributes={"unit_of_measurement": "W"},
                last_updated=now_holder["value"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                            "unit": "W",
                        }
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(),
        now_fn=lambda: now_holder["value"],
    )
    observation = Observation(
        circuit_id="fridge",
        feature="cycle_duration",
        score=1.8,
        baseline_confidence=0.9,
        observed_at=now_holder["value"],
        observed_value=45.0,
        baseline_value=30.0,
        message="Fridge ran longer than usual.",
    )

    await coordinator.async_apply_feature_result(
        FeatureResult(observations=[observation]),
    )
    now_holder["value"] = now_holder["value"] + timedelta(minutes=1)
    await coordinator.async_process_update()

    assert (
        coordinator.state.health_summary_by_circuit["fridge"] == "Observation recorded"
    )
    assert coordinator.state.recent_activity_timeline_by_circuit["fridge"] == {
        "status": "activity",
        "window_hours": 24,
        "total_count": 1,
        "event_count": 0,
        "alert_count": 0,
        "observation_count": 1,
        "latest_title": "Observation: Cycle Duration",
        "latest_timestamp": observation.observed_at.isoformat(),
        "items": [
            {
                "timestamp": observation.observed_at.isoformat(),
                "kind": "observation",
                "title": "Observation: Cycle Duration",
                "detail": "Fridge ran longer than usual.",
                "severity": "info",
                "feature": "cycle_duration",
                "feature_name": "Cycle Duration",
                "event_type": None,
                "observed_value": 45.0,
                "baseline_value": 30.0,
                "change_ratio": None,
                "repeated_count": None,
            }
        ],
    }


def test_refresh_ux_state_includes_alert_graph_metadata_from_config() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 30, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="reactive_to_real_ratio",
        observed_value=0.42,
        baseline_value=0.24,
        change_ratio=0.75,
        first_seen=datetime(2026, 6, 2, 10, 0, tzinfo=UTC),
        last_seen=now,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                        },
                        {
                            "entity_id": "sensor.fridge_reactive_power",
                            "role": "reactive_power",
                        },
                        {
                            "entity_id": "sensor.fridge_power_factor",
                            "role": "power_factor",
                        },
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(alerts=[alert]),
        now_fn=lambda: now,
    )

    coordinator.refresh_ux_state_for_circuit("fridge", now)

    detail = coordinator.state.alert_evidence_by_circuit["fridge"]
    assert detail["graph_entities"] == [
        "sensor.fridge_reactive_power",
        "sensor.fridge_power",
        "sensor.fridge_power_factor",
    ]
    assert detail["source_entities"] == [
        "sensor.fridge_power",
        "sensor.fridge_reactive_power",
        "sensor.fridge_power_factor",
    ]
    assert detail["graph_window_start"] == "2026-06-02T09:50:00+00:00"
    assert detail["graph_window_end"] == "2026-06-02T12:40:00+00:00"


@pytest.mark.asyncio
async def test_runtime_blocks_alerts_until_learning_window_or_cycles_mature(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state="170",
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                        }
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            baselines={
                "fridge:real_power": BaselineStats(
                    "real_power",
                    20,
                    100.0,
                    5.0,
                    90.0,
                    110.0,
                    1.0,
                )
            }
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    assert notifications == []
    assert coordinator.state.active_alerts_by_circuit == {}
    assert coordinator.state.learning_by_circuit["fridge"] is True


@pytest.mark.asyncio
async def test_runtime_does_not_persist_processor_alerts_while_learning() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    now = datetime(2026, 7, 24, 12, 0, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="hvac_2",
        severity=Severity.WARNING,
        message="Real power is above normal.",
        feature="real_power",
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(),
        now_fn=lambda: now,
    )
    coordinator.state.learning_by_circuit["hvac_2"] = True

    _, active_alerts = await coordinator.async_apply_feature_result(
        FeatureResult(alerts=[alert], notifications=[alert])
    )

    assert active_alerts == []
    assert coordinator.store_data.alerts == []


@pytest.mark.asyncio
async def test_runtime_allows_self_mature_cold_storage_alert_during_learning() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    ready_signature = AlertEvidence(
        timestamp=datetime(2026, 7, 29, 22, 0, tzinfo=UTC),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Compressor signature changed.",
        feature="cold_storage_cycle_signature_change",
        features={
            "signature_ready": True,
            "signature_baseline_windows": 96.0,
            "signature_baseline_confidence": 1.0,
        },
    )
    ordinary_alert = replace(
        ready_signature,
        feature="run_cycle_duration_s",
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(),
        now_fn=lambda: ready_signature.timestamp,
    )
    coordinator.state.learning_by_circuit["fridge"] = True
    coordinator._notify_alert = AsyncMock()

    _, active_alerts = await coordinator.async_apply_feature_result(
        FeatureResult(
            alerts=[ready_signature, ordinary_alert],
            notifications=[ready_signature, ordinary_alert],
        )
    )

    assert active_alerts == [ready_signature]
    assert coordinator.store_data.alerts == [ready_signature]
    coordinator._notify_alert.assert_awaited_once_with(ready_signature)


@pytest.mark.asyncio
async def test_runtime_applies_learning_updates_before_filtering_alerts() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
        StateUpdate,
    )

    now = datetime(2026, 7, 24, 12, 0, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="hvac_2",
        severity=Severity.WARNING,
        message="Real power is above normal.",
        feature="real_power",
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(),
        now_fn=lambda: now,
    )
    coordinator.state.learning_by_circuit["hvac_2"] = True
    coordinator._notify_alert = AsyncMock()

    _, active_alerts = await coordinator.async_apply_feature_result(
        FeatureResult(
            alerts=[alert],
            notifications=[alert],
            state_updates=[
                StateUpdate(("learning_by_circuit", "hvac_2"), False),
            ],
        )
    )

    assert active_alerts == [alert]
    assert coordinator.store_data.alerts == [alert]
    coordinator._notify_alert.assert_awaited_once_with(alert)


@pytest.mark.asyncio
async def test_setup_entry_loads_feature_store_and_runtime_saves(monkeypatch) -> None:
    import custom_components.circuitsetup_energy_analyzer as integration

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    saved = []

    class FakeFeatureStore:
        def __init__(self, hass, entry_id) -> None:
            self.data = FeatureStoreData(
                baselines={
                    "fridge:real_power": BaselineStats(
                        "real_power",
                        20,
                        100.0,
                        5.0,
                        90.0,
                        110.0,
                        1.0,
                    )
                }
            )

        async def async_load(self):
            return self.data

        async def async_save(self) -> None:
            saved.append(self.data)

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state="170",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    class FakeConfigEntries:
        async def async_forward_entry_setups(self, entry, platforms) -> None:
            return None

        async def async_unload_platforms(self, entry, platforms) -> bool:
            return True

    monkeypatch.setattr(integration, "FeatureStore", FakeFeatureStore)

    hass = SimpleNamespace(
        data={},
        states=FakeStates(),
        config_entries=FakeConfigEntries(),
    )
    entry = _ConfigEntry(
        entry_id="entry-1",
        data={
            CONF_SOURCE_ENTITIES: ["sensor.fridge_power"],
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                            "unit": "W",
                        }
                    ],
                }
            ],
        },
        options={},
    )

    assert await integration.async_setup_entry(hass, entry)
    coordinator = hass.data[DOMAIN]["entry-1"]
    coordinator._now_fn = lambda: now

    await coordinator.async_process_update()
    await coordinator.async_relearn_baseline("fridge")

    assert saved
    assert "fridge:real_power" not in saved[-1].baselines
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_runtime_applies_retention_before_persisting_events() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    old_event = CircuitEvent(
        timestamp=now - timedelta(days=30),
        circuit_id="fridge",
        event_type=EventType.START,
    )
    recent_event = CircuitEvent(
        timestamp=now - timedelta(days=2),
        circuit_id="fridge",
        event_type=EventType.STOP,
    )
    store_data = FeatureStoreData(events=[old_event, recent_event])

    class FakeStore:
        def __init__(self) -> None:
            self.data = store_data
            self.saved_events: list[list[CircuitEvent]] = []

        async def async_save(self) -> None:
            self.saved_events.append(list(self.data.events))

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state="170",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    fake_store = FakeStore()
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "retention_mode": RetentionMode.LIGHTWEIGHT.value,
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                        }
                    ],
                }
            ],
        },
        store=fake_store,
        store_data=store_data,
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert fake_store.saved_events
    assert old_event not in fake_store.saved_events[-1]
    assert recent_event in fake_store.saved_events[-1]


@pytest.mark.asyncio
async def test_runtime_entry_retention_applies_when_circuit_omits_retention() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    old_event = CircuitEvent(
        timestamp=now - timedelta(days=30),
        circuit_id="fridge",
        event_type=EventType.START,
    )
    store_data = FeatureStoreData(events=[old_event])

    class FakeStore:
        def __init__(self) -> None:
            self.data = store_data
            self.saved_events: list[list[CircuitEvent]] = []

        async def async_save(self) -> None:
            self.saved_events.append(list(self.data.events))

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state="170",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    fake_store = FakeStore()
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_RETENTION_MODE: RetentionMode.LIGHTWEIGHT.value,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                        }
                    ],
                }
            ],
        },
        store=fake_store,
        store_data=store_data,
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert fake_store.saved_events
    assert old_event not in fake_store.saved_events[-1]


def test_runtime_retention_prunes_contextual_baseline_samples() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)
    old_sample = {
        "timestamp": (now - timedelta(days=30)).isoformat(),
        "feature": "daily_energy_kwh",
        "value": 7.5,
        "context": {"season": "spring"},
        "source": "test",
    }
    recent_sample = {
        "timestamp": (now - timedelta(days=2)).isoformat(),
        "feature": "daily_energy_kwh",
        "value": 8.5,
        "context": {"season": "summer"},
        "source": "test",
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "single_phase",
                    "appliance_profile": "hvac",
                    "retention_mode": RetentionMode.LIGHTWEIGHT.value,
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            contextual_baseline_samples_by_circuit={"hvac": [old_sample, recent_sample]}
        ),
        now_fn=lambda: now,
    )

    coordinator._apply_retention(now)

    assert coordinator.store_data.contextual_baseline_samples_by_circuit == {
        "hvac": [recent_sample]
    }


def test_lightweight_retention_preserves_predictive_health_evidence_window() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 18, 12, 0, tzinfo=UTC)
    expired_at = now - timedelta(days=18, seconds=1)
    oldest_complete_day_start = datetime(2026, 6, 1, tzinfo=UTC)
    expired_event = CircuitEvent(
        timestamp=expired_at,
        circuit_id="fridge",
        event_type=EventType.START,
    )
    boundary_event = CircuitEvent(
        timestamp=oldest_complete_day_start,
        circuit_id="fridge",
        event_type=EventType.STOP,
    )
    boundary_context = {
        "timestamp": oldest_complete_day_start.isoformat(),
        "feature": "daily_energy_kwh",
        "value": 1.0,
        "context": {"season": "summer"},
        "source": "test",
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "retention_mode": RetentionMode.LIGHTWEIGHT.value,
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[expired_event, boundary_event],
            energy_usage_by_circuit={
                "fridge": {
                    "days": [
                        {"date": "2026-05-30", "usage_kwh": 1.0},
                        {"date": "2026-06-01", "usage_kwh": 1.0},
                    ]
                }
            },
            contextual_baseline_samples_by_circuit={
                "fridge": [
                    {
                        **boundary_context,
                        "timestamp": expired_at.isoformat(),
                    },
                    boundary_context,
                ]
            },
        ),
        now_fn=lambda: now,
    )

    coordinator._apply_retention(now)

    assert coordinator.store_data.events == [boundary_event]
    assert coordinator.store_data.energy_usage_by_circuit["fridge"]["days"] == [
        {"date": "2026-06-01", "usage_kwh": 1.0}
    ]
    assert coordinator.store_data.contextual_baseline_samples_by_circuit == {
        "fridge": [boundary_context]
    }


def test_runtime_retention_prunes_daily_rows_by_ha_local_date() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 15, 3, 30, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "retention_mode": RetentionMode.LIGHTWEIGHT.value,
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            energy_usage_by_circuit={
                "fridge": {
                    "days": [
                        {"date": "2026-05-26", "usage_kwh": 6.0},
                        {"date": "2026-05-27", "usage_kwh": 7.0},
                    ],
                }
            },
            demand_by_circuit={
                "fridge": {
                    "daily_peaks": [
                        {"date": "2026-05-26", "peak_demand_w": 1000.0},
                        {"date": "2026-05-27", "peak_demand_w": 1200.0},
                    ],
                }
            },
        ),
        now_fn=lambda: now,
    )

    coordinator._apply_retention(now)

    assert coordinator.store_data.energy_usage_by_circuit["fridge"]["days"] == [
        {"date": "2026-05-27", "usage_kwh": 7.0}
    ]
    assert coordinator.store_data.demand_by_circuit["fridge"]["daily_peaks"] == [
        {"date": "2026-05-27", "peak_demand_w": 1200.0}
    ]


def test_runtime_retention_prunes_standby_samples_by_timestamp() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 15, 3, 30, tzinfo=UTC)
    retained_sample = {
        "timestamp": "2026-05-28T04:00:00+00:00",
        "standby_w": 8.0,
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "retention_mode": RetentionMode.LIGHTWEIGHT.value,
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            standby_by_circuit={
                "fridge": {
                    "samples": [
                        {
                            "timestamp": "2026-05-28T03:00:00+00:00",
                            "standby_w": 9.0,
                        },
                        retained_sample,
                    ],
                }
            },
        ),
        now_fn=lambda: now,
    )

    coordinator._apply_retention(now)

    assert coordinator.store_data.standby_by_circuit["fridge"]["samples"] == [
        retained_sample
    ]


def test_runtime_retention_prunes_context_samples_by_timestamp() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 15, 3, 30, tzinfo=UTC)
    retained_weather_sample = {
        "timestamp": "2026-05-28T04:00:00+00:00",
        "outdoor_temperature_f": 78.0,
    }
    retained_water_sample = {
        "timestamp": "2026-05-28T04:00:00+00:00",
        "rain_intensity_mm_per_hour": 0.0,
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "single_phase",
                    "appliance_profile": "hvac",
                    "retention_mode": RetentionMode.LIGHTWEIGHT.value,
                    "sensors": [],
                }
            ],
        },
        now_fn=lambda: now,
    )
    coordinator.store_data.weather_context_history_by_circuit = {
        "hvac": [
            {
                "timestamp": "2026-05-28T03:00:00+00:00",
                "outdoor_temperature_f": 72.0,
            },
            retained_weather_sample,
        ],
    }
    coordinator.store_data.water_context_history_by_circuit = {
        "hvac": [
            {
                "timestamp": "2026-05-28T03:00:00+00:00",
                "rain_intensity_mm_per_hour": 1.0,
            },
            retained_water_sample,
        ],
    }

    coordinator._apply_retention(now)

    assert coordinator.store_data.weather_context_history_by_circuit["hvac"] == [
        retained_weather_sample
    ]
    assert coordinator.store_data.water_context_history_by_circuit["hvac"] == [
        retained_water_sample
    ]


def test_runtime_caps_growing_persisted_alert_and_feedback_structures() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.runtime_factory import (
        ALERT_FEEDBACK_MAX_ITEMS,
        ALERT_HISTORY_MAX_ITEMS,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    alerts = [
        AlertEvidence(
            timestamp=now - timedelta(hours=index),
            circuit_id="fridge",
            severity=Severity.WARNING,
            message=f"Possible issue {index}",
            feature="real_power",
        )
        for index in range(ALERT_HISTORY_MAX_ITEMS + 25)
    ]
    feedback = {
        f"fridge:real_power:{index}": {
            "action": "expected",
            "created_at": (now - timedelta(hours=index)).isoformat(),
        }
        for index in range(ALERT_FEEDBACK_MAX_ITEMS + 25)
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        store_data=FeatureStoreData(alerts=alerts, alert_feedback=feedback),
        now_fn=lambda: now,
    )

    coordinator._apply_retention(now)

    assert len(coordinator.store_data.alerts) == ALERT_HISTORY_MAX_ITEMS
    assert coordinator.store_data.alerts[0].message == "Possible issue 0"
    assert len(coordinator.store_data.alert_feedback) == ALERT_FEEDBACK_MAX_ITEMS
    assert "fridge:real_power:0" in coordinator.store_data.alert_feedback
    assert (
        f"fridge:real_power:{ALERT_FEEDBACK_MAX_ITEMS + 24}"
        not in coordinator.store_data.alert_feedback
    )


@pytest.mark.asyncio
async def test_expected_alert_feedback_suppresses_matching_future_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        alert_feedback_fingerprint,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module,
        "async_create_alert_notification",
        fake_notification,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    previous_alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="daily_energy_spike",
        observed_value=2.61,
        baseline_value=2.0,
        change_ratio=0.305,
    )
    repeated_alert = AlertEvidence(
        timestamp=now + timedelta(days=1),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue again",
        feature="daily_energy_spike",
        observed_value=2.64,
        baseline_value=2.0,
        change_ratio=0.32,
    )
    fingerprint = alert_feedback_fingerprint(previous_alert)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            alert_feedback={
                fingerprint: {
                    "fingerprint": fingerprint,
                    "status": "expected",
                    "action": "expected",
                    "decided_at": now.isoformat(),
                    "created_at": now.isoformat(),
                    "expires_at": (now + timedelta(days=90)).isoformat(),
                    "circuit_id": "fridge",
                    "feature": "daily_energy_spike",
                }
            }
        ),
        now_fn=lambda: now + timedelta(days=1),
    )
    coordinator.state.learning_by_circuit["fridge"] = False

    _, active_alerts = await coordinator.async_apply_feature_result(
        FeatureResult(alerts=[repeated_alert], notifications=[repeated_alert])
    )

    assert notifications == []
    assert active_alerts == []
    assert len(coordinator.store_data.alerts) == 1
    stored_alert = coordinator.store_data.alerts[0]
    assert stored_alert.feedback_status == "expected"
    assert stored_alert.matching_feedback_fingerprint == fingerprint
    assert stored_alert.feedback_effect == (
        "Notifications suppressed for this expected pattern"
    )


@pytest.mark.asyncio
async def test_expected_alert_feedback_does_not_suppress_unrelated_feature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        alert_feedback_fingerprint,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.base import (
        FeatureResult,
    )

    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module,
        "async_create_alert_notification",
        fake_notification,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    expected_alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="daily_energy_spike",
        observed_value=2.61,
        baseline_value=2.0,
        change_ratio=0.305,
    )
    unrelated_alert = AlertEvidence(
        timestamp=now + timedelta(days=1),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="standby_power",
        observed_value=40.0,
        baseline_value=10.0,
        change_ratio=3.0,
    )
    fingerprint = alert_feedback_fingerprint(expected_alert)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            alert_feedback={
                fingerprint: {
                    "fingerprint": fingerprint,
                    "status": "expected",
                    "action": "expected",
                    "decided_at": now.isoformat(),
                    "created_at": now.isoformat(),
                    "expires_at": (now + timedelta(days=90)).isoformat(),
                    "circuit_id": "fridge",
                    "feature": "daily_energy_spike",
                }
            }
        ),
        now_fn=lambda: now + timedelta(days=1),
    )

    coordinator.state.learning_by_circuit["fridge"] = False
    _, active_alerts = await coordinator.async_apply_feature_result(
        FeatureResult(alerts=[unrelated_alert], notifications=[unrelated_alert])
    )

    assert active_alerts == [unrelated_alert]
    assert notifications == [unrelated_alert]
    assert coordinator.store_data.alerts == [unrelated_alert]


def test_unhelpful_feedback_raises_future_alert_requirement() -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        Observation,
        alert_feedback_fingerprint,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    prior_alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="daily_energy_usage_spike",
        observed_value=2.6,
        baseline_value=2.0,
        change_ratio=0.3,
    )
    fingerprint = alert_feedback_fingerprint(prior_alert)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            alert_feedback={
                fingerprint: {
                    "fingerprint": fingerprint,
                    "status": "unhelpful",
                    "action": "unhelpful",
                    "decided_at": now.isoformat(),
                    "created_at": now.isoformat(),
                    "expires_at": (now + timedelta(days=45)).isoformat(),
                    "circuit_id": "fridge",
                    "feature": "daily_energy_usage_spike",
                }
            }
        ),
        now_fn=lambda: now + timedelta(days=1),
    )
    policy = coordinator.alert_policies.usage_alert_policy_for_circuit("fridge")

    for index in range(4):
        assert (
            policy.observe(
                Observation(
                    circuit_id="fridge",
                    feature="daily_energy_usage_spike",
                    score=1.6,
                    baseline_confidence=1.0,
                    observed_at=now + timedelta(hours=index),
                    observed_value=2.61,
                    baseline_value=2.0,
                )
            )
            is None
        )

    alert = policy.observe(
        Observation(
            circuit_id="fridge",
            feature="daily_energy_usage_spike",
            score=1.6,
            baseline_confidence=1.0,
            observed_at=now + timedelta(hours=4),
            observed_value=2.62,
            baseline_value=2.0,
        )
    )

    assert alert is not None
    assert alert.repeated_count == 5
    assert alert.adjusted_min_repeated == 5


def test_runtime_caps_nilm_inventory_and_recommendation_history() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        settings_advisor as advisor,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        recommendation_episodes,
    )
    from custom_components.circuitsetup_energy_analyzer.runtime_factory import (
        NILM_SESSION_HISTORY_MAX_AGE,
        NILM_SESSION_HISTORY_MAX_ITEMS_PER_CIRCUIT,
        NILM_SIGNATURES_MAX_ITEMS_PER_CIRCUIT,
        NILM_UNKNOWN_LOADS_MAX_ITEMS_PER_CIRCUIT,
        RECOMMENDATION_DECISIONS_MAX_ITEMS,
        RECOMMENDATION_HISTORY_MAX_ITEMS,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    signatures = [
        {
            "signature_id": f"sig-{index}",
            "last_seen": (now - timedelta(minutes=index)).isoformat(),
        }
        for index in range(NILM_SIGNATURES_MAX_ITEMS_PER_CIRCUIT + 10)
    ]
    unknown_loads = [
        {
            "signature_id": f"unknown-{index}",
            "last_seen": (now - timedelta(minutes=index)).isoformat(),
        }
        for index in range(NILM_UNKNOWN_LOADS_MAX_ITEMS_PER_CIRCUIT + 10)
    ]
    session_history = [
        {
            "session_id": f"session-{index}",
            "start": (now - timedelta(minutes=index)).isoformat(),
            "end": (now - timedelta(minutes=index - 1)).isoformat(),
        }
        for index in range(NILM_SESSION_HISTORY_MAX_ITEMS_PER_CIRCUIT + 10)
    ]
    session_history.append(
        {
            "session_id": "old-session",
            "start": (
                now - NILM_SESSION_HISTORY_MAX_AGE - timedelta(days=1)
            ).isoformat(),
            "end": (now - NILM_SESSION_HISTORY_MAX_AGE).isoformat(),
        }
    )
    recommendations = {
        f"rec-{index}": _settings_recommendation(
            advisor,
            recommendation_id=f"rec-{index}",
            unique_key=f"hvac:setting:{index}",
            created_at=now - timedelta(hours=index),
            expires_at=now + timedelta(days=30),
        )
        for index in range(RECOMMENDATION_HISTORY_MAX_ITEMS + 10)
    }
    decisions = {
        f"hvac:setting:{index}": advisor.RecommendationDecision(
            unique_key=f"hvac:setting:{index}",
            status=advisor.RecommendationStatus.DENIED,
            decided_at=now - timedelta(hours=index),
            denied_value=index,
        )
        for index in range(RECOMMENDATION_DECISIONS_MAX_ITEMS + 10)
    }
    episodes = tuple(
        (f"rec-{index}", "hvac")
        for index in range(
            recommendation_episodes.RECOMMENDATION_NOTIFICATION_EPISODE_MAX_ITEMS + 10
        )
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        store_data=FeatureStoreData(
            nilm_signatures={"mains": signatures},
            nilm_unknown_loads_by_circuit={"mains": {"unknown_loads": unknown_loads}},
            nilm_session_history_by_circuit={"mains": session_history},
            settings_recommendations=recommendations,
            settings_recommendation_decisions=decisions,
            settings_recommendation_notification_episode_key=episodes,
        ),
        now_fn=lambda: now,
    )

    coordinator._apply_retention(now)

    assert (
        len(coordinator.store_data.nilm_signatures["mains"])
        == NILM_SIGNATURES_MAX_ITEMS_PER_CIRCUIT
    )
    assert coordinator.store_data.nilm_signatures["mains"][0]["signature_id"] == (
        "sig-0"
    )
    assert (
        len(
            coordinator.store_data.nilm_unknown_loads_by_circuit["mains"][
                "unknown_loads"
            ]
        )
        == NILM_UNKNOWN_LOADS_MAX_ITEMS_PER_CIRCUIT
    )
    assert (
        len(coordinator.store_data.nilm_session_history_by_circuit["mains"])
        == NILM_SESSION_HISTORY_MAX_ITEMS_PER_CIRCUIT
    )
    assert (
        coordinator.store_data.nilm_session_history_by_circuit["mains"][0]["session_id"]
        == "session-0"
    )
    assert all(
        session["session_id"] != "old-session"
        for session in coordinator.store_data.nilm_session_history_by_circuit["mains"]
    )
    assert (
        len(coordinator.store_data.settings_recommendations)
        == RECOMMENDATION_HISTORY_MAX_ITEMS
    )
    assert "rec-0" in coordinator.store_data.settings_recommendations
    assert (
        len(coordinator.store_data.settings_recommendation_decisions)
        == RECOMMENDATION_DECISIONS_MAX_ITEMS
    )
    assert "hvac:setting:0" in coordinator.store_data.settings_recommendation_decisions
    episode_key = (
        coordinator.store_data.settings_recommendation_notification_episode_key
    )
    assert (
        len(episode_key)
        <= recommendation_episodes.RECOMMENDATION_NOTIFICATION_EPISODE_MAX_ITEMS
    )
    assert episode_key[0] == (
        "version",
        recommendation_episodes.RECOMMENDATION_NOTIFICATION_EPISODE_FINGERPRINT_VERSION,
    )
    assert episode_key[1] == ("pending_count", "110")
    assert episode_key[2][0] == "fingerprint"


@pytest.mark.asyncio
async def test_runtime_persists_standby_history_once_per_save_interval() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    class FakeStore:
        def __init__(self) -> None:
            self.data = FeatureStoreData()
            self.save_count = 0

        async def async_save(self) -> None:
            self.save_count += 1

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state="0",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    fake_store = FakeStore()
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                        }
                    ],
                }
            ],
        },
        store=fake_store,
        store_data=FeatureStoreData(
            baselines={
                "fridge:real_power": BaselineStats(
                    "real_power",
                    20,
                    0.0,
                    1.0,
                    0.0,
                    1.0,
                    1.0,
                )
            }
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()
    await coordinator.async_process_update()

    assert fake_store.save_count == 1
    assert coordinator.store_data.standby_by_circuit["fridge"] == {
        "standby_sample_format": "1m-min-v1",
        "samples": [
            {
                "timestamp": now.isoformat(),
                "real_power_w": 0.0,
                "sample_count": 2,
            }
        ],
    }
    await coordinator.async_stop()
    assert fake_store.save_count == 2


@pytest.mark.asyncio
async def test_runtime_dual_phase_aggregates_leg_power() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 0.0, "l2": 0.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.hvac_l1_power": str(holder["l1"]),
                "sensor.hvac_l2_power": str(holder["l2"]),
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {
                            "entity_id": "sensor.hvac_l1_power",
                            "role": "real_power",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.hvac_l2_power",
                            "role": "real_power",
                            "leg": "b",
                        },
                    ],
                }
            ]
        },
        now_fn=lambda: holder["time"],
    )

    await coordinator.async_process_update()
    holder.update({"l1": 400.0, "l2": 450.0, "time": now + timedelta(seconds=30)})
    await coordinator.async_process_update()
    holder["time"] = now + timedelta(seconds=60)
    await coordinator.async_process_update()

    event = coordinator.state.last_event_by_circuit["hvac"]
    assert event.features["startup_power_w"] == 850.0


@pytest.mark.asyncio
async def test_runtime_dual_phase_tracks_leg_imbalance_and_notifies(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 18, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.hvac_l1_power": "2400",
                "sensor.hvac_l2_power": "1200",
                "sensor.hvac_l1_current": "20",
                "sensor.hvac_l2_current": "10",
                "sensor.hvac_l1_voltage": "121",
                "sensor.hvac_l2_voltage": "119",
            }
            units = {
                "sensor.hvac_l1_power": "W",
                "sensor.hvac_l2_power": "W",
                "sensor.hvac_l1_current": "A",
                "sensor.hvac_l2_current": "A",
                "sensor.hvac_l1_voltage": "V",
                "sensor.hvac_l2_voltage": "V",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": units[entity_id]},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {
                            "entity_id": "sensor.hvac_l1_power",
                            "role": "real_power",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.hvac_l2_power",
                            "role": "real_power",
                            "leg": "b",
                        },
                        {
                            "entity_id": "sensor.hvac_l1_current",
                            "role": "current",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.hvac_l2_current",
                            "role": "current",
                            "leg": "b",
                        },
                        {
                            "entity_id": "sensor.hvac_l1_voltage",
                            "role": "voltage",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.hvac_l2_voltage",
                            "role": "voltage",
                            "leg": "b",
                        },
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("hvac", now),
            baselines=_learned_real_power_baselines("hvac", 3600.0),
            energy_usage_by_circuit=_completed_energy_learning_history("hvac", now),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    assert notifications
    alert = notifications[0]
    assert alert.feature == "dual_phase_leg_imbalance"
    assert alert.repeated_count == 3
    assert alert.observed_value == 0.667
    assert alert.baseline_value == 0.5
    assert "Possible issue: HVAC split-phase legs are imbalanced" in alert.message
    assert coordinator.state.leg_imbalance_percent_by_circuit["hvac"] == 66.7
    assert coordinator.state.leg_imbalance_status_by_circuit["hvac"] == "imbalanced"
    assert coordinator.state.leg_imbalance_evidence_by_circuit["hvac"] == {
        "status": "imbalanced",
        "leg_imbalance_ratio": 0.667,
        "leg_imbalance_percent": 66.7,
        "threshold_ratio": 0.5,
        "threshold_percent": 50.0,
        "minimum_total_power_w": 500.0,
        "left_real_power_w": 2400.0,
        "right_real_power_w": 1200.0,
        "left_current_a": 20.0,
        "right_current_a": 10.0,
        "left_voltage_v": 121.0,
        "right_voltage_v": 119.0,
        "voltage_difference_v": 2.0,
        "dominant_leg": "a",
    }


@pytest.mark.asyncio
async def test_runtime_tracks_power_metric_consistency() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 18, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.pump_power": "480",
                "sensor.pump_apparent": "600",
                "sensor.pump_pf": "0.8",
                "sensor.pump_voltage": "120",
                "sensor.pump_current": "10",
            }
            units = {
                "sensor.pump_power": "W",
                "sensor.pump_apparent": "VA",
                "sensor.pump_pf": "",
                "sensor.pump_voltage": "V",
                "sensor.pump_current": "A",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": units[entity_id]},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "pump",
                    "name": "Well Pump",
                    "mode": "single_phase",
                    "appliance_profile": "well_pump",
                    "sensors": [
                        {"entity_id": "sensor.pump_power", "role": "real_power"},
                        {
                            "entity_id": "sensor.pump_apparent",
                            "role": "apparent_power",
                        },
                        {"entity_id": "sensor.pump_pf", "role": "power_factor"},
                        {"entity_id": "sensor.pump_voltage", "role": "voltage"},
                        {"entity_id": "sensor.pump_current", "role": "current"},
                    ],
                }
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.metric_consistency_score_by_circuit["pump"] == 50.0
    assert (
        coordinator.state.metric_consistency_status_by_circuit["pump"]
        == "apparent_power_mismatch"
    )
    assert coordinator.state.metric_consistency_evidence_by_circuit["pump"] == {
        "status": "apparent_power_mismatch",
        "mismatch_score_percent": 50.0,
        "expected_apparent_power_va": 1200.0,
        "reported_apparent_power_va": 600.0,
        "apparent_power_difference_percent": -50.0,
        "apparent_power_tolerance_percent": 15.0,
        "apparent_power_source": "voltage_current",
        "expected_power_factor": 0.8,
        "reported_power_factor": 0.8,
        "power_factor_difference": 0.0,
        "power_factor_tolerance": 0.15,
    }


@pytest.mark.asyncio
async def test_runtime_dual_phase_generation_preserves_export_direction() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 0.0, "l2": 0.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.solar_l1_power": str(holder["l1"]),
                "sensor.solar_l2_power": str(holder["l2"]),
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "solar",
                    "name": "Solar inverter",
                    "mode": "dual_phase",
                    "appliance_profile": "solar_inverter",
                    "sensors": [
                        {
                            "entity_id": "sensor.solar_l1_power",
                            "role": "real_power",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.solar_l2_power",
                            "role": "real_power",
                            "leg": "b",
                        },
                    ],
                }
            ]
        },
        now_fn=lambda: holder["time"],
    )

    await coordinator.async_process_update()
    holder.update({"l1": -1600.0, "l2": -1500.0, "time": now + timedelta(seconds=30)})
    await coordinator.async_process_update()
    holder["time"] = now + timedelta(seconds=60)
    await coordinator.async_process_update()

    event = coordinator.state.last_event_by_circuit["solar"]
    assert event.features["startup_power_w"] == 3100.0
    assert event.features["raw_real_power_w"] == -3100.0
    assert event.features["power_flow_direction"] == "export"


def test_mains_parallel_sample_treats_partial_power_as_unavailable() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    stale = now - timedelta(hours=1)

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.mains_l1_power":
                return SimpleNamespace(
                    state="1200",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=now,
                )
            if entity_id == "sensor.mains_l2_power":
                return SimpleNamespace(
                    state="1300",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=stale,
                )
            return None

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Main Service",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {
                            "entity_id": "sensor.mains_l1_power",
                            "role": "real_power",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.mains_l2_power",
                            "role": "real_power",
                            "leg": "b",
                        },
                    ],
                }
            ]
        },
        now_fn=lambda: now,
    )

    sample = coordinator._sample_for_config(coordinator.circuit_configs[0], now)

    assert sample.real_power is None
    assert sample.raw_real_power is None
    assert sample.power_flow_direction is None
    assert "sensor.mains_l2_power stale" in sample.quality_issues


@pytest.mark.asyncio
async def test_runtime_experimental_nilm_updates_signature_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"watts": 100.0, "var": 10.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state=str(holder["watts"] if "power" in entity_id else holder["var"]),
                attributes={
                    "unit_of_measurement": (
                        "var" if entity_id == "sensor.mains_reactive" else "W"
                    )
                },
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                        {
                            "entity_id": "sensor.mains_reactive",
                            "role": "reactive_power",
                        },
                    ],
                }
            ],
        },
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        now_fn=lambda: holder["time"],
    )
    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", AsyncMock()
    )

    for index, watts in enumerate(
        (100, 100, 420, 420, 110, 110, 430, 430, 115, 115, 425, 425), start=1,
    ):
        holder["watts"] = float(watts)
        holder["var"] = 10.0 if watts < 200 else 150.0
        holder["time"] = now + timedelta(seconds=index * 30)
        await coordinator.async_process_update()

    assert coordinator.state.nilm_signature_count_by_circuit["mains"] == 1
    assert coordinator.state.nilm_unmatched_load_percentage_by_circuit["mains"] > 0
    classification = coordinator.store_data.nilm_signatures["mains"][0][
        "classification"
    ]
    assert classification == "unknown recurring load"
    inventory = coordinator.state.nilm_unknown_loads_by_circuit["mains"]
    assert inventory["unknown_load_count"] == 1
    assert (
        inventory["unknown_loads"][0]["signature_id"]
        == (coordinator.store_data.nilm_signatures["mains"][0]["signature_id"])
    )
    assert "estimated_energy_today_kwh" in inventory["unknown_loads"][0]
    sessions = coordinator.store_data.nilm_session_history_by_circuit["mains"]
    assert sessions
    assert sessions[0]["mains_circuit_id"] == "mains"
    assert sessions[0]["session_id"]
    assert (
        sessions[0]["signature_fingerprint"]
        == (coordinator.store_data.nilm_signatures["mains"][0]["feedback_fingerprint"])
    )
    assert any(session["end"] is not None for session in sessions)


@pytest.mark.asyncio
async def test_runtime_hvac_weather_context_uses_outdoor_temperature() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)
    start = CircuitEvent(
        timestamp=now - timedelta(hours=4),
        circuit_id="hvac",
        event_type=EventType.START,
    )
    stop = CircuitEvent(
        timestamp=now - timedelta(hours=1),
        circuit_id="hvac",
        event_type=EventType.STOP,
    )

    class FakeStates:
        def get(self, entity_id: str):
            state = "91" if entity_id == "sensor.outdoor_temperature" else "3200"
            unit = "°F" if entity_id == "sensor.outdoor_temperature" else "W"
            return SimpleNamespace(
                state=state,
                attributes={"unit_of_measurement": unit},
                last_updated=now,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_OUTDOOR_TEMPERATURE_ENTITY: "sensor.outdoor_temperature",
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {
                            "entity_id": "sensor.hvac_power",
                            "role": "real_power",
                            "leg": "a",
                        }
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[start, stop],
            weather_context_history_by_circuit={
                "hvac": [
                    {
                        "timestamp": (now - timedelta(days=3)).isoformat(),
                        "temperature": 90.0,
                        "runtime_minutes": 170.0,
                        "duty_cycle_percent": 44.0,
                    },
                    {
                        "timestamp": (now - timedelta(days=2)).isoformat(),
                        "temperature": 92.0,
                        "runtime_minutes": 190.0,
                        "duty_cycle_percent": 48.0,
                    },
                    {
                        "timestamp": (now - timedelta(days=1)).isoformat(),
                        "temperature": 89.0,
                        "runtime_minutes": 160.0,
                        "duty_cycle_percent": 42.0,
                    },
                ]
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    evidence = coordinator.state.weather_context_by_circuit["hvac"]
    assert evidence["status"] == "weather_correlated"
    assert evidence["current_outdoor_temperature"] == 91.0
    assert evidence["observed_runtime_minutes"] == 180.0
    assert coordinator.store_data.weather_context_by_circuit["hvac"] == evidence


@pytest.mark.asyncio
async def test_runtime_hvac_weather_context_preserves_celsius_display_unit() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            state = "25" if entity_id == "sensor.outdoor_temperature" else "3200"
            unit = "°C" if entity_id == "sensor.outdoor_temperature" else "W"
            return SimpleNamespace(
                state=state,
                attributes={"unit_of_measurement": unit},
                last_updated=now,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_OUTDOOR_TEMPERATURE_ENTITY: "sensor.outdoor_temperature",
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {
                            "entity_id": "sensor.hvac_power",
                            "role": "real_power",
                            "leg": "a",
                        }
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=4),
                    circuit_id="hvac",
                    event_type=EventType.START,
                ),
                CircuitEvent(
                    timestamp=now - timedelta(hours=1),
                    circuit_id="hvac",
                    event_type=EventType.STOP,
                ),
            ],
            weather_context_history_by_circuit={
                "hvac": [
                    {
                        "timestamp": (now - timedelta(days=3)).isoformat(),
                        "temperature": 76.0,
                        "runtime_minutes": 170.0,
                        "duty_cycle_percent": 44.0,
                    },
                    {
                        "timestamp": (now - timedelta(days=2)).isoformat(),
                        "temperature": 78.0,
                        "runtime_minutes": 190.0,
                        "duty_cycle_percent": 48.0,
                    },
                    {
                        "timestamp": (now - timedelta(days=1)).isoformat(),
                        "temperature": 77.0,
                        "runtime_minutes": 160.0,
                        "duty_cycle_percent": 42.0,
                    },
                ]
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    evidence = coordinator.state.weather_context_by_circuit["hvac"]
    assert evidence["status"] == "weather_correlated"
    assert evidence["temperature_f"] == 77.0
    assert evidence["current_outdoor_temperature"] == 25.0
    assert evidence["temperature_unit"] == "°C"
    assert "25 °C" in evidence["explanation"]


@pytest.mark.asyncio
async def test_runtime_hvac_weather_context_does_not_learn_from_same_day_updates() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    base = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)
    holder = {"now": base}

    class FakeStates:
        def get(self, entity_id: str):
            state = "91" if entity_id == "sensor.outdoor_temperature" else "3200"
            unit = "°F" if entity_id == "sensor.outdoor_temperature" else "W"
            return SimpleNamespace(
                state=state,
                attributes={"unit_of_measurement": unit},
                last_updated=holder["now"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_OUTDOOR_TEMPERATURE_ENTITY: "sensor.outdoor_temperature",
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {
                            "entity_id": "sensor.hvac_power",
                            "role": "real_power",
                            "leg": "a",
                        }
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=base - timedelta(hours=4),
                    circuit_id="hvac",
                    event_type=EventType.START,
                )
            ],
        ),
        now_fn=lambda: holder["now"],
    )

    for minutes in (0, 5, 10, 15):
        holder["now"] = base + timedelta(minutes=minutes)
        await coordinator.async_process_update()

    evidence = coordinator.state.weather_context_by_circuit["hvac"]
    assert evidence["status"] == "learning"
    assert len(coordinator.store_data.weather_context_history_by_circuit["hvac"]) == 1


def test_weather_context_history_excludes_same_ha_local_day_samples() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 1, 3, 30, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        store_data=FeatureStoreData(
            weather_context_history_by_circuit={
                "hvac": [
                    {
                        "timestamp": "2026-05-31T23:30:00+00:00",
                        "temperature": 91.0,
                        "runtime_minutes": 120.0,
                        "duty_cycle_percent": 30.0,
                    }
                ]
            }
        ),
        now_fn=lambda: now,
    )

    assert (
        coordinator.environment_context.weather_context_history_samples(
            "hvac",
            now,
        )
        == []
    )


def test_dry_weather_pump_baseline_excludes_same_ha_local_day_samples() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 1, 3, 30, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": "2026-05-31T23:30:00+00:00",
                        "pump_runtime_minutes": 14.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                ]
            }
        ),
        now_fn=lambda: now,
    )

    baseline = coordinator.environment_context.dry_weather_pump_baseline(
        "sump_pump",
        now,
    )

    assert baseline["dry_baseline_minutes"] is None
    assert baseline["comparable_window_count"] == 0


def test_dry_weather_pump_baseline_excludes_intensity_derived_rain_context() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": "2026-06-07T12:00:00+00:00",
                        "pump_runtime_minutes": 6.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    },
                    {
                        "timestamp": "2026-06-08T12:00:00+00:00",
                        "pump_runtime_minutes": 8.0,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    },
                    {
                        "timestamp": "2026-06-09T12:00:00+00:00",
                        "pump_runtime_minutes": 60.0,
                        "rain_active": None,
                        "rain_state": "raining",
                        "rain_intensity_mm_per_hour": 0.35,
                        "rain_context_issues": [],
                        "compressor_runtime_minutes": 0.0,
                    },
                    {
                        "timestamp": "2026-06-06T12:00:00+00:00",
                        "pump_runtime_minutes": 50.0,
                        "rain_active": False,
                        "rain_state": "dry",
                        "rain_intensity_mm_per_hour": 0.35,
                        "rain_context_issues": [],
                        "compressor_runtime_minutes": 0.0,
                    },
                    {
                        "timestamp": "2026-06-05T12:00:00+00:00",
                        "pump_runtime_minutes": 40.0,
                        "rain_active": False,
                        "rain_state": "dry",
                        "rain_intensity_mm_per_hour": None,
                        "rain_context_issues": ["rain_activity_conflict"],
                        "compressor_runtime_minutes": 0.0,
                    },
                ]
            }
        ),
        now_fn=lambda: now,
    )

    baseline = coordinator.environment_context.dry_weather_pump_baseline(
        "sump_pump",
        now,
    )

    assert baseline["dry_baseline_minutes"] == 7.0
    assert baseline["comparable_window_count"] == 2


def test_append_water_context_history_preserves_derived_rain_context() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        store_data=FeatureStoreData(),
        now_fn=lambda: now,
    )
    coordinator.state.rain_pump_context_by_circuit["sump_pump"] = {
        "status": "rain_explained",
        "pump_runtime_minutes": 18.0,
        "rain_sensor_active": None,
        "rain_state": "raining",
        "rain_intensity_mm_per_hour": 0.35,
        "rain_intensity_bin": "moderate",
        "rain_context_issues": [],
        "hvac_compressor_runtime_minutes": 0.0,
    }

    changed = coordinator.environment_context.append_water_context_history(
        "sump_pump",
        now,
    )

    assert changed is True
    assert coordinator.store_data.water_context_history_by_circuit["sump_pump"] == [
        {
            "timestamp": "2026-06-10T12:00:00+00:00",
            "rain_status": "rain_explained",
            "flow_status": None,
            "pump_runtime_minutes": 18.0,
            "flow_active_minutes": None,
            "mismatch_minutes": None,
            "rain_active": None,
            "compressor_runtime_minutes": 0.0,
            "rain_state": "raining",
            "rain_intensity_mm_per_hour": 0.35,
            "rain_intensity_bin": "moderate",
            "rain_context_issues": [],
        }
    ]


def test_append_water_context_history_replaces_same_ha_local_day() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 1, 3, 30, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        store_data=FeatureStoreData(
            water_context_history_by_circuit={
                "sump_pump": [
                    {
                        "timestamp": "2026-05-31T23:30:00+00:00",
                        "rain_status": "normal",
                        "flow_status": None,
                        "pump_runtime_minutes": 8.0,
                        "flow_active_minutes": None,
                        "mismatch_minutes": None,
                        "rain_active": False,
                        "compressor_runtime_minutes": 0.0,
                    }
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.rain_pump_context_by_circuit["sump_pump"] = {
        "status": "weather_explained",
        "pump_runtime_minutes": 14.0,
        "rain_sensor_active": False,
        "hvac_compressor_runtime_minutes": 0.0,
    }

    changed = coordinator.environment_context.append_water_context_history(
        "sump_pump",
        now,
    )

    assert changed is True
    assert coordinator.store_data.water_context_history_by_circuit["sump_pump"] == [
        {
            "timestamp": "2026-06-01T03:30:00+00:00",
            "rain_status": "weather_explained",
            "flow_status": None,
            "pump_runtime_minutes": 14.0,
            "flow_active_minutes": None,
            "mismatch_minutes": None,
            "rain_active": False,
            "compressor_runtime_minutes": 0.0,
        }
    ]


def test_append_weather_context_history_replaces_same_ha_local_day() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 1, 3, 30, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        store_data=FeatureStoreData(
            weather_context_history_by_circuit={
                "hvac": [
                    {
                        "timestamp": "2026-05-31T23:30:00+00:00",
                        "temperature": 88.0,
                        "runtime_minutes": 90.0,
                        "duty_cycle_percent": 20.0,
                        "start_count": 1,
                    }
                ]
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.run_cycle_count_by_circuit["hvac"] = 2

    changed = coordinator.environment_context.append_weather_context_history(
        "hvac",
        now,
        temperature=91.0,
        runtime_minutes=120.0,
        duty_cycle_percent=30.0,
    )

    assert changed is True
    assert coordinator.store_data.weather_context_history_by_circuit["hvac"] == [
        {
            "timestamp": "2026-06-01T03:30:00+00:00",
            "temperature": 91.0,
            "runtime_minutes": 120.0,
            "duty_cycle_percent": 30.0,
            "start_count": 2,
        }
    ]


@pytest.mark.asyncio
async def test_runtime_weather_context_clears_persisted_state_when_not_applicable() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state="80",
                attributes={"unit_of_measurement": "°F"},
                last_updated=now,
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_OUTDOOR_TEMPERATURE_ENTITY: "sensor.outdoor_temperature",
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "Former HVAC",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"}
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            weather_context_by_circuit={"hvac": {"status": "weather_correlated"}},
            weather_context_history_by_circuit={
                "hvac": [
                    {
                        "timestamp": (now - timedelta(days=1)).isoformat(),
                        "temperature": 80.0,
                        "runtime_minutes": 20.0,
                        "duty_cycle_percent": 5.0,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert "hvac" not in coordinator.state.weather_context_by_circuit
    assert "hvac" not in coordinator.store_data.weather_context_by_circuit
    assert "hvac" not in coordinator.store_data.weather_context_history_by_circuit


@pytest.mark.asyncio
async def test_nilm_signature_merge_and_ignore_review_state() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "on-1",
                        "classification": "unknown recurring load",
                    },
                    {
                        "signature_id": "on-2",
                        "classification": "possible motor-like load",
                    },
                    {
                        "signature_id": "on-3",
                        "classification": "ignored load",
                        "ignored": True,
                    },
                ]
            }
        ),
    )

    await coordinator.async_merge_nilm_signatures("mains", "on-2", "on-1")
    await coordinator.async_ignore_nilm_signature("mains", "on-3")

    signatures = {
        signature["signature_id"]: signature
        for signature in coordinator.store_data.nilm_signatures["mains"]
    }
    assert "expected" not in signatures["on-1"]
    assert signatures["on-2"]["review_state"] == "merged"
    assert signatures["on-2"]["merged_into"] == "on-1"
    assert coordinator.state.nilm_signature_count_by_circuit["mains"] == 1
    assert {
        signature["review_state"]
        for signature in coordinator.state.nilm_review_by_circuit["mains"]
    } == {"new", "merged", "ignored"}
    assignments = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"]
    assert {assignment["lifecycle_state"] for assignment in assignments} == {
        "ignored"
    }


@pytest.mark.asyncio
async def test_nilm_label_interval_create_update_and_delete() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = {"value": datetime(2026, 6, 2, 13, 0, tzinfo=UTC)}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(),
        now_fn=lambda: now["value"],
    )

    created = await coordinator.async_label_nilm_interval(
        "mains",
        label="Dishwasher",
        start="2026-06-02T12:00:00+00:00",
        end="2026-06-02T12:45:00+00:00",
        appliance_id="dishwasher",
        appliance_profile="dishwasher",
        mains_entity_id="sensor.mains_power",
        ground_truth_entity_id="sensor.dishwasher_power",
    )
    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit[
        "mains"
    ][0]
    now["value"] = datetime(2026, 6, 2, 13, 5, tzinfo=UTC)
    updated = await coordinator.async_label_nilm_interval(
        "mains",
        interval_id=created["interval_id"],
        label="Dishwasher wash cycle",
        start="2026-06-02T12:05:00+00:00",
        end="2026-06-02T12:50:00+00:00",
        appliance_id="dishwasher",
        mains_entity_id="sensor.mains_power",
    )
    now["value"] = datetime(2026, 6, 2, 13, 10, tzinfo=UTC)
    deleted = await coordinator.async_delete_nilm_label_interval(
        "mains",
        created["interval_id"],
    )

    assert created["interval_id"] == updated["interval_id"]
    assert updated["label"] == "Dishwasher wash cycle"
    assert updated["start"] == "2026-06-02T12:05:00+00:00"
    assert updated["end"] == "2026-06-02T12:50:00+00:00"
    assert updated["created_at"] == "2026-06-02T13:00:00+00:00"
    assert updated["updated_at"] == "2026-06-02T13:05:00+00:00"
    assert deleted is True
    assert coordinator.store_data.nilm_label_intervals_by_circuit["mains"] == []
    assert assignment["label_interval_ids"] == []


@pytest.mark.asyncio
async def test_nilm_label_interval_with_appliance_type_enters_review() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    interval = await coordinator.async_label_nilm_interval(
        "mains",
        label="Dishwasher",
        start="2026-06-02T12:00:00+00:00",
        end="2026-06-02T12:45:00+00:00",
        appliance_id="dishwasher",
        appliance_profile="dishwasher",
    )

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"][
        0
    ]
    assert interval["assignment_id"] == assignment["assignment_id"]
    assert assignment["appliance_profile"] == "dishwasher"
    assert assignment["label_interval_ids"] == [interval["interval_id"]]
    assert assignment["lifecycle_state"] == "needs_validation"


@pytest.mark.asyncio
async def test_nilm_label_intervals_are_bounded_per_circuit() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.runtime_factory import (
        NILM_LABEL_INTERVAL_MAX_ITEMS_PER_CIRCUIT,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    base = datetime(2026, 6, 2, 0, 0, tzinfo=UTC)
    for index in range(NILM_LABEL_INTERVAL_MAX_ITEMS_PER_CIRCUIT + 1):
        start = base + timedelta(minutes=index * 2)
        end = start + timedelta(minutes=1)
        await coordinator.async_label_nilm_interval(
            "mains",
            label=f"Load {index}",
            start=start.isoformat(),
            end=end.isoformat(),
        )

    intervals = coordinator.store_data.nilm_label_intervals_by_circuit["mains"]
    assert len(intervals) == NILM_LABEL_INTERVAL_MAX_ITEMS_PER_CIRCUIT
    assert intervals[0]["label"] == "Load 1"
    assert intervals[-1]["label"] == "Load 500"


@pytest.mark.asyncio
async def test_nilm_appliance_assignment_registry_assigns_sources() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = {"value": datetime(2026, 6, 2, 13, 0, tzinfo=UTC)}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature_1",
                        "feedback_fingerprint": "fingerprint_1",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session_1",
                        "signature_fingerprint": "fingerprint_1",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                    }
                ]
            },
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-1",
                        "label": "Dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                    }
                ]
            },
        ),
        now_fn=lambda: now["value"],
    )

    signature_assignment = await coordinator.async_assign_nilm_signature(
        "mains",
        "signature_1",
        label="Dishwasher",
        appliance_id="dishwasher",
        appliance_profile="dishwasher",
    )
    now["value"] = datetime(2026, 6, 2, 13, 5, tzinfo=UTC)
    session_assignment = await coordinator.async_assign_nilm_session(
        "mains",
        "session_1",
        label="Dishwasher",
        signature_fingerprint="fingerprint_1",
        appliance_id="dishwasher",
    )
    now["value"] = datetime(2026, 6, 2, 13, 10, tzinfo=UTC)
    interval_assignment = await coordinator.async_assign_nilm_interval(
        "mains",
        "label-1",
        label="Dishwasher",
        appliance_id="dishwasher",
    )

    assert signature_assignment["assignment_id"] == session_assignment["assignment_id"]
    assert interval_assignment["assignment_id"] == signature_assignment["assignment_id"]
    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"][
        0
    ]
    assert assignment["display_name"] == "Dishwasher"
    assert assignment["lifecycle_state"] == "assigned"
    assert assignment["signature_fingerprints"] == ["fingerprint_1"]
    assert assignment["session_ids"] == ["session_1"]
    assert assignment["label_interval_ids"] == ["label-1"]
    assert assignment["created_device"] is False
    assert assignment["publish_entities"] is False
    signature = coordinator.store_data.nilm_signatures["mains"][0]
    assert signature["assignment_id"] == assignment["assignment_id"]
    assert signature["review_state"] == "assigned"
    assert (
        coordinator.store_data.nilm_label_intervals_by_circuit["mains"][0][
            "assignment_id"
        ]
        == assignment["assignment_id"]
    )


@pytest.mark.asyncio
async def test_session_assignment_updates_live_tracked_assignment() -> None:
    """Panel revision tracking must not detach the assignment being updated."""
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.nilm_sample import (
        ensure_nilm_tracked_collection,
    )

    store_data = FeatureStoreData(
                nilm_appliance_assignments_by_circuit={
            "mains": [
                {
                    "assignment_id": "assignment-pump",
                    "appliance_id": "pump",
                    "display_name": "Pump",
                    "session_ids": ["session-existing"],
                }
            ]
        },
        nilm_session_history_by_circuit={
            "mains": [
                {
                    "session_id": "session-new",
                    "signature_fingerprint": "fingerprint-1",
                    "start": "2026-06-02T12:00:00+00:00",
                    "end": "2026-06-02T12:45:00+00:00",
                }
            ]
        },
    )
    ensure_nilm_tracked_collection(
        store_data.nilm_appliance_assignments_by_circuit,
        "mains",
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=store_data,
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    result = await coordinator.async_assign_nilm_session(
        "mains",
        "session-new",
        label="Pump",
        signature_fingerprint="fingerprint-1",
        assignment_id="assignment-pump",
    )

    live_assignment = store_data.nilm_appliance_assignments_by_circuit["mains"][0]
    assert result["session_ids"] == ["session-existing", "session-new"]
    assert live_assignment["session_ids"] == ["session-existing", "session-new"]
    assert store_data.nilm_session_history_by_circuit["mains"][0][
        "assignment_id"
    ] == "assignment-pump"


@pytest.mark.asyncio
async def test_primary_signature_replacement_preserves_assignment_history() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    assignment_id = "hvac_1-configured-primary"
    original_assignment = {
        "assignment_id": assignment_id,
        "appliance_id": "hvac_1",
        "display_name": "HVAC 1",
        "appliance_profile": "hvac_blower",
        "mains_circuit_id": "hvac_1",
        "signature_fingerprints": ["condensate-fingerprint"],
        "session_ids": ["session-condensate-1", "session-condensate-2"],
        "confirmed_session_ids": ["session-condensate-1"],
        "rejected_session_ids": ["session-condensate-2"],
        "label_interval_ids": ["interval-condensate-1", "interval-condensate-2"],
        "lifecycle_state": "assigned",
        "confidence": 0.91,
        "created_at": "2026-06-02T12:00:00+00:00",
        "updated_at": "2026-06-02T12:00:00+00:00",
        "created_device": False,
        "publish_entities": False,
        "role": "primary",
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac_1",
                    "name": "HVAC 1",
                    "mode": "mixed",
                    "appliance_profile": "hvac_blower",
                    "sensors": [],
                }
            ]
        },
        store_data=FeatureStoreData(
            nilm_signatures={
                "hvac_1": [
                    {
                        "signature_id": "signature-condensate",
                        "feedback_fingerprint": "condensate-fingerprint",
                        "assignment_id": assignment_id,
                        "review_state": "assigned",
                        "user_label": "HVAC 1",
                    },
                    {
                        "signature_id": "signature-blower",
                        "feedback_fingerprint": "blower-fingerprint",
                    },
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "hvac_1": [deepcopy(original_assignment)]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )
    preserved = {
        key: deepcopy(original_assignment[key])
        for key in (
            "session_ids",
            "confirmed_session_ids",
            "rejected_session_ids",
            "label_interval_ids",
        )
    }
    identity = {
        key: original_assignment[key]
        for key in (
            "assignment_id",
            "appliance_id",
            "display_name",
            "appliance_profile",
            "mains_circuit_id",
            "role",
        )
    }

    await coordinator.async_assign_nilm_signature(
        "hvac_1",
        "signature-blower",
        label="HVAC 1",
        assignment_id=assignment_id,
    )

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit[
        "hvac_1"
    ][0]
    assert assignment["signature_fingerprints"] == ["blower-fingerprint"]
    assert {key: assignment[key] for key in preserved} == preserved
    assert {key: assignment[key] for key in identity} == identity


@pytest.mark.asyncio
async def test_primary_signature_replacement_rolls_back_when_save_fails() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    assignment_id = "hvac_1-configured-primary"
    store_data = FeatureStoreData(
        nilm_signatures={
            "hvac_1": [
                {
                    "signature_id": "signature-condensate",
                    "feedback_fingerprint": "condensate-fingerprint",
                    "assignment_id": assignment_id,
                    "review_state": "assigned",
                    "user_label": "HVAC 1",
                },
                {
                    "signature_id": "signature-blower",
                    "feedback_fingerprint": "blower-fingerprint",
                },
            ]
        },
        nilm_appliance_assignments_by_circuit={
            "hvac_1": [
                {
                    "assignment_id": assignment_id,
                    "appliance_id": "hvac_1",
                    "display_name": "HVAC 1",
                    "appliance_profile": "hvac_blower",
                    "mains_circuit_id": "hvac_1",
                    "signature_fingerprints": ["condensate-fingerprint"],
                    "session_ids": ["session-condensate-1"],
                    "confirmed_session_ids": ["session-condensate-1"],
                    "rejected_session_ids": ["session-condensate-2"],
                    "label_interval_ids": ["interval-condensate-1"],
                    "lifecycle_state": "assigned",
                    "confidence": 0.91,
                    "role": "primary",
                }
            ]
        },
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac_1",
                    "name": "HVAC 1",
                    "mode": "mixed",
                    "appliance_profile": "hvac_blower",
                    "sensors": [],
                }
            ]
        },
        store_data=store_data,
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )
    coordinator.ignored_nilm_signatures.add(("hvac_1", "signature-blower"))
    before_assignments = deepcopy(store_data.nilm_appliance_assignments_by_circuit)
    before_signatures = deepcopy(store_data.nilm_signatures)
    before_ignored = deepcopy(coordinator.ignored_nilm_signatures)
    coordinator.store_persistence.async_save_if_dirty = AsyncMock(
        side_effect=RuntimeError("save failed")
    )

    with pytest.raises(RuntimeError, match="save failed"):
        await coordinator.async_assign_nilm_signature(
            "hvac_1",
            "signature-blower",
            label="HVAC 1",
            assignment_id=assignment_id,
        )

    assert store_data.nilm_appliance_assignments_by_circuit == before_assignments
    assert store_data.nilm_signatures == before_signatures
    assert coordinator.ignored_nilm_signatures == before_ignored


@pytest.mark.asyncio
async def test_session_assignment_claims_only_selected_session() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature-pump",
                        "feedback_fingerprint": "pump-fingerprint",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump",
                        "signature_fingerprint": "pump-fingerprint",
                        "assignment_id": "condensate-pump",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    },
                    {
                        "session_id": "session-other",
                        "signature_fingerprint": "pump-fingerprint",
                        "start": "2026-06-02T12:30:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                    },
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "condensate-pump",
                        "display_name": "Condensate pump",
                        "signature_fingerprints": [],
                        "session_ids": [],
                    },
                    {
                        "assignment_id": "competing-load",
                        "display_name": "Competing load",
                        "signature_fingerprints": ["pump-fingerprint"],
                        "session_ids": ["session-pump"],
                    },
                    ]
                },
            ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    await coordinator.async_assign_nilm_session(
        "mains",
        "session-pump",
        label="Condensate pump",
        assignment_id="condensate-pump",
    )

    assignments = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"]
    target = next(
        assignment
        for assignment in assignments
        if assignment["assignment_id"] == "condensate-pump"
    )
    competing = next(
        assignment
        for assignment in assignments
        if assignment["assignment_id"] == "competing-load"
    )
    session, other_session = (
        coordinator.store_data.nilm_session_history_by_circuit["mains"]
    )
    signature = coordinator.store_data.nilm_signatures["mains"][0]
    assert target["session_ids"] == ["session-pump"]
    assert target["signature_fingerprints"] == []
    assert session["assignment_id"] == "condensate-pump"
    assert "assignment_id" not in other_session
    assert "assignment_id" not in signature
    assert "review_state" not in signature
    assert "session-pump" not in competing["session_ids"]
    assert competing["signature_fingerprints"] == ["pump-fingerprint"]


@pytest.mark.asyncio
async def test_session_assignment_resolves_duration_bound_close_alias() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature-pump",
                        "feedback_fingerprint": "pump-fingerprint",
                        "assignment_id": "competing-load",
                        "review_state": "assigned",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump-open",
                        "signature_fingerprint": "pump-fingerprint",
                        "assignment_id": "competing-load",
                        "on_edge_id": "pump-on",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": None,
                        "_duration_bound_close": {
                            "session_id": "session-pump-closed",
                            "off_edge_id": "pump-off",
                            "end": "2026-06-02T12:15:00+00:00",
                            "duration_seconds": 900.0,
                            "ambiguous": False,
                        },
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "condensate-pump",
                        "display_name": "Condensate pump",
                        "signature_fingerprints": [],
                        "session_ids": [],
                    },
                    {
                        "assignment_id": "competing-load",
                        "display_name": "Competing load",
                        "signature_fingerprints": ["pump-fingerprint"],
                        "session_ids": [
                            "session-pump-closed",
                            "session-pump-open",
                        ],
                    },
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    await coordinator.async_assign_nilm_session(
        "mains",
        "session-pump-closed",
        label="Condensate pump",
        assignment_id="condensate-pump",
    )

    assignments = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"]
    target = next(
        assignment
        for assignment in assignments
        if assignment["assignment_id"] == "condensate-pump"
    )
    competing = next(
        assignment
        for assignment in assignments
        if assignment["assignment_id"] == "competing-load"
    )
    session = coordinator.store_data.nilm_session_history_by_circuit["mains"][0]
    signature = coordinator.store_data.nilm_signatures["mains"][0]
    assert target["session_ids"] == ["session-pump-open"]
    assert target["signature_fingerprints"] == []
    assert competing["session_ids"] == []
    assert competing["signature_fingerprints"] == ["pump-fingerprint"]
    assert session["assignment_id"] == "condensate-pump"
    assert signature["assignment_id"] == "competing-load"
    assert signature["review_state"] == "assigned"
    published_signature = coordinator.data.nilm_review_by_circuit["mains"][0]
    assert published_signature["assignment_id"] == "competing-load"
    assert published_signature["review_state"] == "assigned"


@pytest.mark.asyncio
async def test_session_assignment_resolves_revised_id_by_on_edge() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature-pump",
                        "feedback_fingerprint": "pump-fingerprint",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump-revised",
                        "signature_fingerprint": "pump-fingerprint",
                        "on_edge_id": "pump-on",
                        "off_edge_id": "pump-off-revised",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "condensate-pump",
                        "display_name": "Condensate pump",
                        "signature_fingerprints": [],
                        "session_ids": [],
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    await coordinator.async_assign_nilm_session(
        "mains",
        "session-pump-original",
        label="Condensate pump",
        signature_fingerprint="pump-fingerprint",
        on_edge_id="pump-on",
        assignment_id="condensate-pump",
    )

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit[
        "mains"
    ][0]
    session = coordinator.store_data.nilm_session_history_by_circuit["mains"][0]
    signature = coordinator.store_data.nilm_signatures["mains"][0]
    assert assignment["session_ids"] == ["session-pump-revised"]
    assert assignment["signature_fingerprints"] == []
    assert session["assignment_id"] == "condensate-pump"
    assert "assignment_id" not in signature
    assert "review_state" not in signature


@pytest.mark.asyncio
async def test_session_assignment_persists_one_projected_session() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import NilmEdge
    from custom_components.circuitsetup_energy_analyzer.panel_nilm import (
        _nilm_session_payload_with_actions,
        _nilm_workspace_sessions,
        nilm_workspace_payload,
    )

    fingerprint = (
        "revision=2|direction=on|watts=50-100|var=0-25|va=50-100|"
        "pf=0.000-0.025|split=unknown|leg=unknown|leg_a=unknown|"
        "leg_b=unknown|balance=unknown"
    )
    start = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    edges = [
        NilmEdge(start, 57.792, 0.0, 57.792, 0.0, "on"),
        NilmEdge(
            start + timedelta(minutes=10),
            -57.792,
            0.0,
            -57.792,
            0.0,
            "off",
        ),
        NilmEdge(
            start + timedelta(minutes=20),
            57.792,
            0.0,
            57.792,
            0.0,
            "on",
        ),
        NilmEdge(
            start + timedelta(minutes=30),
            -57.792,
            0.0,
            -57.792,
            0.0,
            "off",
        ),
    ]
    signatures = [
        {
            "signature_id": "signature-pump",
            "feedback_fingerprint": fingerprint,
        }
    ]
    assignments = [
        {
            "assignment_id": "condensate-pump",
            "display_name": "Condensate pump",
            "signature_fingerprints": [],
            "session_ids": [],
        }
    ]
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={"mains": signatures},
            nilm_session_history_by_circuit={"mains": []},
            nilm_appliance_assignments_by_circuit={"mains": assignments},
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )
    coordinator.circuit_configs = (
        CircuitConfig(
            circuit_id="mains",
            name="Mains NILM",
            appliance_profile=ApplianceProfile.MAINS_NILM,
            mode=CircuitMode.MAINS_NILM,
            sensors=(SensorRef("sensor.mains_power", SensorRole.REAL_POWER),),
            nilm_detection_enabled=True,
        ),
    )
    coordinator._nilm_unmatched_edges["mains"] = edges
    projected = _nilm_workspace_sessions(
        edges,
        "mains",
        signatures=signatures,
        assignments=assignments,
        limit=None,
    )
    assert len(projected) == 2
    action = _nilm_session_payload_with_actions(projected[0])["actions"]["assign"]
    sibling_id = projected[1]["session_id"]

    await coordinator.async_assign_nilm_session(
        action["data"]["circuit_id"],
        action["data"]["session_id"],
        label="Condensate pump",
        signature_fingerprint=action["data"]["signature_fingerprint"],
        on_edge_id=action["data"]["on_edge_id"],
        assignment_id="condensate-pump",
    )

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit[
        "mains"
    ][0]
    history = coordinator.store_data.nilm_session_history_by_circuit["mains"]
    assert assignment["session_ids"] == [action["data"]["session_id"]]
    assert assignment["signature_fingerprints"] == []
    selected_history = next(
        session
        for session in history
        if session["session_id"] == action["data"]["session_id"]
    )
    assert selected_history["assignment_id"] == "condensate-pump"

    refreshed = nilm_workspace_payload([coordinator], circuit_id="mains")
    refreshed_sessions = {
        session["session_id"]: session for session in refreshed["sessions"]
    }
    assert refreshed_sessions[action["data"]["session_id"]]["assignment_id"] == (
        "condensate-pump"
    )
    assert not refreshed_sessions[sibling_id].get("assignment_id")
    assert refreshed["lanes"]["needs_review"]["session_ids"] == [
        action["data"]["session_id"],
        sibling_id,
    ]


@pytest.mark.asyncio
async def test_session_assignment_does_not_materialize_missing_signature() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.runtime_factory import (
        NILM_SIGNATURES_MAX_ITEMS_PER_CIRCUIT,
    )

    fingerprint = (
        "revision=2|direction=on|watts=50-100|var=0-25|va=150-200|"
        "pf=0.025-0.050|split=unknown|leg=unknown|leg_a=unknown|"
        "leg_b=unknown|balance=unknown"
    )
    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {"signature_id": f"retained-{index}"}
                    for index in range(NILM_SIGNATURES_MAX_ITEMS_PER_CIRCUIT)
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump",
                        "signature_fingerprint": fingerprint,
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "condensate-pump",
                        "display_name": "Condensate pump",
                        "signature_fingerprints": [],
                        "session_ids": [],
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_assign_nilm_session(
        "mains",
        "session-pump",
        label="Condensate pump",
        assignment_id="condensate-pump",
    )
    coordinator.store_persistence.prune_nilm_history(now)

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit[
        "mains"
    ][0]
    session = coordinator.store_data.nilm_session_history_by_circuit["mains"][0]
    assert assignment["session_ids"] == ["session-pump"]
    assert assignment["signature_fingerprints"] == []
    assert session["assignment_id"] == "condensate-pump"
    assert len(coordinator.store_data.nilm_signatures["mains"]) == (
        NILM_SIGNATURES_MAX_ITEMS_PER_CIRCUIT
    )
    assert all(
        item.get("feedback_fingerprint") != fingerprint
        for item in coordinator.store_data.nilm_signatures["mains"]
    )


@pytest.mark.asyncio
async def test_session_assignment_ignores_merged_signature_duplicate() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature-pump",
                        "feedback_fingerprint": "pump-fingerprint",
                    },
                    {
                        "signature_id": "signature-merged-pump",
                        "feedback_fingerprint": "pump-fingerprint",
                        "review_state": "merged",
                        "assignment_id": "merged-archive",
                    },
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump",
                        "signature_fingerprint": "pump-fingerprint",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    await coordinator.async_assign_nilm_session(
        "mains",
        "session-pump",
        label="Condensate pump",
        assignment_id="condensate-pump",
    )

    active, merged = coordinator.store_data.nilm_signatures["mains"]
    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit[
        "mains"
    ][0]
    session = coordinator.store_data.nilm_session_history_by_circuit["mains"][0]
    assert "assignment_id" not in active
    assert "review_state" not in active
    assert merged["assignment_id"] == "merged-archive"
    assert merged["review_state"] == "merged"
    assert assignment["signature_fingerprints"] == []
    assert assignment["session_ids"] == ["session-pump"]
    assert session["assignment_id"] == "condensate-pump"


@pytest.mark.asyncio
async def test_session_assignment_allows_duplicate_active_signatures() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    signatures = [
        {
            "signature_id": "signature-pump-a",
            "feedback_fingerprint": "pump-fingerprint",
        },
        {
            "signature_id": "signature-pump-b",
            "feedback_fingerprint": "pump-fingerprint",
        },
    ]
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={"mains": signatures},
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump",
                        "signature_fingerprint": "pump-fingerprint",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    assignment = await coordinator.async_assign_nilm_session(
        "mains",
        "session-pump",
        label="Condensate pump",
        assignment_id="condensate-pump",
    )

    assert assignment["session_ids"] == ["session-pump"]
    assert assignment["signature_fingerprints"] == []
    assert all("assignment_id" not in signature for signature in signatures)
    assert all("review_state" not in signature for signature in signatures)


@pytest.mark.asyncio
async def test_session_assignment_rejects_ignored_signature_only_match() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature-pump",
                        "feedback_fingerprint": "pump-fingerprint",
                        "ignored": True,
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump",
                        "signature_fingerprint": "pump-fingerprint",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="Unknown or ambiguous retained signature"):
        await coordinator.async_assign_nilm_session(
            "mains",
            "session-pump",
            label="Condensate pump",
            assignment_id="condensate-pump",
        )

    assert "mains" not in coordinator.store_data.nilm_appliance_assignments_by_circuit
    assert "assignment_id" not in coordinator.store_data.nilm_signatures["mains"][0]


@pytest.mark.asyncio
async def test_session_assignment_rejects_pruned_ignored_signature_owner() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    fingerprint = "revision=2|direction=on|watts=50-100"
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={"mains": []},
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump",
                        "signature_fingerprint": fingerprint,
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "ignored-load",
                        "display_name": "Ignored load",
                        "lifecycle_state": "ignored",
                        "signature_fingerprints": [fingerprint],
                        "session_ids": [],
                    },
                    {
                        "assignment_id": "condensate-pump",
                        "display_name": "Condensate pump",
                        "signature_fingerprints": [],
                        "session_ids": [],
                    },
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="Unknown or ambiguous retained signature"):
        await coordinator.async_assign_nilm_session(
            "mains",
            "session-pump",
            label="Condensate pump",
            assignment_id="condensate-pump",
        )

    ignored, target = (
        coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"]
    )
    assert ignored["signature_fingerprints"] == [fingerprint]
    assert target["signature_fingerprints"] == []
    assert target["session_ids"] == []
    assert coordinator.store_data.nilm_signatures["mains"] == []


@pytest.mark.asyncio
async def test_session_assignment_rolls_back_when_save_fails() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    store_data = FeatureStoreData(
        nilm_signatures={
            "mains": [
                {
                    "signature_id": "signature-pump",
                    "feedback_fingerprint": "pump-fingerprint",
                }
            ]
        },
        nilm_session_history_by_circuit={
            "mains": [
                {
                    "session_id": "session-pump",
                    "signature_fingerprint": "pump-fingerprint",
                    "start": "2026-06-02T12:00:00+00:00",
                    "end": "2026-06-02T12:15:00+00:00",
                }
            ]
        },
        nilm_appliance_assignments_by_circuit={
            "mains": [
                {
                    "assignment_id": "condensate-pump",
                    "display_name": "Condensate pump",
                    "signature_fingerprints": [],
                    "session_ids": [],
                },
                {
                    "assignment_id": "competing-load",
                    "display_name": "Competing load",
                    "signature_fingerprints": ["pump-fingerprint"],
                    "session_ids": ["session-pump"],
                },
            ]
        },
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=store_data,
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )
    before_assignments = deepcopy(store_data.nilm_appliance_assignments_by_circuit)
    before_signatures = deepcopy(store_data.nilm_signatures)
    before_sessions = deepcopy(store_data.nilm_session_history_by_circuit)
    coordinator.ignored_nilm_signatures.add(("mains", "signature-pump"))
    coordinator.store_persistence.async_save_if_dirty = AsyncMock(
        side_effect=RuntimeError("save failed")
    )

    with pytest.raises(RuntimeError, match="save failed"):
        await coordinator.async_assign_nilm_session(
            "mains",
            "session-pump",
            label="Condensate pump",
            assignment_id="condensate-pump",
        )

    assert store_data.nilm_appliance_assignments_by_circuit == before_assignments
    assert store_data.nilm_signatures == before_signatures
    assert store_data.nilm_session_history_by_circuit == before_sessions
    assert ("mains", "signature-pump") in coordinator.ignored_nilm_signatures
    published_signature = coordinator.data.nilm_review_by_circuit["mains"][0]
    assert published_signature["review_state"] == "new"
    assert "assignment_id" not in published_signature


@pytest.mark.asyncio
async def test_session_rollback_serializes_signature_assignment() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature-pump",
                        "feedback_fingerprint": "pump-fingerprint",
                    },
                    {
                        "signature_id": "signature-fan",
                        "feedback_fingerprint": "fan-fingerprint",
                    },
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-pump",
                        "signature_fingerprint": "pump-fingerprint",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:15:00+00:00",
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )
    session_save_started = asyncio.Event()
    release_session_save = asyncio.Event()
    save_calls = 0

    async def save_if_dirty(_: datetime) -> None:
        nonlocal save_calls
        save_calls += 1
        if save_calls == 1:
            session_save_started.set()
            await release_session_save.wait()
            raise RuntimeError("save failed")

    coordinator.store_persistence.async_save_if_dirty = save_if_dirty
    session_task = asyncio.create_task(
        coordinator.async_assign_nilm_session(
            "mains",
            "session-pump",
            label="Condensate pump",
            assignment_id="condensate-pump",
        )
    )
    await session_save_started.wait()
    signature_task = asyncio.create_task(
        coordinator.async_assign_nilm_signature(
            "mains",
            "signature-fan",
            label="Air handler fan",
            assignment_id="air-handler-fan",
        )
    )
    await asyncio.sleep(0)
    signature_completed_during_session_save = signature_task.done()
    release_session_save.set()

    with pytest.raises(RuntimeError, match="save failed"):
        await session_task
    signature_assignment = await signature_task

    assert signature_completed_during_session_save is False
    assert signature_assignment["assignment_id"] == "air-handler-fan"
    fan_signature = coordinator.store_data.nilm_signatures["mains"][1]
    assert fan_signature["assignment_id"] == "air-handler-fan"
    fan_assignment = next(
        assignment
        for assignment in coordinator.store_data.nilm_appliance_assignments_by_circuit[
            "mains"
        ]
        if assignment["assignment_id"] == "air-handler-fan"
    )
    assert fan_assignment["signature_fingerprints"] == ["fan-fingerprint"]


@pytest.mark.asyncio
async def test_nilm_appliance_assignments_are_bounded_per_circuit() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.runtime_factory import (
        NILM_ASSIGNMENT_MAX_ITEMS_PER_CIRCUIT,
    )

    store_data = FeatureStoreData(
        nilm_signatures={
            "mains": [
                {
                    "signature_id": f"signature-{index}",
                    "feedback_fingerprint": f"fingerprint-{index}",
                }
                for index in range(NILM_ASSIGNMENT_MAX_ITEMS_PER_CIRCUIT + 1)
            ]
        },
        nilm_session_history_by_circuit={
            "mains": [
                {
                    "session_id": f"session-{index}",
                    "signature_fingerprint": f"fingerprint-{index}",
                    "start": "2026-06-02T12:00:00+00:00",
                    "end": "2026-06-02T12:15:00+00:00",
                }
                for index in range(NILM_ASSIGNMENT_MAX_ITEMS_PER_CIRCUIT + 1)
            ]
        },
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=store_data,
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    for index in range(NILM_ASSIGNMENT_MAX_ITEMS_PER_CIRCUIT + 1):
        await coordinator.async_assign_nilm_session(
            "mains",
            f"session-{index}",
            label=f"Load {index}",
            appliance_id=f"load-{index}",
        )

    assignments = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"]
    assert len(assignments) == NILM_ASSIGNMENT_MAX_ITEMS_PER_CIRCUIT
    assert assignments[0]["display_name"] == "Load 1"
    assert assignments[-1]["display_name"] == "Load 64"


@pytest.mark.asyncio
async def test_nilm_session_validation_updates_assignment_metrics() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = {"value": datetime(2026, 6, 2, 14, 0, tzinfo=UTC)}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session_1",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["fingerprint_1"],
                        "session_ids": ["session_1"],
                        "label_interval_ids": [],
                        "lifecycle_state": "assigned",
                        "confidence": 0.8,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": False,
                        "publish_entities": False,
                    }
                ]
            },
        ),
        now_fn=lambda: now["value"],
    )

    validated = await coordinator.async_validate_nilm_session("mains", "session_1")

    assert validated["feedback_evidence_score"] == pytest.approx(0.05)
    assert validated["lifecycle_state"] == "validated"
    assert validated["confirmed_session_ids"] == ["session_1"]
    assert validated["rejected_session_ids"] == []
    assert validated["confirmed_sessions"] == 1
    assert validated["rejected_sessions"] == 0
    assert validated["adjusted_sessions"] == 0
    assert validated["false_positive_rate"] == pytest.approx(0.0)
    assert validated["false_negative_rate"] == pytest.approx(0.0)
    assert validated["median_power_error"] is None
    assert validated["energy_estimate_error"] is None
    assert validated["last_validation"] == "correct"
    assert validated["last_validated_at"] == "2026-06-02T14:00:00+00:00"
    assert validated["typical_duration_seconds"] == pytest.approx(2700.0)
    assert validated["min_duration_seconds"] == pytest.approx(1350.0)
    assert validated["max_duration_seconds"] == pytest.approx(5400.0)

    duplicate_validated = await coordinator.async_validate_nilm_session(
        "mains",
        "session_1",
    )

    assert duplicate_validated["feedback_evidence_score"] == pytest.approx(0.05)
    assert duplicate_validated["confirmed_sessions"] == 1

    now["value"] = datetime(2026, 6, 2, 14, 5, tzinfo=UTC)
    rejected = await coordinator.async_reject_nilm_session("mains", "session_1")

    assert rejected["feedback_evidence_score"] == pytest.approx(0.0)
    assert rejected["lifecycle_state"] == "needs_validation"
    assert rejected["confirmed_session_ids"] == []
    assert rejected["rejected_session_ids"] == ["session_1"]
    assert rejected["confirmed_sessions"] == 0
    assert rejected["rejected_sessions"] == 1
    assert rejected["adjusted_sessions"] == 0
    assert rejected["false_positive_rate"] == pytest.approx(1.0)
    assert rejected["false_negative_rate"] == pytest.approx(0.0)
    assert rejected["median_power_error"] is None
    assert rejected["energy_estimate_error"] is None
    assert rejected["last_validation"] == "wrong_appliance"
    assert rejected["last_rejected_at"] == "2026-06-02T14:05:00+00:00"
    assert "typical_duration_seconds" not in rejected
    assert "min_duration_seconds" not in rejected
    assert "max_duration_seconds" not in rejected

    duplicate_rejected = await coordinator.async_reject_nilm_session(
        "mains",
        "session_1",
    )

    assert duplicate_rejected["feedback_evidence_score"] == pytest.approx(0.0)
    assert duplicate_rejected["rejected_sessions"] == 1


@pytest.mark.asyncio
async def test_nilm_session_validation_retires_matching_finished_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 14, 0, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=datetime(2026, 6, 2, 13, 50, tzinfo=UTC),
        circuit_id="mains",
        severity=Severity.INFO,
        message="Dishwasher: a detected estimated run ended.",
        feature="nilm_appliance_finished",
        observed_value=0.9,
        baseline_value=0.8,
        features={
            "source": "nilm",
            "assignment_id": "assignment-dishwasher",
            "notification_key": "assignment-dishwasher:session_1",
            "session_id": "session_1",
        },
    )
    alert_id = notifications_module.notification_id_for_alert(alert)
    dismissed: list[str] = []

    async def dismiss_notification(hass: Any, notification_id: str) -> None:
        del hass
        dismissed.append(notification_id)

    monkeypatch.setattr(
        notifications_module,
        "async_dismiss_persistent_notification",
        dismiss_notification,
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            alerts=[alert],
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session_1",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["fingerprint_1"],
                        "session_ids": ["session_1"],
                        "label_interval_ids": [],
                        "lifecycle_state": "assigned",
                        "confidence": 0.9,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )
    coordinator.state.active_alerts_by_circuit["mains"] = [alert]
    coordinator.notification_controller.notified_alert_ids.add(alert_id)

    async with asyncio.timeout(3):
        await coordinator.async_validate_nilm_session("mains", "session_1")

    assert coordinator.store_data.alerts == []
    assert coordinator.state.active_alerts_by_circuit == {}
    assert dismissed == [
        notifications_module.alert_persistent_notification_id(
            alert_id, coordinator.entry_id
        )
    ]
    assert coordinator.notification_controller.notified_alert_ids == set()
    feedback = tuple(coordinator.store_data.alert_feedback.values())
    assert len(feedback) == 1
    assert feedback[0]["status"] == "correct"
    assert feedback[0]["source_alert_id"] == alert_id


@pytest.mark.asyncio
async def test_nilm_session_validation_keeps_duration_bounds_ordered() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "legacy-short",
                        "assignment_id": "assignment-load",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:00:10+00:00",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-load",
                        "session_ids": ["legacy-short"],
                        "confidence": 0.8,
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 13, 0, tzinfo=UTC),
    )

    assignment = await coordinator.async_validate_nilm_session(
        "mains",
        "legacy-short",
    )

    assert assignment["min_duration_seconds"] == pytest.approx(30.0)
    assert assignment["max_duration_seconds"] == pytest.approx(30.0)


@pytest.mark.asyncio
async def test_nilm_validation_refreshes_history_for_new_duration_bounds() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import (
        NilmEdge,
        nilm_session_to_dict,
        pair_nilm_sessions_for_signatures,
    )

    start = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    edges = [
        NilmEdge(start, 650.0, 0.0, 650.0, 0.0, "on"),
        NilmEdge(start + timedelta(hours=1), -650.0, 0.0, -650.0, 0.0, "off"),
    ]
    stale_session = nilm_session_to_dict(
        pair_nilm_sessions_for_signatures(
            edges,
            mains_circuit_id="mains",
            signature_specs=[
                {
                    "signature_fingerprint": "signature_1",
                    "assignment_id": "assignment-load",
                    "typical_watts": 650.0,
                }
            ],
        )[0]
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [{"signature_id": "signature_1", "typical_watts": 650.0}]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "confirmed-short",
                        "assignment_id": "assignment-load",
                        "start": "2026-06-02T13:45:00+00:00",
                        "end": "2026-06-02T13:50:00+00:00",
                    },
                    stale_session,
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-load",
                        "signature_fingerprints": ["signature_1"],
                        "session_ids": ["confirmed-short"],
                        "rejected_session_ids": [stale_session["session_id"]],
                        "confidence": 0.8,
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 14, 0, tzinfo=UTC),
    )
    coordinator._nilm_unmatched_edges["mains"] = edges

    await coordinator.async_validate_nilm_session("mains", "confirmed-short")

    revised = next(
        session
        for session in coordinator.store_data.nilm_session_history_by_circuit["mains"]
        if session.get("on_edge_id") == stale_session["on_edge_id"]
    )
    assert revised["end"] is None
    assert revised["assignment_id"] == "assignment-load"
    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"][
        0
    ]
    assert assignment["rejected_session_ids"] == [revised["session_id"]]

    coordinator._nilm_unmatched_edges["mains"] = []
    await coordinator.async_reject_nilm_session("mains", "confirmed-short")

    restored = next(
        session
        for session in coordinator.store_data.nilm_session_history_by_circuit["mains"]
        if session.get("on_edge_id") == stale_session["on_edge_id"]
    )
    assert restored["session_id"] == stale_session["session_id"]
    assert restored["end"] == stale_session["end"]
    assert restored["duration_seconds"] == stale_session["duration_seconds"]
    assert stale_session["session_id"] in assignment["rejected_session_ids"]
    assert revised["session_id"] not in assignment["rejected_session_ids"]


@pytest.mark.asyncio
async def test_nilm_validation_reopens_stale_history_without_live_edges() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import _nilm_session_id

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "confirmed-short",
                        "assignment_id": "assignment-load",
                        "start": "2026-06-02T13:45:00+00:00",
                        "end": "2026-06-02T13:50:00+00:00",
                    },
                    {
                        "session_id": "stale-long",
                        "mains_circuit_id": "mains",
                        "signature_fingerprint": "signature_1",
                        "on_edge_id": "on-edge",
                        "off_edge_id": "off-edge",
                        "assignment_id": "assignment-load",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T13:00:00+00:00",
                        "duration_seconds": 3600.0,
                        "median_power_w": 650.0,
                        "estimated_energy_kwh": 0.65,
                        "confidence": 0.9,
                    },
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-load",
                        "signature_fingerprints": ["signature_1"],
                        "session_ids": ["confirmed-short", "stale-long"],
                        "confidence": 0.8,
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 14, 0, tzinfo=UTC),
    )

    await coordinator.async_validate_nilm_session("mains", "confirmed-short")

    reopened = next(
        session
        for session in coordinator.store_data.nilm_session_history_by_circuit["mains"]
        if session.get("on_edge_id") == "on-edge"
    )
    assert reopened["session_id"] == _nilm_session_id(
        "mains", "signature_1", "on-edge", None
    )
    assert reopened["end"] is None
    assert reopened["off_edge_id"] is None
    assert reopened["duration_seconds"] is None
    assert reopened["estimated_energy_kwh"] == pytest.approx(0.0)

    await coordinator.async_reject_nilm_session("mains", "confirmed-short")

    restored = next(
        session
        for session in coordinator.store_data.nilm_session_history_by_circuit["mains"]
        if session.get("on_edge_id") == "on-edge"
    )
    assert restored["session_id"] == "stale-long"
    assert restored["off_edge_id"] == "off-edge"
    assert restored["end"] == "2026-06-02T13:00:00+00:00"
    assert restored["duration_seconds"] == pytest.approx(3600.0)
    assert restored["estimated_energy_kwh"] == pytest.approx(0.65)

    await coordinator.async_validate_nilm_session("mains", "confirmed-short")
    reopened_id = next(
        session["session_id"]
        for session in coordinator.store_data.nilm_session_history_by_circuit["mains"]
        if session.get("on_edge_id") == "on-edge"
    )
    assignment = await coordinator.async_validate_nilm_session(
        "mains",
        reopened_id,
        assignment_id="assignment-load",
    )

    reconfirmed = next(
        session
        for session in coordinator.store_data.nilm_session_history_by_circuit["mains"]
        if session.get("on_edge_id") == "on-edge"
    )
    assert reconfirmed["session_id"] == "stale-long"
    assert reconfirmed["end"] == "2026-06-02T13:00:00+00:00"
    assert assignment["max_duration_seconds"] == pytest.approx(3900.0)
    assert assignment["confirmed_session_ids"] == [
        "confirmed-short",
        "stale-long",
    ]

    assignment = await coordinator.async_reject_nilm_session(
        "mains",
        "confirmed-short",
    )

    assert assignment["confirmed_session_ids"] == ["stale-long"]
    assert assignment["max_duration_seconds"] == pytest.approx(7200.0)


@pytest.mark.asyncio
async def test_nilm_assignment_history_validation_confirms_matches() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 14, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-dishwasher",
                        "mains_circuit_id": "mains",
                        "appliance_id": "dishwasher",
                        "label": "Dishwasher",
                        "start": "2026-06-02T12:10:00+00:00",
                        "end": "2026-06-02T12:40:00+00:00",
                        "source": "sensor",
                        "confidence": 1.0,
                        "mains_entity_id": "sensor.mains_power",
                        "ground_truth_entity_id": "sensor.dishwasher_power",
                        "median_power_w": 800.0,
                        "estimated_energy_kwh": 0.5,
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-match",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                        "confidence": 0.78,
                        "median_power_w": 820.0,
                        "estimated_energy_kwh": 0.615,
                    },
                    {
                        "session_id": "session-later",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T13:00:00+00:00",
                        "end": "2026-06-02T13:45:00+00:00",
                        "confidence": 0.76,
                    },
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": [],
                        "session_ids": ["session-match", "session-later"],
                        "label_interval_ids": ["label-dishwasher"],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": ["session-match"],
                        "last_validation": "history",
                        "lifecycle_state": "assigned",
                        "confidence": 0.8,
                        "created_at": "2026-06-02T11:00:00+00:00",
                        "updated_at": "2026-06-02T11:00:00+00:00",
                        "created_device": False,
                        "publish_entities": False,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    validated = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert validated["confirmed_session_ids"] == ["session-match"]
    assert validated["rejected_session_ids"] == []
    assert validated["confirmed_sessions"] == 1
    assert validated["rejected_sessions"] == 0
    assert validated["adjusted_sessions"] == 0
    assert validated["feedback_evidence_score"] == pytest.approx(0.05)
    assert validated["lifecycle_state"] == "validated"
    assert validated["last_validation"] == "history"
    assert validated["last_validated_at"] == "2026-06-02T14:00:00+00:00"
    assert validated["ground_truth_interval_count"] == 1
    assert validated["matched_ground_truth_count"] == 1
    assert validated["missed_ground_truth_count"] == 0
    assert validated["false_positive_rate"] == pytest.approx(0.0)
    assert validated["false_negative_rate"] == pytest.approx(0.0)
    assert validated["validation_true_positive_count"] == 1
    assert validated["validation_false_positive_count"] == 0
    assert validated["validation_false_negative_count"] == 0
    assert validated["validation_precision"] == pytest.approx(1.0)
    assert validated["validation_recall"] == pytest.approx(1.0)
    assert validated["validation_f1"] == pytest.approx(1.0)
    assert validated["validation_evaluable_session_count"] == 1
    assert validated["validation_unevaluated_session_count"] == 1
    assert validated["median_temporal_iou"] == pytest.approx(0.667)
    assert validated["median_start_error_seconds"] == pytest.approx(600.0)
    assert validated["median_end_error_seconds"] == pytest.approx(300.0)
    assert validated["median_duration_error_seconds"] == pytest.approx(900.0)
    assert validated["history_validation_session_ids"] == ["session-match"]
    assert validated["history_validation_revision"] == 2
    assert validated["history_validation_matches"] == [
        {
            "session_id": "session-match",
            "interval_id": "label-dishwasher",
            "score": pytest.approx(0.617),
            "iou": pytest.approx(0.667),
            "ground_truth_coverage": pytest.approx(1.0),
            "prediction_coverage": pytest.approx(0.667),
            "start_error_seconds": 600.0,
            "end_error_seconds": 300.0,
            "duration_error_seconds": 900.0,
        }
    ]
    assert validated["median_power_error"] == pytest.approx(20.0)
    assert validated["energy_estimate_error"] == pytest.approx(0.115)
    assert "session-later" not in validated["confirmed_session_ids"]


@pytest.mark.asyncio
async def test_nilm_assignment_history_validation_recomputes_existing_matches() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = {"value": datetime(2026, 6, 2, 14, 0, tzinfo=UTC)}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-dishwasher",
                        "mains_circuit_id": "mains",
                        "appliance_id": "dishwasher",
                        "label": "Dishwasher",
                        "start": "2026-06-02T12:10:00+00:00",
                        "end": "2026-06-02T12:40:00+00:00",
                        "source": "sensor",
                        "confidence": 1.0,
                        "ground_truth_entity_id": "sensor.dishwasher_power",
                        "median_power_w": 800.0,
                        "estimated_energy_kwh": 0.5,
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-match",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                        "confidence": 0.78,
                        "median_power_w": 820.0,
                        "estimated_energy_kwh": 0.615,
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": [],
                        "session_ids": ["session-match"],
                        "label_interval_ids": ["label-dishwasher"],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": [],
                        "lifecycle_state": "assigned",
                        "confidence": 0.8,
                    }
                ]
            },
        ),
        now_fn=lambda: now["value"],
    )

    first = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )
    coordinator.store_data.nilm_label_intervals_by_circuit["mains"][0][
        "median_power_w"
    ] = 900.0
    coordinator.store_data.nilm_label_intervals_by_circuit["mains"][0][
        "estimated_energy_kwh"
    ] = 0.7
    now["value"] = datetime(2026, 6, 2, 14, 5, tzinfo=UTC)

    second = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert first["feedback_evidence_score"] == pytest.approx(0.05)
    assert second["feedback_evidence_score"] == pytest.approx(0.05)
    assert second["matched_ground_truth_count"] == 1
    assert second["median_power_error"] == pytest.approx(80.0)
    assert second["energy_estimate_error"] == pytest.approx(0.085)
    assert second["last_validated_at"] == "2026-06-02T14:05:00+00:00"


@pytest.mark.asyncio
async def test_nilm_assignment_history_validation_rejects_direct_meter_conflicts() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 15, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-dishwasher",
                        "mains_circuit_id": "mains",
                        "appliance_id": "dishwasher",
                        "label": "Dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:30:00+00:00",
                        "validation_start": "2026-06-02T12:00:00+00:00",
                        "validation_end": "2026-06-02T14:00:00+00:00",
                        "source": "sensor",
                        "confidence": 1.0,
                        "ground_truth_entity_id": "sensor.dishwasher_power",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-false-positive",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T13:00:00+00:00",
                        "end": "2026-06-02T13:30:00+00:00",
                        "confidence": 0.78,
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": [],
                        "session_ids": ["session-false-positive"],
                        "label_interval_ids": ["label-dishwasher"],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": [],
                        "lifecycle_state": "published",
                        "confidence": 0.8,
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    validated = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert validated["confirmed_session_ids"] == []
    assert validated["rejected_session_ids"] == ["session-false-positive"]
    assert validated["confirmed_sessions"] == 0
    assert validated["rejected_sessions"] == 1
    assert validated["adjusted_sessions"] == 0
    assert validated["feedback_evidence_score"] == pytest.approx(0.0)
    assert validated["lifecycle_state"] == "published"
    assert validated["validation_status"] == "conflict"
    assert validated["publication_review_required"] is True
    assert validated["last_validation"] == "direct_meter_conflict"
    assert validated["last_rejected_at"] == "2026-06-02T15:00:00+00:00"
    assert validated["ground_truth_interval_count"] == 1
    assert validated["matched_ground_truth_count"] == 0
    assert validated["missed_ground_truth_count"] == 1
    assert validated["false_positive_rate"] == pytest.approx(1.0)
    assert validated["false_negative_rate"] == pytest.approx(1.0)
    assert validated["median_power_error"] is None
    assert validated["energy_estimate_error"] is None
    assert validated["validation_window_start"] == "2026-06-02T12:00:00+00:00"
    assert validated["validation_window_end"] == "2026-06-02T14:00:00+00:00"


@pytest.mark.asyncio
async def test_nilm_assignment_history_validation_preserves_existing_conflicts() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 15, 5, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-dishwasher",
                        "mains_circuit_id": "mains",
                        "appliance_id": "dishwasher",
                        "label": "Dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:30:00+00:00",
                        "validation_start": "2026-06-02T12:00:00+00:00",
                        "validation_end": "2026-06-02T14:00:00+00:00",
                        "source": "sensor",
                        "confidence": 1.0,
                        "ground_truth_entity_id": "sensor.dishwasher_power",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-false-positive",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T13:00:00+00:00",
                        "end": "2026-06-02T13:30:00+00:00",
                        "confidence": 0.78,
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": [],
                        "session_ids": ["session-false-positive"],
                        "label_interval_ids": ["label-dishwasher"],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": ["session-false-positive"],
                        "lifecycle_state": "conflict",
                        "confidence": 0.65,
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    first = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )
    second = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert first["rejected_session_ids"] == ["session-false-positive"]
    assert first["history_validation_session_ids"] == ["session-false-positive"]
    assert first["history_validation_manual_session_ids"] == [
        "session-false-positive"
    ]
    assert "feedback_evidence_score" not in first
    assert second["rejected_session_ids"] == ["session-false-positive"]
    assert "feedback_evidence_score" not in second
    assert second["lifecycle_state"] == "conflict"
    assert second["last_validation"] == "direct_meter_conflict"
    assert second["last_rejected_at"] == "2026-06-02T15:05:00+00:00"


@pytest.mark.asyncio
async def test_nilm_history_validation_records_false_negative_without_prediction(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-dishwasher",
                        "assignment_id": "assignment-dishwasher",
                        "ground_truth_entity_id": "sensor.dishwasher_power",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:30:00+00:00",
                    }
                ]
            },
            nilm_session_history_by_circuit={"mains": []},
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "session_ids": [],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": [],
                        "lifecycle_state": "published",
                        "publish_entities": True,
                        "confidence": 0.8,
                    }
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 15, 10, tzinfo=UTC),
    )

    validated = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert validated["lifecycle_state"] == "published"
    assert validated["validation_status"] == "needs_validation"
    assert validated["publication_review_required"] is True
    assert validated["validation_true_positive_count"] == 0
    assert validated["validation_false_positive_count"] == 0
    assert validated["validation_false_negative_count"] == 1
    assert validated["validation_precision"] is None
    assert validated["validation_recall"] == pytest.approx(0.0)
    assert validated["validation_f1"] is None


@pytest.mark.asyncio
async def test_nilm_assignment_history_validation_keeps_manual_decisions_idempotently(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = {"value": datetime(2026, 6, 2, 15, 15, tzinfo=UTC)}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-dishwasher",
                        "assignment_id": "assignment-dishwasher",
                        "ground_truth_entity_id": "sensor.dishwasher_power",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:30:00+00:00",
                        "validation_start": "2026-06-02T12:00:00+00:00",
                        "validation_end": "2026-06-02T14:00:00+00:00",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "history-match",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:30:00+00:00",
                    },
                    {
                        "session_id": "history-false-positive",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T13:00:00+00:00",
                        "end": "2026-06-02T13:30:00+00:00",
                    },
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "session_ids": [
                            "history-match",
                            "history-false-positive",
                            "manual-confirm",
                            "manual-reject",
                        ],
                        "confirmed_session_ids": ["manual-confirm"],
                        "rejected_session_ids": ["manual-reject"],
                        "lifecycle_state": "assigned",
                        "confidence": 0.6,
                    }
                ]
            },
        ),
        now_fn=lambda: now["value"],
    )

    first = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )
    now["value"] = datetime(2026, 6, 2, 15, 20, tzinfo=UTC)
    second = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert first["confirmed_session_ids"] == ["manual-confirm", "history-match"]
    assert first["rejected_session_ids"] == [
        "manual-reject",
        "history-false-positive",
    ]
    assert first["history_validation_session_ids"] == [
        "history-match",
        "history-false-positive",
    ]
    assert first["feedback_evidence_score"] == pytest.approx(0.0)
    assert second["confirmed_session_ids"] == first["confirmed_session_ids"]
    assert second["rejected_session_ids"] == first["rejected_session_ids"]
    assert second["feedback_evidence_score"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_nilm_assignment_history_validation_rolls_back_on_save_failure() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    store_data = FeatureStoreData(
        nilm_label_intervals_by_circuit={
            "mains": [
                {
                    "interval_id": "label-dishwasher",
                    "assignment_id": "assignment-dishwasher",
                    "ground_truth_entity_id": "sensor.dishwasher_power",
                    "start": "2026-06-02T12:00:00+00:00",
                    "end": "2026-06-02T12:30:00+00:00",
                }
            ]
        },
        nilm_session_history_by_circuit={
            "mains": [
                {
                    "session_id": "session-match",
                    "assignment_id": "assignment-dishwasher",
                    "start": "2026-06-02T12:00:00+00:00",
                    "end": "2026-06-02T12:30:00+00:00",
                }
            ]
        },
        nilm_appliance_assignments_by_circuit={
            "mains": [
                {
                    "assignment_id": "assignment-dishwasher",
                    "appliance_id": "dishwasher",
                    "display_name": "Dishwasher",
                    "session_ids": ["session-match"],
                    "confirmed_session_ids": [],
                    "rejected_session_ids": [],
                    "lifecycle_state": "assigned",
                    "confidence": 0.8,
                }
            ]
        },
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=store_data,
        now_fn=lambda: datetime(2026, 6, 2, 15, 30, tzinfo=UTC),
    )
    original = deepcopy(store_data.nilm_appliance_assignments_by_circuit)
    save = AsyncMock(side_effect=[RuntimeError("save failed"), None])
    coordinator.store_persistence.async_save_if_dirty = save

    with pytest.raises(RuntimeError, match="save failed"):
        await coordinator.async_validate_nilm_assignment_history(
            "mains",
            "assignment-dishwasher",
        )

    assert coordinator.store_data.nilm_appliance_assignments_by_circuit == original
    assert save.await_count == 2


@pytest.mark.asyncio
async def test_adjusted_nilm_label_interval_improves_history_matching() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = {"value": datetime(2026, 6, 2, 15, 0, tzinfo=UTC)}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-dishwasher",
                        "mains_circuit_id": "mains",
                        "appliance_id": "dishwasher",
                        "label": "Dishwasher",
                        "start": "2026-06-02T10:00:00+00:00",
                        "end": "2026-06-02T10:30:00+00:00",
                        "source": "manual",
                        "confidence": 1.0,
                        "ground_truth_entity_id": "sensor.dishwasher_power",
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-dishwasher",
                        "assignment_id": "assignment-dishwasher",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                        "confidence": 0.78,
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": [],
                        "session_ids": ["session-dishwasher"],
                        "label_interval_ids": ["label-dishwasher"],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": [],
                        "lifecycle_state": "learning",
                        "confidence": 0.8,
                    }
                ]
            },
        ),
        now_fn=lambda: now["value"],
    )

    unmatched = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert unmatched["lifecycle_state"] == "needs_validation"
    assert unmatched["validation_true_positive_count"] == 0
    assert unmatched["validation_false_positive_count"] == 0
    assert unmatched["validation_false_negative_count"] == 1

    now["value"] = datetime(2026, 6, 2, 15, 5, tzinfo=UTC)
    await coordinator.async_label_nilm_interval(
        "mains",
        interval_id="label-dishwasher",
        label="Dishwasher",
        start="2026-06-02T12:05:00+00:00",
        end="2026-06-02T12:50:00+00:00",
        appliance_id="dishwasher",
        ground_truth_entity_id="sensor.dishwasher_power",
    )

    validated = await coordinator.async_validate_nilm_assignment_history(
        "mains",
        "assignment-dishwasher",
    )

    assert validated["confirmed_session_ids"] == ["session-dishwasher"]
    assert validated["matched_ground_truth_count"] == 1
    assert validated["missed_ground_truth_count"] == 0
    assert validated["false_negative_rate"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_nilm_assignment_rename_and_profile_update() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = {"value": datetime(2026, 6, 2, 15, 0, tzinfo=UTC)}
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["fingerprint_1"],
                        "session_ids": ["session_1"],
                        "label_interval_ids": [],
                        "lifecycle_state": "validated",
                        "confidence": 0.85,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now["value"],
    )

    renamed = await coordinator.async_rename_nilm_appliance(
        "mains",
        "assignment-dishwasher",
        label="Kitchen Dishwasher",
    )
    now["value"] = datetime(2026, 6, 2, 15, 5, tzinfo=UTC)
    updated = await coordinator.async_change_nilm_appliance_profile(
        "mains",
        "assignment-dishwasher",
        appliance_profile="dishwasher_heated_dry",
    )

    assert renamed["display_name"] == "Kitchen Dishwasher"
    assert renamed["appliance_id"] == "dishwasher"
    assert updated["display_name"] == "Kitchen Dishwasher"
    assert updated["appliance_profile"] == "dishwasher_heated_dry"
    assert updated["updated_at"] == "2026-06-02T15:05:00+00:00"


@pytest.mark.asyncio
async def test_nilm_assignment_merge_moves_references_to_target() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import NilmEdge

    now = datetime(2026, 6, 2, 16, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "source-sig",
                        "assignment_id": "assignment-source",
                    }
                ]
            },
            nilm_label_intervals_by_circuit={
                "mains": [
                    {
                        "interval_id": "label-source",
                        "assignment_id": "assignment-source",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-source",
                        "appliance_id": "dishwasher_old",
                        "display_name": "Dishwasher old",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["source-fingerprint"],
                        "session_ids": ["source-session"],
                        "label_interval_ids": ["label-source"],
                        "confirmed_session_ids": ["source-session"],
                        "rejected_session_ids": [],
                        "lifecycle_state": "validated",
                        "confidence": 0.72,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": False,
                        "publish_entities": False,
                    },
                    {
                        "assignment_id": "assignment-target",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["target-fingerprint"],
                        "session_ids": ["target-session"],
                        "label_interval_ids": [],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": ["target-session"],
                        "lifecycle_state": "published",
                        "confidence": 0.9,
                        "created_at": "2026-06-02T13:00:00+00:00",
                        "updated_at": "2026-06-02T13:00:00+00:00",
                        "created_device": True,
                        "publish_entities": True,
                    },
                ]
            },
        ),
        now_fn=lambda: now,
    )
    coordinator._nilm_unmatched_edges["mains"] = [
        NilmEdge(now, 650.0, 0.0, 650.0, 0.0, "on")
    ]

    merged = await coordinator.async_merge_nilm_assignments(
        "mains",
        "assignment-source",
        "assignment-target",
    )

    assignments = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"]
    assert [assignment["assignment_id"] for assignment in assignments] == [
        "assignment-target"
    ]
    assert merged["signature_fingerprints"] == [
        "target-fingerprint",
        "source-fingerprint",
    ]
    assert merged["session_ids"] == ["target-session", "source-session"]
    assert merged["label_interval_ids"] == ["label-source"]
    assert merged["confirmed_session_ids"] == ["source-session"]
    assert merged["rejected_session_ids"] == ["target-session"]
    assert "confidence" not in merged
    assert merged["lifecycle_state"] == "published"
    assert merged["publish_entities"] is True
    assert merged["updated_at"] == "2026-06-02T16:00:00+00:00"
    assert coordinator.store_data.nilm_signatures["mains"][0]["assignment_id"] == (
        "assignment-target"
    )
    assert (
        coordinator.store_data.nilm_label_intervals_by_circuit["mains"][0][
            "assignment_id"
        ]
        == "assignment-target"
    )
    assert (
        coordinator.store_data.nilm_session_history_by_circuit["mains"][0][
            "assignment_id"
        ]
        == "assignment-target"
    )


@pytest.mark.asyncio
async def test_nilm_assignment_merge_preserves_target_validation_decision() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 16, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-source",
                        "appliance_id": "dishwasher_old",
                        "display_name": "Dishwasher old",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": [],
                        "session_ids": ["shared-session"],
                        "label_interval_ids": [],
                        "confirmed_session_ids": [],
                        "rejected_session_ids": ["shared-session"],
                        "lifecycle_state": "validated",
                        "confidence": 0.72,
                    },
                    {
                        "assignment_id": "assignment-target",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": [],
                        "session_ids": ["shared-session"],
                        "label_interval_ids": [],
                        "confirmed_session_ids": ["shared-session"],
                        "rejected_session_ids": [],
                        "lifecycle_state": "published",
                        "confidence": 0.9,
                    },
                ]
            },
        ),
        now_fn=lambda: now,
    )

    merged = await coordinator.async_merge_nilm_assignments(
        "mains",
        "assignment-source",
        "assignment-target",
    )

    assert merged["confirmed_session_ids"] == ["shared-session"]
    assert merged["rejected_session_ids"] == []
    assert merged["confirmed_sessions"] == 1
    assert merged["rejected_sessions"] == 0
    assert merged["false_positive_rate"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_nilm_assignment_merge_recomputes_duration_bounds() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "source-session",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T13:00:00+00:00",
                    },
                    {
                        "session_id": "target-session",
                        "start": "2026-06-02T14:00:00+00:00",
                        "end": "2026-06-02T14:10:00+00:00",
                    },
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "source",
                        "confirmed_session_ids": ["source-session"],
                    },
                    {
                        "assignment_id": "target",
                        "confirmed_session_ids": ["target-session"],
                        "typical_duration_seconds": 600.0,
                        "min_duration_seconds": 300.0,
                        "max_duration_seconds": 1200.0,
                    },
                ]
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 16, 0, tzinfo=UTC),
    )

    merged = await coordinator.async_merge_nilm_assignments(
        "mains",
        "source",
        "target",
    )

    assert merged["typical_duration_seconds"] == pytest.approx(2100.0)
    assert merged["min_duration_seconds"] == pytest.approx(600.0)
    assert merged["max_duration_seconds"] == pytest.approx(4200.0)


@pytest.mark.asyncio
async def test_nilm_signature_assignment_clears_ignored_state() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature_1",
                        "feedback_fingerprint": "fingerprint_1",
                        "ignored": True,
                        "review_state": "ignored",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-ignored",
                        "appliance_id": "ignored_load",
                        "display_name": "Ignored Load",
                        "appliance_profile": None,
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["fingerprint_1"],
                        "session_ids": [],
                        "label_interval_ids": [],
                        "lifecycle_state": "ignored",
                        "confidence": 0.7,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": False,
                        "publish_entities": False,
                    }
                ]
            },
        ),
    )
    coordinator.ignored_nilm_signatures.add(("mains", "signature_1"))

    assignment = await coordinator.async_assign_nilm_signature(
        "mains",
        "signature_1",
        label="Dishwasher",
        appliance_id="dishwasher",
    )

    signature = coordinator.store_data.nilm_signatures["mains"][0]
    assignments = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"]
    assert "ignored" not in signature
    assert ("mains", "signature_1") not in coordinator.ignored_nilm_signatures
    assert assignment["lifecycle_state"] == "assigned"
    assert [
        item
        for item in assignments
        if "fingerprint_1" in item.get("signature_fingerprints", ())
    ] == [assignment]


@pytest.mark.asyncio
async def test_nilm_signature_merge_tracks_assignment_target() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "source",
                        "feedback_fingerprint": "source-fingerprint",
                    },
                    {
                        "signature_id": "target",
                        "feedback_fingerprint": "target-fingerprint",
                    },
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-source",
                        "appliance_id": "pool_pump",
                        "display_name": "Pool Pump",
                        "appliance_profile": "pool_pump",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["source-fingerprint"],
                        "session_ids": [],
                        "label_interval_ids": [],
                        "lifecycle_state": "assigned",
                        "confidence": 1.0,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": False,
                        "publish_entities": False,
                    },
                    {
                        "assignment_id": "assignment-target",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["target-fingerprint"],
                        "session_ids": [],
                        "label_interval_ids": [],
                        "lifecycle_state": "assigned",
                        "confidence": 1.0,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": False,
                        "publish_entities": False,
                    },
                ]
            },
        ),
    )

    await coordinator.async_merge_nilm_signatures("mains", "source", "target")

    signatures = {
        signature["signature_id"]: signature
        for signature in coordinator.store_data.nilm_signatures["mains"]
    }
    assignments = {
        assignment["assignment_id"]: assignment
        for assignment in coordinator.store_data.nilm_appliance_assignments_by_circuit[
            "mains"
        ]
    }
    source_assignment = assignments["assignment-source"]
    assignment = assignments["assignment-target"]
    assert signatures["source"]["assignment_id"] == "assignment-target"
    assert source_assignment["signature_fingerprints"] == []
    assert assignment["signature_fingerprints"] == [
        "target-fingerprint",
        "source-fingerprint",
    ]


@pytest.mark.asyncio
async def test_nilm_assignment_publish_unpublish_and_retire_lifecycle() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    class FakeConfigEntries:
        def __init__(self) -> None:
            self.reloaded: list[str] = []

        async def async_reload(self, entry_id: str) -> None:
            self.reloaded.append(entry_id)

    entry = _ConfigEntry(entry_id="entry-1", data={}, options={})
    hass = SimpleNamespace(data={}, config_entries=FakeConfigEntries())
    coordinator = EnergyAnalyzerCoordinator(
        hass,
        entry_id=entry.entry_id,
        config_entry=entry,
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["signature_1"],
                        **_nilm_publication_ready_fields(),
                        "label_interval_ids": [],
                        "lifecycle_state": "validated",
                        "confidence": 0.92,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": False,
                        "publish_entities": False,
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": _nilm_publication_ready_sessions("assignment-dishwasher")
            },
        ),
        now_fn=lambda: datetime(2026, 6, 2, 14, 0, tzinfo=UTC),
    )

    published = await coordinator.async_publish_nilm_appliance_assignment(
        "mains",
        "assignment-dishwasher",
    )

    assert published["publish_entities"] is True
    assert published["created_device"] is True
    assert published["lifecycle_state"] == "published"
    assert published["updated_at"] == "2026-06-02T14:00:00+00:00"
    assert hass.config_entries.reloaded == ["entry-1"]

    unpublished = await coordinator.async_unpublish_nilm_appliance_assignment(
        "mains",
        "assignment-dishwasher",
    )

    assert unpublished["publish_entities"] is False
    assert unpublished["created_device"] is False
    assert unpublished["lifecycle_state"] == "validated"
    assert hass.config_entries.reloaded == ["entry-1", "entry-1"]

    retired = await coordinator.async_retire_nilm_appliance_assignment(
        "mains",
        "assignment-dishwasher",
    )

    assert retired["publish_entities"] is False
    assert retired["lifecycle_state"] == "retired"
    assert hass.config_entries.reloaded == ["entry-1", "entry-1", "entry-1"]


@pytest.mark.asyncio
async def test_nilm_publish_waits_for_entities_added_after_reload() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    class FakeConfigEntries:
        def __init__(self) -> None:
            self.reloaded = 0

        async def async_reload(self, _entry_id: str) -> None:
            self.reloaded += 1

    checks = 0

    def async_all() -> list[SimpleNamespace]:
        nonlocal checks
        checks += 1
        if checks == 1:
            return []
        return [
            SimpleNamespace(
                attributes={"assignment_id": "assignment-dishwasher"},
            )
        ]

    hass = SimpleNamespace(
        data={},
        config_entries=FakeConfigEntries(),
        states=SimpleNamespace(async_all=async_all),
    )
    entry = _ConfigEntry(entry_id="entry-1", data={}, options={})
    coordinator = EnergyAnalyzerCoordinator(
        hass,
        entry_id=entry.entry_id,
        config_entry=entry,
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "lifecycle_state": "validated",
                        "signature_fingerprints": ["dishwasher-signature"],
                        **_nilm_publication_ready_fields(),
                        "confidence": 0.9,
                        "publish_entities": False,
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": _nilm_publication_ready_sessions("assignment-dishwasher")
            },
        ),
    )

    assignment = await coordinator.async_publish_nilm_appliance_assignment(
        "mains",
        "assignment-dishwasher",
    )

    assert assignment["publish_entities"] is True
    assert hass.config_entries.reloaded == 1
    assert checks >= 2


@pytest.mark.asyncio
async def test_nilm_publish_rolls_back_without_home_assistant_entities() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    class FakeConfigEntries:
        def __init__(self) -> None:
            self.reloaded = 0

        async def async_reload(self, _entry_id: str) -> None:
            self.reloaded += 1

    hass = SimpleNamespace(
        data={},
        config_entries=FakeConfigEntries(),
        states=SimpleNamespace(async_all=lambda: []),
    )
    entry = _ConfigEntry(entry_id="entry-1", data={}, options={})
    coordinator = EnergyAnalyzerCoordinator(
        hass,
        entry_id=entry.entry_id,
        config_entry=entry,
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "lifecycle_state": "validated",
                        "signature_fingerprints": ["dishwasher-signature"],
                        **_nilm_publication_ready_fields(),
                        "confidence": 0.9,
                        "publish_entities": False,
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": _nilm_publication_ready_sessions("assignment-dishwasher")
            },
        ),
    )

    with pytest.raises(ValueError, match="did not create Home Assistant entities"):
        await coordinator.async_publish_nilm_appliance_assignment(
            "mains",
            "assignment-dishwasher",
        )

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"][
        0
    ]
    assert assignment["publish_entities"] is False
    assert assignment["lifecycle_state"] == "validated"
    assert hass.config_entries.reloaded == 2


def test_nilm_virtual_alert_builders_gate_confidence_and_repeated_evidence() -> None:
    from custom_components.circuitsetup_energy_analyzer import nilm_virtual

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    state = SimpleNamespace(
        assignment_id="assignment-dishwasher",
        display_name="Dishwasher",
        is_running=False,
        estimated_energy_kwh_today=0.45,
        confidence=0.82,
        feedback_evidence_score=0.82,
        confidence_kind="feedback_evidence",
        last_seen=now - timedelta(minutes=5),
        active_session_id=None,
        latest_session_id="session-1",
        model_status="published",
        mains_circuit_id="mains",
    )

    finished_builder = getattr(nilm_virtual, "nilm_virtual_finished_alert", None)
    assert finished_builder is not None
    finished_alert = finished_builder(state, now=now)

    assert finished_alert is not None
    assert finished_alert.feature == "nilm_appliance_finished"
    assert finished_alert.circuit_id == "mains"
    assert finished_alert.value_metric == "nilm_appliance_confidence"
    assert finished_alert.observed_value == pytest.approx(0.82)
    assert finished_alert.baseline_value == pytest.approx(0.8)
    assert "a detected estimated run ended" in finished_alert.message
    assert "completed on/off run" in finished_alert.message
    assert "Feedback evidence score: 82%" in finished_alert.message
    assert finished_alert.features["source_type"] == "nilm_estimate"
    assert finished_alert.features["estimated"] is True
    assert finished_alert.features["confidence"] == pytest.approx(0.82)
    assert finished_alert.features["assignment_id"] == "assignment-dishwasher"
    assert finished_alert.features["notification_key"] == (
        "assignment-dishwasher:session-1"
    )

    low_confidence_state = SimpleNamespace(
        **{**state.__dict__, "confidence": 0.7, "feedback_evidence_score": 0.7}
    )
    assert finished_builder(low_confidence_state, now=now) is None
    nan_confidence_state = SimpleNamespace(
        **{
            **state.__dict__,
            "confidence": float("nan"),
            "feedback_evidence_score": float("nan"),
        }
    )
    assert finished_builder(nan_confidence_state, now=now) is None
    pending_validation_state = SimpleNamespace(
        **{**state.__dict__, "model_status": "needs_validation"}
    )
    assert finished_builder(pending_validation_state, now=now) is None

    running_state = SimpleNamespace(
        **{
            **state.__dict__,
            "is_running": True,
            "confidence": 0.86,
            "feedback_evidence_score": 0.86,
            "last_seen": now - timedelta(minutes=45),
            "active_session_id": "session-open",
            "latest_session_id": "session-open",
            "current_session_duration_seconds": 2700.0,
            "estimated_energy_kwh_today": 1.2,
        }
    )
    runtime_builder = getattr(
        nilm_virtual,
        "nilm_virtual_unusual_runtime_alert",
        None,
    )
    energy_builder = getattr(nilm_virtual, "nilm_virtual_unusual_energy_alert", None)
    assert runtime_builder is not None
    assert energy_builder is not None

    assert (
        runtime_builder(
            running_state,
            {"expected_runtime_minutes": 30, "unusual_runtime_repeated_count": 1},
            now=now,
        )
        is None
    )
    runtime_alert = runtime_builder(
        running_state,
        {"expected_runtime_minutes": 30, "unusual_runtime_repeated_count": 2},
        now=now,
    )

    assert runtime_alert is not None
    assert runtime_alert.feature == "nilm_appliance_unusual_runtime"
    assert runtime_alert.repeated_count == 2
    assert "estimated" in runtime_alert.message.lower()
    assert runtime_alert.features["source_type"] == "nilm_estimate"
    assert runtime_alert.features["confidence"] == pytest.approx(0.86)
    assert runtime_alert.features["primary_target"] == ("nilm:assignment-dishwasher")
    assert runtime_alert.features["source_context"]["mains_circuit_id"] == "mains"
    assert runtime_alert.features["evidence_context"]["session_id"] == "session-open"

    unvalidated_state = SimpleNamespace(
        **{**running_state.__dict__, "model_status": "assigned"}
    )
    assert (
        runtime_builder(
            unvalidated_state,
            {"expected_runtime_minutes": 30, "unusual_runtime_repeated_count": 2},
            now=now,
        )
        is None
    )

    energy_alert = energy_builder(
        state,
        {"expected_daily_energy_kwh": 0.3, "unusual_energy_repeated_count": 2},
        now=now,
    )

    assert energy_alert is not None
    assert energy_alert.feature == "nilm_appliance_unusual_energy"
    assert energy_alert.repeated_count == 2
    assert "Estimated from aggregate circuit power by NILM" in energy_alert.message
    assert energy_alert.features["source_type"] == "nilm_estimate"
    assert energy_alert.features["confidence"] == pytest.approx(0.82)


def test_nilm_virtual_alerts_use_typed_feedback_evidence_when_available() -> None:
    from custom_components.circuitsetup_energy_analyzer import nilm_virtual

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    state = SimpleNamespace(
        assignment_id="assignment-dishwasher",
        display_name="Dishwasher",
        is_running=False,
        estimated_energy_kwh_today=0.45,
        confidence=0.9,
        feedback_evidence_score=0.6,
        confidence_kind="feedback_evidence",
        last_seen=now - timedelta(minutes=5),
        active_session_id=None,
        latest_session_id="session-1",
        model_status="published",
        mains_circuit_id="mains",
    )

    low_alert = nilm_virtual.nilm_virtual_low_confidence_alert(state, now=now)
    assert low_alert is not None
    assert low_alert.observed_value == pytest.approx(0.6)
    assert "Feedback evidence score: 60%" in low_alert.message
    assert low_alert.features["confidence"] == pytest.approx(0.6)
    assert low_alert.features["feedback_evidence_score"] == pytest.approx(0.6)
    assert nilm_virtual.nilm_virtual_finished_alert(state, now=now) is None
    assert (
        nilm_virtual.nilm_virtual_unusual_energy_alert(
            state,
            {"expected_daily_energy_kwh": 0.3, "unusual_energy_repeated_count": 2},
            now=now,
        )
        is None
    )


@pytest.mark.asyncio
async def test_opted_in_nilm_finished_notification_uses_existing_alert_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import NilmEdge

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    sent_notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        sent_notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            appliance_notification_preferences={
                "nilm:assignment-dishwasher": {"finished_running": True},
            },
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "signature_1",
                        "direction": "on",
                        "median_delta_w": 650.0,
                        "median_delta_var": 20.0,
                        "median_delta_va": 650.0,
                        "median_delta_pf": 0.0,
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["signature_1"],
                        "session_ids": [],
                        "label_interval_ids": [],
                        "lifecycle_state": "published",
                        "confidence": 0.91,
                        "feedback_evidence_score": 0.91,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "dishwasher-finished",
                        "assignment_id": "assignment-dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprint": "signature_1",
                        "start": (now - timedelta(minutes=45)).isoformat(),
                        "end": (now - timedelta(minutes=5)).isoformat(),
                        "duration_seconds": 2400.0,
                        "median_power_w": 645.0,
                        "estimated_energy_kwh": 0.43,
                        "pairing_confidence": 0.91,
                        "ambiguous": False,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )
    coordinator.state.learning_by_circuit["mains"] = False
    coordinator._nilm_unmatched_edges["mains"] = [
        NilmEdge(
            timestamp=now - timedelta(minutes=45),
            delta_w=650.0,
            delta_var=20.0,
            delta_va=650.0,
            delta_pf=0.0,
            direction="on",
        ),
        NilmEdge(
            timestamp=now - timedelta(minutes=5),
            delta_w=-640.0,
            delta_var=-18.0,
            delta_va=-640.0,
            delta_pf=0.0,
            direction="off",
        ),
    ]

    notify_virtual = getattr(coordinator, "_notify_nilm_virtual_appliances", None)
    assert notify_virtual is not None
    active_alerts = await notify_virtual(now)

    assert sent_notifications
    assert active_alerts == sent_notifications
    assert sent_notifications[0].feature == "nilm_appliance_finished"
    assert "a detected estimated run ended" in sent_notifications[0].message
    assert "completed on/off run" in sent_notifications[0].message
    assert coordinator.store_data.alerts[-1] == sent_notifications[0]

    active_alerts = await notify_virtual(now)

    assert len(sent_notifications) == 1
    assert active_alerts
    assert active_alerts[0].feature == "nilm_appliance_finished"


@pytest.mark.asyncio
async def test_nilm_virtual_low_confidence_notification_prompts_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    sent_notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        sent_notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "lifecycle_state": "needs_validation",
                        "confidence": 0.72,
                        "feedback_evidence_score": 0.72,
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    coordinator.state.learning_by_circuit["mains"] = False
    notify_virtual = getattr(coordinator, "_notify_nilm_virtual_appliances", None)
    assert notify_virtual is not None
    active_alerts = await notify_virtual(now)

    assert sent_notifications
    assert active_alerts == sent_notifications
    assert sent_notifications[0].feature == "nilm_low_confidence_change"
    assert "needs validation" in sent_notifications[0].message
    assert (
        "Estimated from aggregate circuit power by NILM"
        in sent_notifications[0].message
    )
    assert sent_notifications[0].features["notification_key"] == (
        "assignment-dishwasher:low_confidence"
    )

    active_alerts = await notify_virtual(now)

    assert len(sent_notifications) == 1
    assert active_alerts
    assert active_alerts[0].feature == "nilm_low_confidence_change"


@pytest.mark.asyncio
async def test_suppressed_nilm_alert_is_stored_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    sent_notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        sent_notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "lifecycle_state": "needs_validation",
                        "confidence": 0.5,
                        "feedback_evidence_score": 0.5,
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    coordinator.state.learning_by_circuit["mains"] = False
    await coordinator._notify_nilm_virtual_appliances(now)
    await coordinator._notify_nilm_virtual_appliances(now)

    assert len(coordinator.store_data.alerts) == 1
    assert coordinator.notification_controller.notified_alert_ids == set()

    coordinator.store_data.appliance_notification_preferences[
        "nilm:assignment-dishwasher"
    ] = {"minimum_confidence": 0.4}
    await coordinator._notify_nilm_virtual_appliances(now)

    assert len(coordinator.store_data.alerts) == 1
    assert len(sent_notifications) == 1


@pytest.mark.asyncio
async def test_nilm_virtual_needs_validation_notification_uses_review_category(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    sent_notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        sent_notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_id="entry-1",
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "lifecycle_state": "needs_validation",
                        "confidence": 0.91,
                        "feedback_evidence_score": 0.91,
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    coordinator.state.learning_by_circuit["mains"] = False
    active_alerts = await coordinator._notify_nilm_virtual_appliances(now)

    assert sent_notifications
    assert active_alerts == sent_notifications
    assert sent_notifications[0].feature == "nilm_assignment_needs_validation"
    assert sent_notifications[0].features["notification_key"] == (
        "assignment-dishwasher:needs_validation"
    )
    assert sent_notifications[0].features["entry_id"] == "entry-1"


@pytest.mark.asyncio
async def test_nilm_virtual_conflict_notification_uses_model_drift_category(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    sent_notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        sent_notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "lifecycle_state": "conflict",
                        "confidence": 0.91,
                        "feedback_evidence_score": 0.91,
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )

    coordinator.state.learning_by_circuit["mains"] = False
    active_alerts = await coordinator._notify_nilm_virtual_appliances(now)

    assert sent_notifications
    assert active_alerts == sent_notifications
    assert sent_notifications[0].feature == "nilm_model_drift"
    assert sent_notifications[0].features["notification_key"] == (
        "assignment-dishwasher:model_drift"
    )


@pytest.mark.asyncio
async def test_nilm_notification_feedback_adjusts_assignment_confidence() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.notifications import (
        notification_id_for_alert,
    )

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_session_history_by_circuit={
                "mains": [
                    {
                        "session_id": "session-1",
                        "start": "2026-06-02T12:00:00+00:00",
                        "end": "2026-06-02T12:45:00+00:00",
                    }
                ]
            },
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "appliance_profile": "dishwasher",
                        "mains_circuit_id": "mains",
                        "signature_fingerprints": ["signature_1"],
                        "session_ids": [],
                        "label_interval_ids": [],
                        "lifecycle_state": "published",
                        "confidence": 0.9,
                        "created_at": "2026-06-02T12:00:00+00:00",
                        "updated_at": "2026-06-02T12:00:00+00:00",
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="mains",
        severity=Severity.INFO,
        message=(
            "Dishwasher appears finished. Estimated from aggregate circuit power "
            "by NILM. "
            "Confidence: 90%."
        ),
        feature="nilm_appliance_finished",
        features={
            "source": "nilm",
            "assignment_id": "assignment-dishwasher",
            "notification_key": "assignment-dishwasher:session-1",
        },
    )
    alert_id = notification_id_for_alert(alert)
    coordinator.store_data.alerts.append(alert)

    assignments = coordinator.store_data.nilm_appliance_assignments_by_circuit
    async with coordinator.nilm_controller._review_transaction_lock:
        worker_snapshot = deepcopy(assignments["mains"])
        decision = asyncio.create_task(
            coordinator.async_mark_nilm_appliance_wrong(alert_id)
        )
        await asyncio.sleep(0)
        assignments["mains"] = worker_snapshot
    assert await decision is True

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"][
        0
    ]
    assert assignment["feedback_evidence_score"] == pytest.approx(0.0)
    assert assignment["lifecycle_state"] == "needs_validation"
    assert assignment["confirmed_session_ids"] == []
    assert assignment["rejected_session_ids"] == ["session-1"]
    assert assignment["confirmed_sessions"] == 0
    assert assignment["rejected_sessions"] == 1
    assert assignment["false_positive_rate"] == pytest.approx(1.0)

    coordinator.store_data.alerts.append(alert)
    assert await coordinator.async_mark_nilm_appliance_correct(alert_id) is True

    assert assignment["feedback_evidence_score"] == pytest.approx(0.05)
    assert assignment["last_validation"] == "correct"
    assert assignment["confirmed_session_ids"] == ["session-1"]
    assert assignment["rejected_session_ids"] == []
    assert assignment["confirmed_sessions"] == 1
    assert assignment["rejected_sessions"] == 0
    assert assignment["false_positive_rate"] == pytest.approx(0.0)
    assert assignment["typical_duration_seconds"] == pytest.approx(2700.0)

    coordinator.nilm_controller.apply_alert_feedback(alert, "wrong_appliance", now)

    assert "typical_duration_seconds" not in assignment
    assert "min_duration_seconds" not in assignment
    assert "max_duration_seconds" not in assignment


def test_nilm_controller_applies_alert_feedback_validation() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "lifecycle_state": "published",
                        "confidence": 0.8,
                        "confirmed_session_ids": [],
                        "rejected_session_ids": ["session-1"],
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="mains",
        severity=Severity.INFO,
        message=(
            "Dishwasher appears finished. Estimated from aggregate circuit power "
            "by NILM."
        ),
        feature="nilm_appliance_finished",
        features={
            "source": "nilm",
            "assignment_id": "assignment-dishwasher",
            "notification_key": "assignment-dishwasher:session-1",
        },
    )

    coordinator.nilm_controller.apply_alert_feedback(alert, "correct", now)

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"][
        0
    ]
    assert assignment["feedback_evidence_score"] == pytest.approx(0.05)
    assert assignment["last_validation"] == "correct"
    assert assignment["confirmed_session_ids"] == ["session-1"]
    assert assignment["rejected_session_ids"] == []
    assert assignment["confirmed_sessions"] == 1
    assert assignment["rejected_sessions"] == 0
    assert assignment["false_positive_rate"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_nilm_non_session_notification_feedback_keeps_session_counts_empty() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.notifications import (
        notification_id_for_alert,
    )

    now = datetime(2026, 6, 2, 13, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={
                "mains": [
                    {
                        "assignment_id": "assignment-dishwasher",
                        "appliance_id": "dishwasher",
                        "display_name": "Dishwasher",
                        "mains_circuit_id": "mains",
                        "lifecycle_state": "published",
                        "confidence": 0.9,
                        "created_device": True,
                        "publish_entities": True,
                    }
                ]
            },
        ),
        now_fn=lambda: now,
    )
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="mains",
        severity=Severity.INFO,
        message=(
            "Dishwasher runtime looks unusual. Estimated from aggregate circuit "
            "power by NILM."
        ),
        feature="nilm_appliance_unusual_runtime",
        features={
            "source": "nilm",
            "assignment_id": "assignment-dishwasher",
            "notification_type": "runtime",
            "notification_key": "assignment-dishwasher:runtime:2026-06-02",
        },
    )
    alert_id = notification_id_for_alert(alert)
    coordinator.store_data.alerts.append(alert)

    assert await coordinator.async_mark_nilm_appliance_wrong(alert_id) is True

    assignment = coordinator.store_data.nilm_appliance_assignments_by_circuit["mains"][
        0
    ]
    assert assignment["feedback_evidence_score"] == pytest.approx(0.0)
    assert assignment["confirmed_session_ids"] == []
    assert assignment["rejected_session_ids"] == []
    assert assignment["confirmed_sessions"] == 0
    assert assignment["rejected_sessions"] == 0
    assert assignment["false_positive_rate"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_runtime_data_quality_creates_repairs_issue(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem, dict(kwargs.get("data") or {})))

    monkeypatch.setattr(
        repairs,
        "async_create_data_quality_issue",
        fake_issue,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [{"entity_id": "sensor.missing", "role": "real_power"}],
                }
            ]
        },
    )

    await coordinator.async_process_update()

    assert issues == [
        (
            "fridge",
            "missing_required_sensor",
            {
                "circuit_name": "Fridge",
                "reason": "A configured circuit is missing a required source sensor.",
                "recommended_action": "Review source sensors for Fridge",
                "source_entities": ["sensor.missing"],
            },
        )
    ]


@pytest.mark.asyncio
async def test_stale_source_repair_waits_for_learning_and_names_stale_sensor(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues: list[tuple[str, str, list[str], dict[str, Any]]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        source_entities=(),
        **kwargs,
    ) -> None:
        del hass, severity
        issues.append(
            (
                circuit_id,
                problem,
                list(source_entities),
                dict(kwargs.get("data") or {}),
            )
        )

    monkeypatch.setattr(repairs, "async_create_data_quality_issue", fake_issue)
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    stale_entity = ["sensor.ac2_power"]

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.ac2_power":
                return SimpleNamespace(
                    state="180",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=(
                        now - timedelta(minutes=30)
                        if stale_entity[0] == entity_id
                        else now
                    ),
                )
            if entity_id == "sensor.ac2_current":
                return SimpleNamespace(
                    state="1.5",
                    attributes={"unit_of_measurement": "A"},
                    last_updated=(
                        now - timedelta(minutes=30)
                        if stale_entity[0] == entity_id
                        else now
                    ),
                )
            raise AssertionError(entity_id)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "ac2",
                    "name": "Ac2",
                    "mode": "single_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.ac2_power", "role": "real_power"},
                        {"entity_id": "sensor.ac2_current", "role": "current"},
                    ],
                }
            ]
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()
    assert issues == []

    coordinator.processor_runtime.learning_mature = lambda config, now: True
    coordinator.state.learning_by_circuit["ac2"] = False
    coordinator.state.energy_usage_evidence_by_circuit["ac2"] = {"status": "learning"}
    await coordinator.async_process_update()
    assert issues == []

    coordinator.state.learning_by_circuit["ac2"] = False
    coordinator.state.energy_usage_evidence_by_circuit["ac2"] = {"status": "tracking"}
    await coordinator.async_process_update()

    assert issues == [
        (
            "ac2",
            "stale_source_sensor",
            ["sensor.ac2_power"],
            {
                "circuit_name": "Ac2",
                "reason": (
                    "One or more selected source sensors have not updated recently."
                ),
                "recommended_action": "Fix stale source sensor data for Ac2",
                "source_entities": ["sensor.ac2_power"],
            },
        )
    ]

    issues.clear()
    stale_entity[0] = "sensor.ac2_current"
    coordinator.state.learning_by_circuit["ac2"] = False
    coordinator.state.energy_usage_evidence_by_circuit["ac2"] = {"status": "tracking"}
    await coordinator.async_process_update()

    assert issues[0][2] == ["sensor.ac2_current"]
    assert issues[0][3]["source_entities"] == ["sensor.ac2_current"]


def test_sample_for_config_uses_operating_off_threshold_for_stale_current() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            value, unit, updated = {
                "sensor.dryer_power": ("11", "W", now),
                "sensor.dryer_current": (
                    "0.001",
                    "A",
                    now - timedelta(minutes=30),
                ),
            }[entity_id]
            return SimpleNamespace(
                state=value,
                attributes={"unit_of_measurement": unit},
                last_updated=updated,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "dryer",
                    "name": "Dryer",
                    "mode": "single_phase",
                    "appliance_profile": "dryer",
                    "sensors": [
                        {
                            "entity_id": "sensor.dryer_power",
                            "role": "real_power",
                        },
                        {
                            "entity_id": "sensor.dryer_current",
                            "role": "current",
                        },
                    ],
                }
            ]
        },
        now_fn=lambda: now,
    )
    config = coordinator.circuit_configs[0]
    settings = coordinator.store_data.operating_detection_settings_by_circuit

    settings["dryer"] = {"operating_off_threshold_w": 12.0}
    inactive = coordinator._sample_for_config(config, now)
    settings["dryer"] = {"operating_off_threshold_w": 10.0}
    active = coordinator._sample_for_config(config, now)

    assert "sensor.dryer_current stale" not in inactive.quality_issues
    assert "sensor.dryer_current stale" in active.quality_issues


@pytest.mark.asyncio
async def test_runtime_data_quality_repair_clears_after_reload(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    deleted: list[tuple[str, str]] = []

    async def fake_delete(hass, circuit_id, problem, *, entry_id) -> None:
        del hass
        deleted.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_delete_data_quality_issue",
        fake_delete,
    )
    monkeypatch.setattr(
        repairs,
        "existing_circuit_problem_issues",
        lambda hass, circuit_id, problems, *, entry_id: {
            ("fridge", "missing_required_sensor")
        },
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"}
                    ],
                }
            ]
        },
    )

    await coordinator._sync_data_quality_repairs(
        "fridge",
        SimpleNamespace(quality_issues=(), source_entity_ids=("sensor.fridge_power",)),
    )

    assert ("fridge", "missing_required_sensor") in deleted


@pytest.mark.asyncio
async def test_runtime_negative_load_power_creates_orientation_issue(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    issues = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        source_entities=(),
        **kwargs,
    ) -> None:
        issues.append(
            (
                circuit_id,
                problem,
                tuple(source_entities),
                dict(kwargs.get("data") or {}),
            )
        )

    monkeypatch.setattr(
        repairs,
        "async_create_data_quality_issue",
        fake_issue,
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.fridge_power": "-180",
                "sensor.fridge_current": "1.7",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={
                    "unit_of_measurement": ("A" if "current" in entity_id else "W")
                },
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_current", "role": "current"},
                    ],
                }
            ]
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert issues == [
        (
            "fridge",
            "unexpected_negative_real_power",
            ("sensor.fridge_power",),
            {
                "circuit_name": "Fridge",
                "reason": "A load circuit is reporting sustained negative real power.",
                "recommended_action": (
                    "Check CT direction or power-flow mode for Fridge"
                ),
                "source_entities": ["sensor.fridge_power"],
            },
        )
    ]
    assert (
        "negative_real_power_load"
        in coordinator.state.data_quality_by_circuit["fridge"]
    )
    assert "fridge" not in coordinator.state.last_event_by_circuit
    assert "fridge:real_power" not in coordinator.store_data.baselines


@pytest.mark.asyncio
async def test_runtime_power_only_circuit_derives_energy_without_repair(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.appliance_insights import (
        summary_projection,
    )

    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    now = [datetime(2026, 6, 2, 12, 0, tzinfo=UTC)]
    power = {"state": "180", "updated": now[0]}

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.fridge_power"
            return SimpleNamespace(
                state=power["state"],
                attributes={
                    "unit_of_measurement": "W",
                    "device_class": "power",
                    "state_class": "measurement",
                },
                last_updated=power["updated"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: now[0],
    )

    coordinator.store_data.cost_settings_by_circuit["__global__"] = {
        "default_rate_per_kwh": 0.1,
        "tou_rate_per_kwh": 0.5,
        "tou_start": "12:06",
        "tou_end": "13:00",
    }
    await coordinator.async_process_update()
    first_evidence = coordinator.state.energy_usage_evidence_by_circuit["fridge"]
    assert first_evidence["energy_source"] == "derived_from_power"
    assert "power samples" in first_evidence["status_explanation"]
    first_observation = now[0]
    now[0] += timedelta(minutes=2)
    await coordinator.async_process_update()

    assert coordinator.state.daily_energy_usage_by_circuit["fridge"] == 0.0
    cost_history = coordinator.store_data.cost_by_circuit["fridge"]
    assert cost_history["last_sample_at"] == first_observation.isoformat()

    now[0] += timedelta(minutes=3)
    power["updated"] = now[0]
    await coordinator.async_process_update()

    assert ("fridge", "missing_energy_source") not in issues
    assert coordinator.state.daily_energy_usage_by_circuit["fridge"] == pytest.approx(
        0.015
    )
    assert (
        coordinator.state.energy_usage_evidence_by_circuit["fridge"]["energy_source"]
        == "derived_from_power"
    )
    # Fresh measurements are useful even before a same-time baseline exists.
    meters = {"entry": coordinator}
    today = summary_projection(meters, entry_id="entry", now=now[0])["meters"][0]
    assert today["energy_kwh"] == pytest.approx(0.015)
    assert today["status"] == "learning"
    assert today["normal_energy_kwh"] is None
    assert today["change_percent"] is None
    tomorrow = summary_projection(
        meters, entry_id="entry", now=now[0] + timedelta(days=1)
    )["meters"][0]
    assert tomorrow["energy_kwh"] is None

    last_observation = now[0]
    assert coordinator.state.cost_current_rate_by_circuit["fridge"] == 0.1
    now[0] += timedelta(minutes=1)
    power.update(state="unavailable", updated=now[0])
    await coordinator.async_process_update()
    assert cost_history["last_sample_at"] == last_observation.isoformat()
    assert coordinator.state.cost_current_rate_by_circuit["fridge"] == 0.5

    now[0] += timedelta(minutes=1)
    power.update(state="180", updated=now[0])
    await coordinator.async_process_update()
    assert coordinator.state.daily_energy_usage_by_circuit["fridge"] == pytest.approx(
        0.015
    )
    assert cost_history["last_sample_at"] == now[0].isoformat()


@pytest.mark.asyncio
async def test_setup_health_does_not_create_missing_energy_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    repairs_created: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        del hass, severity
        repairs_created.append((circuit_id, problem, dict(kwargs.get("data") or {})))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Refrigerator",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
    )
    coordinator.state.energy_dashboard_status_by_circuit["fridge"] = (
        "needs_energy_source"
    )

    await coordinator._sync_setup_health_repairs("fridge")

    assert repairs_created == []


@pytest.mark.asyncio
async def test_process_update_missing_source_entities_creates_setup_health_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    repairs_created: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        del hass, severity
        repairs_created.append((circuit_id, problem, dict(kwargs.get("data") or {})))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "garage_freezer",
                    "name": "Garage Freezer",
                    "mode": "single_phase",
                    "appliance_profile": "freezer",
                    "sensors": [],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
    )
    await coordinator.async_process_update()

    assert repairs_created == [
        (
            "garage_freezer",
            "missing_source_entities",
            {
                "circuit_name": "Garage Freezer",
                "reason": "No source sensors are configured for this circuit.",
                "recommended_action": (
                    "Add at least one source sensor to Garage Freezer"
                ),
                "source_entities": [],
            },
        )
    ]


@pytest.mark.asyncio
async def test_runtime_missing_mains_source_creates_setup_health_repair(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
    )
    coordinator.state.balance_status_by_circuit["mains"] = "missing_mains"
    coordinator.state.energy_dashboard_status_by_circuit["mains"] = "ready"

    await coordinator._sync_setup_health_repairs("mains")

    assert ("mains", "missing_mains_source") in issues


@pytest.mark.asyncio
async def test_runtime_missing_electrical_metrics_does_not_create_repair(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
    )
    coordinator.state.metric_consistency_status_by_circuit["hvac"] = "missing_metrics"

    await coordinator._sync_setup_health_repairs("hvac")

    assert ("hvac", "missing_electrical_metrics") not in issues


@pytest.mark.asyncio
async def test_runtime_hvac_thermostat_and_slow_response_create_repairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        del hass, severity
        issues.append((circuit_id, problem, dict(kwargs.get("data") or {})))

    monkeypatch.setattr(repairs, "async_create_circuit_issue", fake_issue)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "heat_pump",
                    "name": "Downstairs Heat Pump",
                    "mode": "dual_phase",
                    "appliance_profile": "heat_pump",
                    "sensors": [
                        {
                            "entity_id": "sensor.heat_pump_power",
                            "role": "real_power",
                        }
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 7, 29, 12, tzinfo=UTC),
    )
    coordinator.state.hvac_thermostat_setup_issues_by_circuit["heat_pump"] = [
        {
            "issue_kind": "missing_required_sensor",
            "circuit_name": "Downstairs Heat Pump",
            "reason": (
                "Downstairs Heat Pump cannot use climate.downstairs because "
                "it is unavailable."
            ),
            "source_entities": ["climate.downstairs"],
        }
    ]
    coordinator.state.hvac_efficiency_by_circuit["heat_pump"] = {
        "finding": "slower",
        "score": 80.0,
    }
    coordinator.state.learning_by_circuit["heat_pump"] = False

    await coordinator._sync_setup_health_repairs("heat_pump")

    assert {problem for _, problem, _ in issues} == {
        "hvac_thermostat_source",
        "hvac_response_slower",
    }
    thermostat_data = next(
        data for _, problem, data in issues if problem == "hvac_thermostat_source"
    )
    assert thermostat_data["circuit_name"] == "Downstairs Heat Pump"
    assert thermostat_data["issue_kind"] == "missing_required_sensor"
    assert "Downstairs Heat Pump" in thermostat_data["reason"]


@pytest.mark.asyncio
async def test_runtime_faster_hvac_response_creates_no_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues: list[tuple[str, str]] = []

    async def fake_issue(hass, circuit_id, problem, **kwargs) -> None:
        del hass, kwargs
        issues.append((circuit_id, problem))

    monkeypatch.setattr(repairs, "async_create_circuit_issue", fake_issue)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "heat_pump",
                    "name": "Downstairs Heat Pump",
                    "mode": "dual_phase",
                    "appliance_profile": "heat_pump",
                    "sensors": [
                        {
                            "entity_id": "sensor.heat_pump_power",
                            "role": "real_power",
                        }
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 7, 29, 12, tzinfo=UTC),
    )
    coordinator.state.hvac_efficiency_by_circuit["heat_pump"] = {
        "finding": "faster",
        "score": 133.3,
    }

    await coordinator._sync_setup_health_repairs("heat_pump")

    assert ("heat_pump", "hvac_response_slower") not in issues


@pytest.mark.asyncio
async def test_runtime_ct_direction_setup_health_issue_creates_repair(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "solar",
                    "name": "Solar",
                    "mode": "single_phase",
                    "appliance_profile": "solar_inverter",
                    "sensors": [
                        {"entity_id": "sensor.solar_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
    )
    coordinator.state.solar_flow_status_by_circuit["solar"] = "inconsistent_export"

    await coordinator._sync_setup_health_repairs("solar")

    assert ("solar", "check_ct_direction") in issues


@pytest.mark.asyncio
async def test_runtime_dual_phase_missing_leg_power_creates_setup_health_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 18, 0, tzinfo=UTC)
    issues: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem, dict(kwargs.get("data") or {})))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.hvac_l2_power":
                return None
            assert entity_id == "sensor.hvac_l1_power"
            return SimpleNamespace(
                state="2400",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {
                            "entity_id": "sensor.hvac_l1_power",
                            "role": "real_power",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.hvac_l2_power",
                            "role": "real_power",
                            "leg": "b",
                        },
                    ],
                }
            ]
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.leg_imbalance_status_by_circuit["hvac"] == (
        "missing_leg_power"
    )
    dual_phase_issue = next(
        data
        for circuit_id, problem, data in issues
        if circuit_id == "hvac" and problem == "dual_phase_missing_leg"
    )
    assert dual_phase_issue == {
        "circuit_name": "HVAC",
        "reason": "One side of this dual-phase circuit is missing real-power data.",
        "recommended_action": "Review leg A and leg B source sensors for HVAC",
        "source_entities": [
            "sensor.hvac_l1_power",
            "sensor.hvac_l2_power",
        ],
    }


@pytest.mark.asyncio
async def test_runtime_without_rain_source_disables_optional_correlation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)
    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.sump_power"
            return SimpleNamespace(
                state="650",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "sump_pump",
                    "name": "Sump Pump",
                    "mode": "single_phase",
                    "appliance_profile": "sump_pump",
                    "sensors": [
                        {"entity_id": "sensor.sump_power", "role": "real_power"}
                    ],
                }
            ],
            CONF_ADVANCED_SETTINGS: {
                "sump_pump": {CONF_RAIN_PUMP_CORRELATION_ENABLED: True}
            },
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert ("sump_pump", "missing_rain_context_source") not in issues
    assert "sump_pump" not in coordinator.state.rain_pump_context_by_circuit


@pytest.mark.asyncio
async def test_runtime_without_water_flow_source_disables_optional_correlation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)
    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.washer_power"
            return SimpleNamespace(
                state="700",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "mode": "single_phase",
                    "appliance_profile": "washer",
                    "sensors": [
                        {"entity_id": "sensor.washer_power", "role": "real_power"}
                    ],
                }
            ],
            CONF_ADVANCED_SETTINGS: {
                "washer": {CONF_WATER_FLOW_CORRELATION_ENABLED: True}
            },
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert ("washer", "missing_water_flow_source") not in issues
    assert "washer" not in coordinator.state.water_flow_context_by_circuit


@pytest.mark.asyncio
async def test_runtime_creates_mains_nilm_config_from_mains_source_entities() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitMode,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        options={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_MAINS_SOURCE_ENTITIES: ["sensor.mains_power"],
        },
    )

    assert len(coordinator.circuit_configs) == 1
    assert coordinator.circuit_configs[0].circuit_id == "mains"
    assert coordinator.circuit_configs[0].mode is CircuitMode.MAINS_NILM
    assert (
        coordinator.circuit_configs[0].appliance_profile is ApplianceProfile.MAINS_NILM
    )
    assert coordinator.circuit_configs[0].power_flow is PowerFlowMode.MAINS_NET


def test_runtime_uses_metadata_for_generic_mains_sensor_names() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    entity_id = "sensor.channel_a"
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda requested: (
                    SimpleNamespace(
                        attributes={
                            "device_class": "voltage",
                            "unit_of_measurement": "V",
                        }
                    )
                    if requested == entity_id
                    else None
                )
            ),
            data={},
        ),
        options={CONF_MAINS_SOURCE_ENTITIES: [entity_id]},
    )

    assert coordinator.circuit_configs[0].sensors[0].role is SensorRole.VOLTAGE


def test_runtime_discovers_metadata_for_filtered_mains_sensor_names() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    entity_id = "sensor.reactive_energy_monitor_channel_1"
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda requested: (
                    SimpleNamespace(
                        attributes={"device_class": "power", "unit_of_measurement": "W"}
                    )
                    if requested == entity_id
                    else None
                )
            ),
            data={},
        ),
        options={CONF_MAINS_SOURCE_ENTITIES: [entity_id]},
    )

    assert coordinator.circuit_configs[0].sensors == (
        SensorRef(entity_id, SensorRole.REAL_POWER),
    )


def test_runtime_drops_saved_mains_role_when_metadata_is_unsupported() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    entity_id = "sensor.channel_1"
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda requested: (
                    SimpleNamespace(
                        attributes={
                            "device_class": "reactive_energy",
                            "unit_of_measurement": "kvarh",
                        }
                    )
                    if requested == entity_id
                    else None
                )
            ),
            data={},
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "mode": "mains_nilm",
                    "sensors": [{"entity_id": entity_id, "role": "real_power"}],
                }
            ],
            CONF_MAINS_SOURCE_ENTITIES: [entity_id],
        },
    )

    assert coordinator.circuit_configs[0].sensors == ()


def test_runtime_keeps_saved_mains_role_when_metadata_is_inconclusive() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    entity_id = "sensor.channel_1"
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda requested: (
                    SimpleNamespace(attributes={}) if requested == entity_id else None
                )
            ),
            data={},
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "mode": "mains_nilm",
                    "sensors": [{"entity_id": entity_id, "role": "real_power"}],
                }
            ],
            CONF_MAINS_SOURCE_ENTITIES: [entity_id],
        },
    )

    assert coordinator.circuit_configs[0].sensors == (
        SensorRef(entity_id, SensorRole.REAL_POWER),
    )


def test_runtime_infers_appliance_profiles_from_named_source_entities() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitMode,
        SensorRole,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_SOURCE_ENTITIES: [
                "sensor.refrigerator_energy",
                "sensor.hvac_l1_energy",
                "sensor.hvac_l2_energy",
                "sensor.hvac_l1_active_power",
                "sensor.hvac_l2_active_power",
                "sensor.hvac_l1_current",
                "sensor.hvac_l2_current",
                "sensor.water_heater_l1_energy",
                "sensor.water_heater_l2_energy",
                "sensor.water_heater_l1_active_power",
                "sensor.water_heater_l2_active_power",
                "sensor.water_heater_l1_current",
                "sensor.water_heater_l2_current",
                "sensor.washer_energy",
                "sensor.washer_active_power",
                "sensor.washer_current",
                "sensor.washer_power_factor",
                "sensor.washer_reactive_power",
                "sensor.washer_apparent_power",
                "sensor.dryer_l1_energy",
                "sensor.dryer_l2_energy",
                "sensor.dryer_l1_active_power",
                "sensor.dryer_l2_active_power",
                "sensor.dryer_l1_current",
                "sensor.dryer_l2_current",
                "sensor.dryer_l1_power_factor",
                "sensor.dryer_l2_power_factor",
                "sensor.dryer_l1_reactive_power",
                "sensor.dryer_l2_reactive_power",
                "sensor.dryer_l1_apparent_power",
                "sensor.dryer_l2_apparent_power",
                "sensor.pool_pump_energy",
                "sensor.basement_lights_energy",
                "sensor.mains_l1_voltage",
                "sensor.mains_l2_voltage",
            ],
            CONF_MAINS_SOURCE_ENTITIES: [
                "sensor.mains_l1_energy",
                "sensor.mains_l2_energy",
                "sensor.mains_l1_voltage",
                "sensor.mains_l2_voltage",
            ],
        },
    )

    by_circuit = {config.circuit_id: config for config in coordinator.circuit_configs}

    assert set(by_circuit) == {
        "mains",
        "refrigerator",
        "hvac",
        "water_heater",
        "washer",
        "dryer",
        "pool_pump",
        "basement_lights",
    }
    assert {sensor.role for sensor in by_circuit["mains"].sensors} == {
        SensorRole.ENERGY,
        SensorRole.VOLTAGE,
    }
    fridge = by_circuit["refrigerator"]
    assert fridge.circuit_id == "refrigerator"
    assert fridge.name == "Refrigerator"
    assert fridge.appliance_profile is ApplianceProfile.REFRIGERATOR
    assert fridge.mode is CircuitMode.SINGLE_PHASE
    assert fridge.sensors[0].role is SensorRole.ENERGY
    assert not any(sensor.role is SensorRole.VOLTAGE for sensor in fridge.sensors)

    hvac = by_circuit["hvac"]
    assert hvac.appliance_profile is ApplianceProfile.HVAC
    assert hvac.mode is CircuitMode.DUAL_PHASE
    assert {(sensor.entity_id, sensor.role, sensor.leg) for sensor in hvac.sensors} >= {
        (
            "sensor.hvac_l1_active_power",
            SensorRole.REAL_POWER,
            "a",
        ),
        (
            "sensor.hvac_l2_active_power",
            SensorRole.REAL_POWER,
            "b",
        ),
    }
    assert not any(sensor.role is SensorRole.VOLTAGE for sensor in hvac.sensors)

    water_heater = by_circuit["water_heater"]
    assert water_heater.appliance_profile is ApplianceProfile.WATER_HEATER
    assert water_heater.mode is CircuitMode.DUAL_PHASE
    assert {
        (sensor.entity_id, sensor.role, sensor.leg) for sensor in water_heater.sensors
    } >= {
        (
            "sensor.water_heater_l1_active_power",
            SensorRole.REAL_POWER,
            "a",
        ),
        (
            "sensor.water_heater_l2_active_power",
            SensorRole.REAL_POWER,
            "b",
        ),
    }
    assert not any(sensor.role is SensorRole.VOLTAGE for sensor in water_heater.sensors)

    washer = by_circuit["washer"]
    assert washer.name == "Washer"
    assert washer.appliance_profile is ApplianceProfile.WASHER
    assert washer.mode is CircuitMode.SINGLE_PHASE
    assert {
        (sensor.entity_id, sensor.role, sensor.leg) for sensor in washer.sensors
    } >= {
        (
            "sensor.washer_active_power",
            SensorRole.REAL_POWER,
            None,
        ),
        (
            "sensor.washer_current",
            SensorRole.CURRENT,
            None,
        ),
        (
            "sensor.washer_power_factor",
            SensorRole.POWER_FACTOR,
            None,
        ),
        (
            "sensor.washer_reactive_power",
            SensorRole.REACTIVE_POWER,
            None,
        ),
        (
            "sensor.washer_apparent_power",
            SensorRole.APPARENT_POWER,
            None,
        ),
    }
    assert not any(sensor.role is SensorRole.VOLTAGE for sensor in washer.sensors)

    dryer = by_circuit["dryer"]
    assert dryer.name == "Dryer"
    assert dryer.appliance_profile is ApplianceProfile.DRYER
    assert dryer.mode is CircuitMode.DUAL_PHASE
    assert {
        (sensor.entity_id, sensor.role, sensor.leg) for sensor in dryer.sensors
    } >= {
        (
            "sensor.dryer_l1_active_power",
            SensorRole.REAL_POWER,
            "a",
        ),
        (
            "sensor.dryer_l2_active_power",
            SensorRole.REAL_POWER,
            "b",
        ),
        (
            "sensor.dryer_l1_current",
            SensorRole.CURRENT,
            "a",
        ),
        (
            "sensor.dryer_l2_current",
            SensorRole.CURRENT,
            "b",
        ),
        (
            "sensor.dryer_l1_reactive_power",
            SensorRole.REACTIVE_POWER,
            "a",
        ),
        (
            "sensor.dryer_l2_apparent_power",
            SensorRole.APPARENT_POWER,
            "b",
        ),
    }
    assert not any(sensor.role is SensorRole.VOLTAGE for sensor in dryer.sensors)

    pool_pump = by_circuit["pool_pump"]
    assert pool_pump.appliance_profile is ApplianceProfile.POOL_PUMP
    assert pool_pump.mode is CircuitMode.SINGLE_PHASE

    lights = by_circuit["basement_lights"]
    assert lights.appliance_profile is ApplianceProfile.MIXED
    assert lights.mode is CircuitMode.MIXED


def test_runtime_merges_new_prefixed_source_sensor_into_existing_config() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import SensorRole

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_SOURCE_ENTITIES: [
                "sensor.car_charger_l1_active_power",
                "sensor.car_charger_l2_active_power",
                "sensor.circuitsetup_energy_analyzer_car_charger_l1_current",
            ],
            CONF_CIRCUITS: [
                {
                    "circuit_id": "car_charger",
                    "name": "Car Charger",
                    "appliance_profile": "ev_charger",
                    "mode": "dual_phase",
                    "sensors": [
                        {
                            "entity_id": "sensor.car_charger_l1_active_power",
                            "role": "real_power",
                            "leg": "a",
                        },
                        {
                            "entity_id": "sensor.car_charger_l2_active_power",
                            "role": "real_power",
                            "leg": "b",
                        },
                    ],
                }
            ],
        },
    )

    assert [config.circuit_id for config in coordinator.circuit_configs] == [
        "car_charger"
    ]
    assert {
        (sensor.entity_id, sensor.role, sensor.leg)
        for sensor in coordinator.circuit_configs[0].sensors
    } == {
        (
            "sensor.car_charger_l1_active_power",
            SensorRole.REAL_POWER,
            "a",
        ),
        (
            "sensor.car_charger_l2_active_power",
            SensorRole.REAL_POWER,
            "b",
        ),
        (
            "sensor.circuitsetup_energy_analyzer_car_charger_l1_current",
            SensorRole.CURRENT,
            "a",
        ),
    }


def test_runtime_keeps_mains_voltage_out_of_vehicle_charger_sources() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitMode,
        SensorRole,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_SOURCE_ENTITIES: [
                "sensor.garage_vehicle_charging_l1_active_power",
                "sensor.garage_vehicle_charging_l2_active_power",
                "sensor.garage_vehicle_charging_l1_current",
                "sensor.garage_vehicle_charging_l2_current",
                "sensor.garage_vehicle_charging_l1_power_factor",
                "sensor.garage_vehicle_charging_l2_power_factor",
                "sensor.panel_mains_l1_voltage",
                "sensor.panel_mains_l2_voltage",
            ],
            CONF_MAINS_SOURCE_ENTITIES: [
                "sensor.panel_mains_l1_voltage",
                "sensor.panel_mains_l2_voltage",
            ],
        },
    )

    config = coordinator.circuit_configs[0]

    assert config.circuit_id == "garage_vehicle_charging"
    assert config.name == "Garage Vehicle Charging"
    assert config.appliance_profile is ApplianceProfile.EV_CHARGER
    assert config.mode is CircuitMode.DUAL_PHASE
    assert {
        (sensor.entity_id, sensor.role, sensor.leg) for sensor in config.sensors
    } >= {
        (
            "sensor.garage_vehicle_charging_l1_active_power",
            SensorRole.REAL_POWER,
            "a",
        ),
        (
            "sensor.garage_vehicle_charging_l2_active_power",
            SensorRole.REAL_POWER,
            "b",
        ),
    }
    assert not any(sensor.role is SensorRole.VOLTAGE for sensor in config.sensors)


def test_runtime_uses_leg_aware_mains_voltage_as_appliance_context() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)
    values = {
        "sensor.pressure_pump_l2_power": ("605", "W"),
        "sensor.car_charger_l1_power": ("1190", "W"),
        "sensor.car_charger_l2_power": ("1210", "W"),
        "sensor.panel_l1_voltage": ("119", "V"),
        "sensor.panel_l2_voltage": ("121", "V"),
    }

    def get_state(entity_id: str):
        value = values.get(entity_id)
        if value is None:
            return None
        state, unit = value
        return SimpleNamespace(
            state=state,
            attributes={"unit_of_measurement": unit},
            last_updated=now,
        )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=get_state), data={}),
        entry_data={
            CONF_SOURCE_ENTITIES: [
                "sensor.pressure_pump_l2_power",
                "sensor.car_charger_l1_power",
                "sensor.car_charger_l2_power",
            ],
            CONF_MAINS_SOURCE_ENTITIES: [
                "sensor.panel_l1_voltage",
                "sensor.panel_l2_voltage",
            ],
        },
        now_fn=lambda: now,
    )

    configs = {config.circuit_id: config for config in coordinator.circuit_configs}
    pump = configs["pressure_pump"]
    ev = configs["car_charger"]
    pump_sample = coordinator._sample_for_config(pump, now)
    ev_sample = coordinator._sample_for_config(ev, now)

    assert pump_sample.voltage == 121.0
    assert pump_sample.source_entity_ids == ("sensor.pressure_pump_l2_power",)
    assert ev_sample.voltage == 120.0
    assert ev_sample.leg_a_voltage == 119.0
    assert ev_sample.leg_b_voltage == 121.0
    assert {sensor.role for sensor in configs["mains"].sensors} == {SensorRole.VOLTAGE}
    assert all(
        SensorRole.VOLTAGE not in {sensor.role for sensor in config.sensors}
        for circuit_id, config in configs.items()
        if circuit_id != "mains"
    )


def test_mains_voltage_change_refreshes_all_appliance_calculations() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_SOURCE_ENTITIES: ["sensor.pump_power"],
            CONF_MAINS_SOURCE_ENTITIES: ["sensor.panel_voltage"],
        },
    )

    selected = coordinator._processing_configs_for_changed_entities(
        ["sensor.panel_voltage"]
    )

    assert {config.circuit_id for config in selected} == {"pump", "mains"}


@pytest.mark.parametrize(
    ("circuit_id", "expected_name", "expected_profile", "expected_mode", "suffixes"),
    [
        (
            "car_charger",
            "Car Charger",
            "EV_CHARGER",
            "DUAL_PHASE",
            ("power_l1", "current_l1", "power_l2", "current_l2"),
        ),
        (
            "hvac",
            "Hvac",
            "HVAC",
            "DUAL_PHASE",
            ("power_l1", "current_l1", "power_l2", "current_l2"),
        ),
        (
            "dryer",
            "Dryer",
            "DRYER",
            "DUAL_PHASE",
            ("power_l1", "current_l1", "power_l2", "current_l2"),
        ),
        (
            "water_heater",
            "Water Heater",
            "WATER_HEATER",
            "DUAL_PHASE",
            ("power_l1", "current_l1", "power_l2", "current_l2"),
        ),
        (
            "refrigerator",
            "Refrigerator",
            "REFRIGERATOR",
            "SINGLE_PHASE",
            ("power_l1", "current_l1"),
        ),
    ],
)
def test_runtime_groups_appliance_sources_with_metric_before_leg(
    circuit_id: str,
    expected_name: str,
    expected_profile: str,
    expected_mode: str,
    suffixes: tuple[str, ...],
) -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitMode,
        SensorRole,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_SOURCE_ENTITIES: [
                f"sensor.{circuit_id}_{suffix}" for suffix in suffixes
            ],
        },
    )

    assert [config.circuit_id for config in coordinator.circuit_configs] == [circuit_id]
    config = coordinator.circuit_configs[0]
    assert config.name == expected_name
    assert config.appliance_profile is getattr(ApplianceProfile, expected_profile)
    assert config.mode is getattr(CircuitMode, expected_mode)
    assert {
        (sensor.entity_id, sensor.role, sensor.leg) for sensor in config.sensors
    } == {
        (
            f"sensor.{circuit_id}_{suffix}",
            (
                SensorRole.CURRENT
                if suffix.startswith("current")
                else SensorRole.REAL_POWER
            ),
            "b" if suffix.endswith("l2") else "a",
        )
        for suffix in suffixes
    }


def test_runtime_infers_recommended_v1_appliance_taxonomy_from_sources() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitMode,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_SOURCE_ENTITIES: [
                "sensor.garage_ac_compressor_l1_active_power",
                "sensor.garage_ac_compressor_l2_active_power",
                "sensor.air_handler_active_power",
                "sensor.air_handler_current",
                "sensor.aux_heat_l1_active_power",
                "sensor.aux_heat_l2_active_power",
                "sensor.well_pump_active_power",
                "sensor.pool_pump_active_power",
                "sensor.sump_pump_active_power",
                "sensor.kitchen_microwave_active_power",
            ],
        },
    )

    by_circuit = {config.circuit_id: config for config in coordinator.circuit_configs}

    assert by_circuit["garage_ac_compressor"].appliance_profile is (
        ApplianceProfile.HVAC_COMPRESSOR
    )
    assert by_circuit["garage_ac_compressor"].mode is CircuitMode.DUAL_PHASE
    assert by_circuit["air_handler"].appliance_profile is ApplianceProfile.HVAC_BLOWER
    assert by_circuit["air_handler"].mode is CircuitMode.SINGLE_PHASE
    assert by_circuit["aux_heat"].appliance_profile is ApplianceProfile.ELECTRIC_HEAT
    assert by_circuit["aux_heat"].mode is CircuitMode.DUAL_PHASE
    assert by_circuit["well_pump"].appliance_profile is ApplianceProfile.WATER_PUMP
    assert by_circuit["pool_pump"].appliance_profile is ApplianceProfile.POOL_PUMP
    assert by_circuit["sump_pump"].appliance_profile is ApplianceProfile.SUMP_PUMP
    assert by_circuit["kitchen_microwave"].appliance_profile is (
        ApplianceProfile.MICROWAVE
    )
    assert by_circuit["kitchen_microwave"].mode is CircuitMode.SINGLE_PHASE


def test_runtime_uses_circuits_saved_from_options_flow_assignments() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitMode,
        SensorRole,
    )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "old_mixed",
                    "name": "Old Mixed",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [
                        {
                            "entity_id": "sensor.old_mixed_power",
                            "role": "real_power",
                        }
                    ],
                }
            ],
        },
        options={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "air_handler",
                    "name": "Air Handler",
                    "mode": "single_phase",
                    "appliance_profile": "hvac_blower",
                    "sensors": [
                        {
                            "entity_id": "sensor.air_handler_active_power",
                            "role": "real_power",
                        },
                        {
                            "entity_id": "sensor.air_handler_current",
                            "role": "current",
                        },
                    ],
                }
            ],
        },
    )

    assert len(coordinator.circuit_configs) == 1
    config = coordinator.circuit_configs[0]
    assert config.circuit_id == "air_handler"
    assert config.appliance_profile is ApplianceProfile.HVAC_BLOWER
    assert config.mode is CircuitMode.SINGLE_PHASE
    assert {(sensor.entity_id, sensor.role) for sensor in config.sensors} == {
        ("sensor.air_handler_active_power", SensorRole.REAL_POWER),
        ("sensor.air_handler_current", SensorRole.CURRENT),
    }


def test_runtime_infers_mains_source_entity_role_from_entity_id() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import SensorRole

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        options={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_MAINS_SOURCE_ENTITIES: [
                "sensor.mains_l1_energy",
                "sensor.mains_l2_power",
            ],
        },
    )

    mains = coordinator.circuit_configs[0]

    assert [sensor.role for sensor in mains.sensors] == [
        SensorRole.ENERGY,
        SensorRole.REAL_POWER,
    ]


def test_runtime_circuit_config_defaults_solar_inverter_to_generation() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.models import ApplianceProfile

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "solar",
                    "name": "Solar inverter",
                    "mode": "single_phase",
                    "appliance_profile": "solar_inverter",
                    "sensors": [
                        {"entity_id": "sensor.solar_power", "role": "real_power"}
                    ],
                },
                {
                    "circuit_id": "battery",
                    "name": "Battery",
                    "mode": "single_phase",
                    "appliance_profile": "mixed",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.battery_power", "role": "real_power"}
                    ],
                },
            ]
        },
    )

    by_id = {config.circuit_id: config for config in coordinator.circuit_configs}

    assert by_id["solar"].appliance_profile is ApplianceProfile.SOLAR_INVERTER
    assert by_id["solar"].power_flow is PowerFlowMode.GENERATION
    assert by_id["battery"].power_flow is PowerFlowMode.MAINS_NET


@pytest.mark.asyncio
async def test_runtime_synthetic_mains_sums_multiple_source_entities() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 0.0, "l2": 0.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": str(holder["l1"]),
                "sensor.mains_l2_power": str(holder["l2"]),
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        options={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_MAINS_SOURCE_ENTITIES: [
                "sensor.mains_l1_power",
                "sensor.mains_l2_power",
            ],
        },
        now_fn=lambda: holder["time"],
    )

    await coordinator.async_process_update()
    holder.update({"l1": 125.0, "l2": 175.0, "time": now + timedelta(seconds=30)})
    await coordinator.async_process_update()
    holder["time"] = now + timedelta(seconds=60)
    await coordinator.async_process_update()

    event = coordinator.state.last_event_by_circuit["mains"]
    assert event.features["startup_power_w"] == 300.0


@pytest.mark.asyncio
async def test_runtime_synthetic_mains_keeps_split_phase_nilm_evidence() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 100.0, "l2": 95.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": holder["l1"],
                "sensor.mains_l2_power": holder["l2"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        options={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_MAINS_SOURCE_ENTITIES: [
                "sensor.mains_l1_power",
                "sensor.mains_l2_power",
            ],
        },
        now_fn=lambda: holder["time"],
    )

    readings = [
        (100.0, 95.0),
        (100.0, 95.0),
        (400.0, 395.0),
        (400.0, 395.0),
        (105.0, 100.0),
        (105.0, 100.0),
        (405.0, 400.0),
        (405.0, 400.0),
        (110.0, 105.0),
        (110.0, 105.0),
        (410.0, 405.0),
        (410.0, 405.0),
    ]
    for index, (l1_w, l2_w) in enumerate(readings, start=1):
        holder["l1"] = l1_w
        holder["l2"] = l2_w
        holder["time"] = now + timedelta(seconds=index * 30)
        await coordinator.async_process_update()

    signature = coordinator.store_data.nilm_signatures["mains"][0]
    assert signature["split_phase_type"] == "balanced_240v"
    assert signature["dominant_leg"] == "balanced"
    assert signature["median_leg_a_delta_w"] == 300.0
    assert signature["median_leg_b_delta_w"] == 300.0
    assert signature["classification"] == "unknown recurring load"


@pytest.mark.asyncio
async def test_runtime_mains_requires_leg_hints_for_split_phase_nilm() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"first": 100.0, "second": 95.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.panel_import_power": holder["first"],
                "sensor.panel_aux_power": holder["second"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        options={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_MAINS_SOURCE_ENTITIES: [
                "sensor.panel_import_power",
                "sensor.panel_aux_power",
            ],
        },
        now_fn=lambda: holder["time"],
    )

    readings = [
        (100.0, 95.0),
        (100.0, 95.0),
        (400.0, 395.0),
        (400.0, 395.0),
        (105.0, 100.0),
        (105.0, 100.0),
        (405.0, 400.0),
        (405.0, 400.0),
        (110.0, 105.0),
        (110.0, 105.0),
        (410.0, 405.0),
        (410.0, 405.0),
    ]
    for index, (first_w, second_w) in enumerate(readings, start=1):
        holder["first"] = first_w
        holder["second"] = second_w
        holder["time"] = now + timedelta(seconds=index * 30)
        await coordinator.async_process_update()

    signature = coordinator.store_data.nilm_signatures["mains"][0]
    assert signature["split_phase_type"] == "unknown"
    assert signature["median_leg_a_delta_w"] is None
    assert signature["median_leg_b_delta_w"] is None
    assert signature["classification"] == "unknown recurring load"


def test_nilm_signature_payloads_do_not_reuse_label_for_changed_topology() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import NilmSignature

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "on-1",
                        "median_delta_w": 600.0,
                        "median_delta_var": 20.0,
                        "split_phase_type": "single_leg_a",
                        "user_label": "Kitchen circuit",
                        "expected": True,
                    }
                ]
            }
        ),
    )

    payloads = coordinator._nilm_signature_payloads(
        "mains",
        [
            NilmSignature(
                signature_id="on-1",
                median_delta_w=600.0,
                median_delta_var=20.0,
                median_delta_va=600.0,
                median_delta_pf=0.0,
                occurrence_count=3,
                confidence=0.6,
                median_leg_a_delta_w=300.0,
                median_leg_b_delta_w=300.0,
                split_phase_type="balanced_240v",
                dominant_leg="balanced",
            )
        ],
    )

    assert "user_label" not in payloads[0]
    assert "expected" not in payloads[0]
    assert payloads[0]["classification"] == "possible 240 V resistive load"


def test_nilm_signature_payloads_reuse_review_by_stable_fingerprint() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import (
        NilmSignature,
        nilm_signature_fingerprint,
    )

    saved_signature = NilmSignature(
        signature_id="on-1",
        median_delta_w=612.0,
        median_delta_var=142.0,
        median_delta_va=628.0,
        median_delta_pf=-0.03,
        occurrence_count=3,
        confidence=0.7,
        median_leg_a_delta_w=610.0,
        median_leg_b_delta_w=15.0,
        leg_balance_ratio=0.95,
        dominant_leg="a",
        split_phase_type="single_leg_a",
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": "on-1",
                        "feedback_fingerprint": nilm_signature_fingerprint(
                            saved_signature
                        ),
                        "median_delta_w": saved_signature.median_delta_w,
                        "median_delta_var": saved_signature.median_delta_var,
                        "median_delta_va": saved_signature.median_delta_va,
                        "median_delta_pf": saved_signature.median_delta_pf,
                        "split_phase_type": saved_signature.split_phase_type,
                        "dominant_leg": saved_signature.dominant_leg,
                        "user_label": "Guest room heater",
                        "expected": True,
                        "review_state": "expected",
                    }
                ]
            }
        ),
    )

    payloads = coordinator._nilm_signature_payloads(
        "mains",
        [
            NilmSignature(
                signature_id="on-2",
                median_delta_w=625.0,
                    median_delta_var=148.0,
                median_delta_va=638.0,
                    median_delta_pf=-0.03,
                occurrence_count=6,
                confidence=0.9,
                median_leg_a_delta_w=625.0,
                median_leg_b_delta_w=18.0,
                leg_balance_ratio=0.94,
                dominant_leg="a",
                split_phase_type="single_leg_a",
            )
        ],
    )

    assert payloads[0]["signature_id"] == "on-2"
    assert payloads[0]["user_label"] == "Guest room heater"
    assert "expected" not in payloads[0]
    assert payloads[0]["review_state"] == "new"


def test_nilm_signature_payloads_remap_merge_target_by_stable_fingerprint() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.nilm import (
        NilmSignature,
        nilm_signature_fingerprint,
    )

    source = NilmSignature("on-1", 600.0, 140.0, 620.0, -0.02, 3, 0.7)
    target = NilmSignature(
        "on-2",
        1800.0,
        80.0,
        1810.0,
        0.0,
        4,
        0.8,
        dominant_leg="balanced",
        split_phase_type="balanced_240v",
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        store_data=FeatureStoreData(
            nilm_signatures={
                "mains": [
                    {
                        "signature_id": source.signature_id,
                        "feedback_fingerprint": nilm_signature_fingerprint(source),
                        "median_delta_w": source.median_delta_w,
                        "median_delta_var": source.median_delta_var,
                        "median_delta_va": source.median_delta_va,
                        "split_phase_type": source.split_phase_type,
                        "review_state": "merged",
                        "merged_into": target.signature_id,
                        "merged_into_fingerprint": nilm_signature_fingerprint(target),
                    },
                    {
                        "signature_id": target.signature_id,
                        "feedback_fingerprint": nilm_signature_fingerprint(target),
                        "median_delta_w": target.median_delta_w,
                        "median_delta_var": target.median_delta_var,
                        "median_delta_va": target.median_delta_va,
                        "split_phase_type": target.split_phase_type,
                        "review_state": "new",
                    },
                ]
            }
        ),
    )

    payloads = coordinator._nilm_signature_payloads(
        "mains",
        [
            NilmSignature("on-4", 610.0, 145.0, 630.0, -0.02, 6, 0.9),
            NilmSignature(
                "on-5",
                1815.0,
                85.0,
                1822.0,
                0.0,
                5,
                0.9,
                dominant_leg="balanced",
                split_phase_type="balanced_240v",
            ),
        ],
    )

    by_id = {payload["signature_id"]: payload for payload in payloads}
    assert by_id["on-4"]["review_state"] == "merged"
    assert by_id["on-4"]["merged_into"] == "on-5"
    assert by_id["on-5"]["review_state"] == "new"


@pytest.mark.asyncio
async def test_runtime_known_load_option_controls_nilm_masking() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    class FakeStates:
        def __init__(self, watts: float, timestamp: datetime) -> None:
            self.watts = watts
            self.time = timestamp

        def get(self, entity_id: str):
            value = self.watts if "mains" in entity_id else max(self.watts - 100, 0)
            return SimpleNamespace(
                state=str(value),
                attributes={"unit_of_measurement": "W"},
                last_updated=self.time,
            )

    async def unmatched_percentage_for(known_load_circuits: list[str]) -> float:
        states = FakeStates(100, now)
        coordinator = EnergyAnalyzerCoordinator(
            SimpleNamespace(states=states, data={}),
            entry_data={
                CONF_ENABLE_EXPERIMENTAL_NILM: True,
                CONF_KNOWN_LOAD_CIRCUITS: known_load_circuits,
                CONF_CIRCUITS: [
                    {
                        "circuit_id": "mains",
                        "name": "Mains",
                        "mode": "mains_nilm",
                        "appliance_profile": "mains_nilm",
                        "sensors": [
                            {
                                "entity_id": "sensor.mains_power",
                                "role": "real_power",
                            }
                        ],
                    },
                    {
                        "circuit_id": "fridge",
                        "name": "Fridge",
                        "mode": "single_phase",
                        "appliance_profile": "refrigerator",
                        "sensors": [
                            {
                                "entity_id": "sensor.fridge_power",
                                "role": "real_power",
                            }
                        ],
                    },
                ],
            },
            options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
            now_fn=lambda: states.time,
        )
        await coordinator.async_process_update()
        states.time = now + timedelta(seconds=30)
        states.watts = 420
        await coordinator.async_process_update()
        states.time = now + timedelta(seconds=60)
        await coordinator.async_process_update()
        return coordinator.state.nilm_unmatched_load_percentage_by_circuit["mains"]

    assert await unmatched_percentage_for(["fridge"]) == 0.0
    assert await unmatched_percentage_for(["hvac"]) == 100.0

    async def run_primary_mixed_sequence(
        known_load_circuits: list[str],
    ) -> dict[str, Any]:
        states = FakeStates(100, now)
        coordinator = EnergyAnalyzerCoordinator(
            SimpleNamespace(states=states, data={}),
            entry_data={
                CONF_ENABLE_EXPERIMENTAL_NILM: True,
                CONF_KNOWN_LOAD_CIRCUITS: known_load_circuits,
                CONF_CIRCUITS: [
                    {
                        "circuit_id": "hvac_1",
                        "name": "HVAC 1",
                        "mode": "mixed",
                        "appliance_profile": "hvac_blower",
                        CONF_NILM_DETECTION_ENABLED: True,
                        "sensors": [
                            {
                                "entity_id": "sensor.mains_power",
                                "role": "real_power",
                            }
                        ],
                    },
                    {
                        "circuit_id": "fridge",
                        "name": "Fridge",
                        "mode": "single_phase",
                        "appliance_profile": "refrigerator",
                        "sensors": [
                            {
                                "entity_id": "sensor.fridge_power",
                                "role": "real_power",
                            }
                        ],
                    },
                ],
            },
            options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
            now_fn=lambda: states.time,
        )
        for seconds, watts in (
            (0, 100),
            (30, 420),
            (60, 420),
            (120, 100),
            (150, 100),
            (180, 420),
            (210, 420),
            (270, 100),
            (300, 100),
            (330, 420),
            (360, 420),
            (420, 100),
        ):
            states.time = now + timedelta(seconds=seconds)
            states.watts = watts
            await coordinator.async_process_update()
        return {
            "unmatched_edges": [
                (edge.timestamp.isoformat(), edge.delta_w, edge.direction)
                for edge in coordinator._nilm_unmatched_edges["hvac_1"]
            ],
            "signatures": coordinator.store_data.nilm_signatures.get("hvac_1", []),
            "sessions": coordinator.store_data.nilm_session_history_by_circuit.get(
                "hvac_1", []
            ),
            "reconciliation": coordinator.state.nilm_reconciliation_by_circuit.get(
                "hvac_1", {}
            ),
            "component_energy": coordinator.state.nilm_component_runtime_by_circuit.get(
                "hvac_1", {}
            ),
        }

    without_known = await run_primary_mixed_sequence([])
    with_known = await run_primary_mixed_sequence(["fridge"])

    assert without_known["unmatched_edges"]
    assert without_known["signatures"]
    assert without_known["signatures"][0]["confidence"] > 0.0
    assert with_known["unmatched_edges"] == without_known["unmatched_edges"]
    assert with_known["signatures"] == without_known["signatures"]
    assert with_known["sessions"] == without_known["sessions"]
    assert with_known["reconciliation"] == without_known["reconciliation"]
    assert with_known["component_energy"] == without_known["component_energy"]


@pytest.mark.asyncio
async def test_runtime_records_known_load_split_phase_topology_evidence() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 100.0, "l2": 100.0, "fridge": 0.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": holder["l1"],
                "sensor.mains_l2_power": holder["l2"],
                "sensor.fridge_power": holder["fridge"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_l1_power", "role": "real_power"},
                        {"entity_id": "sensor.mains_l2_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                },
            ],
        },
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        now_fn=lambda: holder["time"],
    )

    await coordinator.async_process_update()
    holder.update({"l1": 400.0, "fridge": 300.0, "time": now + timedelta(seconds=30)})
    await coordinator.async_process_update()
    holder["time"] = now + timedelta(seconds=60)
    await coordinator.async_process_update()

    assert coordinator.state.nilm_topology_status_by_circuit["fridge"] == "consistent"
    assert coordinator.state.nilm_topology_evidence_by_circuit["fridge"] == {
        "status": "consistent",
        "matched_mains_circuit_id": "mains",
        "event_type": "start",
        "configured_mode": "single_phase",
        "configured_leg": None,
        "expected_split_phase_types": ["single_leg_a", "single_leg_b"],
        "expected_dominant_legs": ["a", "b"],
        "observed_split_phase_type": "single_leg_a",
        "observed_dominant_leg": "a",
        "observed_leg": "a",
        "suggested_leg": "a",
        "observed_leg_a_delta_w": 300.0,
        "observed_leg_b_delta_w": 0.0,
        "observed_leg_balance_ratio": 2.0,
        "matched_delta_w": 300.0,
        "known_event_power_w": 300.0,
        "source_aggregate_delta_w": 300.0,
        "explained_delta_w": 300.0,
        "residual_delta_w": 0.0,
        "residual_emitted": False,
        "residual_edge_id": None,
        "match_time_offset_seconds": 0.0,
        "magnitude_score": 1.0,
        "time_score": 1.0,
        "topology_score": 1.0,
        "selection_method": "global_assignment",
        "known_power_source": "transition_delta_w",
        "match_confidence": 1.0,
        "selection_status": "matched",
        "known_selected_power_source": "transition_delta_w",
        "known_transition_delta_w": 300.0,
        "known_transition_spread_w": 0.0,
        "pre_topology_power_match_confidence": 1.0,
        "synchronized_time_distance_seconds": 0.0,
        "synchronized_time_offset_seconds": 0.0,
        "transition_timing_uncertainty_s": 30.0,
    }


@pytest.mark.asyncio
async def test_runtime_detects_known_load_configured_leg_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 100.0, "l2": 100.0, "fridge": 0.0, "time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": holder["l1"],
                "sensor.mains_l2_power": holder["l2"],
                "sensor.fridge_power": holder["fridge"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_l1_power", "role": "real_power"},
                        {"entity_id": "sensor.mains_l2_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                            "leg": "b",
                        },
                    ],
                },
            ],
        },
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        store_data=FeatureStoreData(
            events=_completed_learning_events("fridge", now),
            baselines=_learned_real_power_baselines("fridge", 300.0),
            energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
        ),
        now_fn=lambda: holder["time"],
    )

    readings = [
        (0, 100.0, 100.0, 0.0),
        (30, 400.0, 100.0, 300.0),
        (60, 400.0, 100.0, 300.0),
        (120, 100.0, 100.0, 0.0),
        (180, 100.0, 100.0, 0.0),
        (240, 410.0, 100.0, 310.0),
        (270, 410.0, 100.0, 310.0),
        (330, 100.0, 100.0, 0.0),
        (390, 100.0, 100.0, 0.0),
        (450, 420.0, 100.0, 320.0),
        (480, 420.0, 100.0, 320.0),
    ]
    for seconds, l1_w, l2_w, fridge_w in readings:
        holder.update(
            {
                "l1": l1_w,
                "l2": l2_w,
                "fridge": fridge_w,
                "time": now + timedelta(seconds=seconds),
            }
        )
        await coordinator.async_process_update()

    assert coordinator.state.nilm_topology_status_by_circuit["fridge"] == (
        "leg_mismatch"
    )
    evidence = coordinator.state.nilm_topology_evidence_by_circuit["fridge"]
    assert evidence["configured_leg"] == "b"
    assert evidence["observed_leg"] == "a"
    assert evidence["suggested_leg"] == "a"
    assert evidence["attribution_rejected"] is True
    assert evidence["aggregate_edge_retained"] is True

    leg_alerts = [
        alert for alert in notifications if alert.feature == "nilm_leg_mismatch"
    ]
    assert leg_alerts
    assert "configured on leg b" in leg_alerts[0].message
    assert "rejected a known-load attribution" in leg_alerts[0].message


@pytest.mark.asyncio
async def test_runtime_does_not_suggest_leg_from_mixed_topology_evidence() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 100.0, "l2": 100.0, "fridge": 0.0, "time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": holder["l1"],
                "sensor.mains_l2_power": holder["l2"],
                "sensor.fridge_power": holder["fridge"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_l1_power", "role": "real_power"},
                        {"entity_id": "sensor.mains_l2_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                },
            ],
        },
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        now_fn=lambda: holder["time"],
    )

    await coordinator.async_process_update()
    holder.update(
        {
            "l1": 175.0,
            "l2": 150.0,
            "fridge": 125.0,
            "time": now + timedelta(seconds=30),
        }
    )
    await coordinator.async_process_update()
    holder["time"] = now + timedelta(seconds=60)
    await coordinator.async_process_update()

    evidence = coordinator.state.nilm_topology_evidence_by_circuit["fridge"]
    assert evidence["status"] == "topology_mismatch"
    assert evidence["observed_split_phase_type"] == "imbalanced_240v_or_mixed"
    assert evidence["observed_dominant_leg"] == "a"
    assert evidence["observed_leg"] is None
    assert evidence["suggested_leg"] is None


@pytest.mark.asyncio
async def test_runtime_infers_configured_leg_from_single_phase_entity_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 100.0, "l2": 100.0, "fridge": 0.0, "time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": holder["l1"],
                "sensor.mains_l2_power": holder["l2"],
                "sensor.fridge_l2_power": holder["fridge"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_l1_power", "role": "real_power"},
                        {"entity_id": "sensor.mains_l2_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": ["sensor.fridge_l2_power"],
                },
            ],
        },
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        now_fn=lambda: holder["time"],
    )

    readings = [
        (0, 100.0, 100.0, 0.0),
        (30, 400.0, 100.0, 300.0),
        (60, 400.0, 100.0, 300.0),
        (120, 100.0, 100.0, 0.0),
        (180, 100.0, 100.0, 0.0),
        (240, 410.0, 100.0, 310.0),
        (270, 410.0, 100.0, 310.0),
        (330, 100.0, 100.0, 0.0),
        (390, 100.0, 100.0, 0.0),
        (450, 420.0, 100.0, 320.0),
        (480, 420.0, 100.0, 320.0),
    ]
    for seconds, l1_w, l2_w, fridge_w in readings:
        holder.update(
            {
                "l1": l1_w,
                "l2": l2_w,
                "fridge": fridge_w,
                "time": now + timedelta(seconds=seconds),
            }
        )
        await coordinator.async_process_update()

    evidence = coordinator.state.nilm_topology_evidence_by_circuit["fridge"]
    assert evidence["configured_leg"] == "b"
    assert evidence["observed_leg"] == "a"
    assert coordinator.state.nilm_topology_status_by_circuit["fridge"] == (
        "leg_mismatch"
    )


@pytest.mark.asyncio
async def test_runtime_alerts_on_repeated_known_load_topology_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 100.0, "l2": 100.0, "fridge": 0.0, "time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": holder["l1"],
                "sensor.mains_l2_power": holder["l2"],
                "sensor.fridge_power": holder["fridge"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_l1_power", "role": "real_power"},
                        {"entity_id": "sensor.mains_l2_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                },
            ],
        },
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        store_data=FeatureStoreData(
            events=_completed_learning_events("fridge", now),
            baselines=_learned_real_power_baselines("fridge", 600.0),
            energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
        ),
        now_fn=lambda: holder["time"],
    )

    readings = [
        (0, 100.0, 100.0, 0.0),
        (30, 400.0, 400.0, 600.0),
        (60, 400.0, 400.0, 600.0),
        (120, 100.0, 100.0, 0.0),
        (180, 100.0, 100.0, 0.0),
        (240, 410.0, 410.0, 620.0),
        (270, 410.0, 410.0, 620.0),
        (330, 100.0, 100.0, 0.0),
        (390, 100.0, 100.0, 0.0),
        (450, 420.0, 420.0, 640.0),
        (480, 420.0, 420.0, 640.0),
    ]
    for seconds, l1_w, l2_w, fridge_w in readings:
        holder.update(
            {
                "l1": l1_w,
                "l2": l2_w,
                "fridge": fridge_w,
                "time": now + timedelta(seconds=seconds),
            }
        )
        await coordinator.async_process_update()

    topology_alerts = [
        alert for alert in notifications if alert.feature == "nilm_topology_mismatch"
    ]
    assert topology_alerts
    alert = topology_alerts[0]
    assert alert.feature == "nilm_topology_mismatch"
    assert alert.circuit_id == "fridge"
    assert alert.repeated_count == 3
    assert "configured as single phase" in alert.message
    assert "balanced_240v" in alert.message
    assert coordinator.state.nilm_topology_status_by_circuit["fridge"] == (
        "topology_mismatch"
    )


@pytest.mark.asyncio
async def test_runtime_ignores_low_confidence_known_load_topology_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"l1": 100.0, "l2": 100.0, "fridge": 0.0, "time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_l1_power": holder["l1"],
                "sensor.mains_l2_power": holder["l2"],
                "sensor.fridge_power": holder["fridge"],
            }
            return SimpleNamespace(
                state=str(values[entity_id]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_ENABLE_EXPERIMENTAL_NILM: True,
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_l1_power", "role": "real_power"},
                        {"entity_id": "sensor.mains_l2_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                },
            ],
        },
        options={CONF_ENABLE_EXPERIMENTAL_NILM: True},
        now_fn=lambda: holder["time"],
    )

    readings = [
        (0, 100.0, 100.0, 0.0),
        (30, 400.0, 400.0, 480.0),
        (60, 400.0, 400.0, 480.0),
        (120, 100.0, 100.0, 0.0),
        (180, 100.0, 100.0, 0.0),
        (240, 410.0, 410.0, 496.0),
        (270, 410.0, 410.0, 496.0),
        (330, 100.0, 100.0, 0.0),
        (390, 100.0, 100.0, 0.0),
        (450, 420.0, 420.0, 512.0),
        (480, 420.0, 420.0, 512.0),
    ]
    for seconds, l1_w, l2_w, fridge_w in readings:
        holder.update(
            {
                "l1": l1_w,
                "l2": l2_w,
                "fridge": fridge_w,
                "time": now + timedelta(seconds=seconds),
            }
        )
        await coordinator.async_process_update()

    assert coordinator.state.nilm_topology_status_by_circuit["fridge"] == (
        "topology_mismatch"
    )
    assert coordinator.state.nilm_topology_evidence_by_circuit["fridge"][
        "attribution_rejected"
    ] is True
    topology_alerts = [
        alert for alert in notifications if alert.feature == "nilm_topology_mismatch"
    ]
    assert topology_alerts == []


@pytest.mark.asyncio
async def test_relearn_clears_nilm_topology_state_and_policy() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.alerting import Observation

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Topology mismatch",
        feature="nilm_topology_mismatch",
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda _entity_id: None), data={}),
        store_data=FeatureStoreData(alerts=[alert]),
        now_fn=lambda: now,
    )
    coordinator.state.nilm_topology_status_by_circuit["fridge"] = "topology_mismatch"
    coordinator.state.nilm_topology_evidence_by_circuit["fridge"] = {
        "status": "topology_mismatch"
    }
    cached_policy = (
        coordinator.settings_controller.nilm_topology_alert_policy_for_circuit("fridge")
    )
    cached_policy.observe(
        Observation(
            circuit_id="fridge",
            feature="nilm_topology_mismatch",
            score=1.0,
            baseline_confidence=1.0,
            observed_at=now,
        )
    )

    await coordinator.async_relearn_baseline("fridge")

    assert "fridge" not in coordinator.state.nilm_topology_status_by_circuit
    assert "fridge" not in coordinator.state.nilm_topology_evidence_by_circuit
    assert (
        coordinator.settings_controller.nilm_topology_alert_policy_for_circuit("fridge")
        is not cached_policy
    )


@pytest.mark.asyncio
async def test_runtime_sensitivity_option_changes_alert_thresholds(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    holder = {"time": now, "var": 20, "va": 102}

    class FakeStates:
        def get(self, entity_id: str):
            value, unit = {
                "sensor.fridge_power": ("100", "W"),
                "sensor.fridge_var": (str(holder["var"]), "var"),
                "sensor.fridge_va": (str(holder["va"]), "VA"),
            }[entity_id]
            return SimpleNamespace(
                state=value,
                attributes={"unit_of_measurement": unit},
                last_updated=holder["time"],
            )

    async def alert_count_for_sensitivity(sensitivity: str) -> int:
        notifications: list[AlertEvidence] = []

        async def fake_notification(hass, alert, **kwargs) -> None:
            notifications.append(alert)

        monkeypatch.setattr(
            notifications_module, "async_create_alert_notification", fake_notification
        )
        coordinator = coordinator_module.EnergyAnalyzerCoordinator(
            SimpleNamespace(states=FakeStates(), data={}),
            entry_data={
                CONF_CIRCUITS: [
                    {
                        "circuit_id": "fridge",
                        "name": "Fridge",
                        "mode": "single_phase",
                        "appliance_profile": "refrigerator",
                        "sensors": [
                            {
                                "entity_id": "sensor.fridge_power",
                                "role": "real_power",
                            },
                            {
                                "entity_id": "sensor.fridge_var",
                                "role": "reactive_power",
                            },
                            {
                                "entity_id": "sensor.fridge_va",
                                "role": "apparent_power",
                            },
                        ],
                    }
                ],
            },
            options={CONF_SENSITIVITY: sensitivity},
            store_data=FeatureStoreData(
                events=[
                    CircuitEvent(
                        timestamp=now - timedelta(hours=index + 1),
                        circuit_id="fridge",
                        event_type=EventType.START,
                    )
                    for index in range(20)
                ],
                energy_usage_by_circuit=_completed_energy_learning_history(
                    "fridge", now
                ),
            ),
            now_fn=lambda: holder["time"],
        )
        for index in range(18):
            holder.update(
                time=now + timedelta(seconds=index * 10), var=19 + index % 3, va=102
            )
            await coordinator.async_process_update()
        for _ in range(3):
            holder.update(time=holder["time"] + timedelta(seconds=10), var=22.1, va=109)
            await coordinator.async_process_update()
        return sum(
            alert.feature == "reactive_shift_under_stable_real_power"
            for alert in notifications
        )

    assert await alert_count_for_sensitivity("balanced") == 0
    assert await alert_count_for_sensitivity("sensitive") == 1


@pytest.mark.asyncio
async def test_runtime_power_quality_waits_while_optional_metrics_learn(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.fridge_power": "110",
                "sensor.fridge_var": "20",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={
                    "unit_of_measurement": (
                        "var" if entity_id == "sensor.fridge_var" else "W"
                    )
                },
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_var", "role": "reactive_power"},
                    ],
                }
            ],
        },
        options={CONF_SENSITIVITY: "sensitive"},
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=index + 1),
                    circuit_id="fridge",
                    event_type=EventType.START,
                )
                for index in range(20)
            ],
            baselines={
                "fridge:real_power": BaselineStats(
                    "real_power", 20, 100.0, 5.0, 90.0, 110.0, 1.0
                )
            },
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(seconds=offset * 10)
        daily_events = []
        for day_offset in range(1, 11):
            start = holder["time"] - timedelta(days=day_offset, hours=2)
            daily_events.extend(
                [
                    CircuitEvent(
                        timestamp=start,
                        circuit_id="fridge",
                        event_type=EventType.START,
                    ),
                    CircuitEvent(
                        timestamp=start + timedelta(minutes=20),
                        circuit_id="fridge",
                        event_type=EventType.STOP,
                    ),
                ]
            )
        daily_events.append(
            CircuitEvent(
                timestamp=holder["time"] - timedelta(minutes=45),
                circuit_id="fridge",
                event_type=EventType.START,
            )
        )
        coordinator.store_data.events = daily_events
        await coordinator.async_process_update()

    assert notifications == []
    assert coordinator.state.active_alerts_by_circuit == {}
    assert coordinator.store_data.alerts == []
    assert coordinator.state.learning_by_circuit["fridge"] is False
    pending = [
        values
        for key, values in coordinator._baseline_values.items()
        if key.startswith("fridge:pq1:") and key.endswith(":reactive_power")
    ]
    assert pending == [[20.0, 20.0, 20.0]]
    assert "fridge:reactive_power" not in coordinator.store_data.baselines


@pytest.mark.asyncio
async def test_relearn_baseline_clears_power_quality_runtime_state() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        store_data=FeatureStoreData(
            baselines={
                "fridge:real_power": BaselineStats(
                    "real_power", 20, 100.0, 5.0, 90.0, 110.0, 1.0
                )
            }
        ),
        now_fn=lambda: now,
    )
    coordinator.state.power_quality_score_by_circuit["fridge"] = 4.5
    coordinator.state.power_quality_evidence_by_circuit["fridge"] = "Possible issue"
    coordinator.state.reactive_power_drift_by_circuit["fridge"] = 1.5
    coordinator.state.apparent_power_drift_by_circuit["fridge"] = 1.2
    coordinator.state.power_factor_drift_by_circuit["fridge"] = 0.8

    await coordinator.async_relearn_baseline("fridge")

    assert "fridge" not in coordinator.state.power_quality_score_by_circuit
    assert "fridge" not in coordinator.state.power_quality_evidence_by_circuit
    assert "fridge" not in coordinator.state.reactive_power_drift_by_circuit
    assert "fridge" not in coordinator.state.apparent_power_drift_by_circuit
    assert "fridge" not in coordinator.state.power_factor_drift_by_circuit


@pytest.mark.asyncio
async def test_runtime_no_feature_sample_clears_power_quality_state() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state="unknown",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                }
            ],
        },
        now_fn=lambda: now,
    )
    coordinator.state.learning_by_circuit["fridge"] = False
    coordinator.state.power_quality_score_by_circuit["fridge"] = 4.5
    coordinator.state.power_quality_evidence_by_circuit["fridge"] = "Possible issue"
    coordinator.state.reactive_power_drift_by_circuit["fridge"] = 1.5
    coordinator.state.apparent_power_drift_by_circuit["fridge"] = 1.2
    coordinator.state.power_factor_drift_by_circuit["fridge"] = 0.8

    await coordinator.async_process_update()

    assert coordinator.state.learning_by_circuit["fridge"] is True
    assert "fridge" not in coordinator.state.power_quality_score_by_circuit
    assert "fridge" not in coordinator.state.power_quality_evidence_by_circuit
    assert "fridge" not in coordinator.state.reactive_power_drift_by_circuit
    assert "fridge" not in coordinator.state.apparent_power_drift_by_circuit
    assert "fridge" not in coordinator.state.power_factor_drift_by_circuit


@pytest.mark.asyncio
async def test_runtime_real_power_state_change_does_not_create_alert(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"time": now, "power": 5.869}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            return SimpleNamespace(
                state=str(holder["power"]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                }
            ],
        },
        options={CONF_SENSITIVITY: "sensitive"},
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=index + 1),
                    circuit_id="fridge",
                    event_type=EventType.START,
                )
                for index in range(20)
            ],
            baselines={
                "fridge:real_power": BaselineStats(
                    "real_power", 20, 5.869, 0.1, 5.7, 6.0, 1.0
                )
            },
            energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset, power in enumerate((5.869, 218.612, 5.869)):
        holder["time"] = now + timedelta(minutes=offset)
        holder["power"] = power
        await coordinator.async_process_update()

    assert notifications == []
    assert coordinator.state.active_alerts_by_circuit.get("fridge", []) == []
    assert [alert.feature for alert in coordinator.store_data.alerts] == [
        "learning_completed"
    ]


@pytest.mark.asyncio
async def test_runtime_reactive_drift_uses_ratio_when_raw_baseline_is_zero() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    var = "0"

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.fridge_power": "100",
                "sensor.fridge_var": var,
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={
                    "unit_of_measurement": (
                        "var" if entity_id == "sensor.fridge_var" else "W"
                    )
                },
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_var", "role": "reactive_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=index + 1),
                    circuit_id="fridge",
                    event_type=EventType.START,
                )
                for index in range(20)
            ],
        ),
        now_fn=lambda: now,
    )

    for _ in range(16):
        await coordinator.async_process_update()
        now += timedelta(seconds=10)

    # Simulate an independently learned ratio with a zero raw VAR median.
    for key, stats in coordinator.store_data.baselines.items():
        if stats.feature == "reactive_to_real_ratio":
            coordinator.store_data.baselines[key] = replace(stats, median=0.05)
    var = "20"
    await coordinator.async_process_update()

    assert coordinator.state.reactive_power_drift_by_circuit["fridge"] > 2.0


@pytest.mark.asyncio
async def test_export_diagnostics_includes_power_quality_runtime_state() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    coordinator.state.power_quality_score_by_circuit["fridge"] = 3.5
    coordinator.state.power_quality_evidence_by_circuit["fridge"] = "Possible issue"
    coordinator.state.reactive_power_drift_by_circuit["fridge"] = 1.5
    coordinator.state.apparent_power_drift_by_circuit["fridge"] = 1.2
    coordinator.state.power_factor_drift_by_circuit["fridge"] = 0.8

    await coordinator.async_export_diagnostics("fridge")

    assert coordinator.last_exported_diagnostics["power_quality_score"] == 3.5
    assert (
        coordinator.last_exported_diagnostics["power_quality_evidence"]
        == "Possible issue"
    )
    assert coordinator.last_exported_diagnostics["reactive_power_drift"] == 1.5
    assert coordinator.last_exported_diagnostics["apparent_power_drift"] == 1.2
    assert coordinator.last_exported_diagnostics["power_factor_drift"] == 0.8


@pytest.mark.asyncio
async def test_export_history_csv_stores_retained_history_snapshot() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        now_fn=lambda: datetime(2026, 6, 2, tzinfo=UTC),
        store_data=FeatureStoreData(
            energy_usage_by_circuit={
                "fridge": {"days": [{"date": "2026-06-01", "usage_kwh": 8.5}]}
            },
            demand_by_circuit={
                "fridge": {
                    "daily_peaks": [{"date": "2026-06-01", "peak_demand_w": 3200.0}]
                }
            },
        ),
    )

    await coordinator.async_export_history_csv("fridge")

    assert coordinator.last_exported_history_csv.startswith(
        "circuit_id,timestamp,period_start,period_end,metric,value,unit,source"
    )
    assert "daily_energy_usage" in coordinator.last_exported_history_csv
    assert "peak_demand" in coordinator.last_exported_history_csv


@pytest.mark.asyncio
async def test_runtime_populates_readiness_health_and_checklist_state() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.fridge_power": "120",
                "sensor.fridge_var": "35",
                "sensor.fridge_pf": "0.91",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={
                    "unit_of_measurement": {
                        "sensor.fridge_power": "W",
                        "sensor.fridge_var": "var",
                        "sensor.fridge_pf": None,
                    }[entity_id]
                },
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {
                            "entity_id": "sensor.fridge_var",
                            "role": "reactive_power",
                        },
                        {"entity_id": "sensor.fridge_pf", "role": "power_factor"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(days=1),
                    circuit_id="fridge",
                    event_type=EventType.START,
                )
            ],
            baselines={
                "fridge:real_power": BaselineStats(
                    "real_power",
                    18,
                    100.0,
                    5.0,
                    90.0,
                    110.0,
                    0.8,
                )
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.health_status_by_circuit["fridge"] == "learning"
    assert coordinator.state.health_summary_by_circuit["fridge"] == "Learning"
    readiness = coordinator.state.readiness_by_circuit["fridge"]
    assert readiness["baseline_age_days"] == 1.0
    assert readiness["cycle_count"] == 1
    assert readiness["baseline_confidence"] == 0.8
    assert readiness["required_metric_coverage"] == 1.0
    assert readiness["optional_metric_coverage"] == 1.0
    assert readiness["alert_ready"] is False
    assert readiness["suppression_reason"] == "learning"
    assert (
        coordinator.state.data_quality_checklist_by_circuit["fridge"][
            "required_sensors_present"
        ]
        is True
    )


@pytest.mark.asyncio
async def test_maintenance_mode_pauses_notifications_but_not_data_quality_repairs(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_create_data_quality_issue",
        fake_issue,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [{"entity_id": "sensor.missing", "role": "real_power"}],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
    )

    await coordinator.async_start_maintenance("fridge", note="Changed filter")
    await coordinator.async_process_update()

    assert coordinator.store_data.maintenance_by_circuit["fridge"]["active"] is True
    assert coordinator.store_data.maintenance_by_circuit["fridge"]["note"] == (
        "Changed filter"
    )
    assert "fridge" in coordinator.paused_circuits
    assert coordinator.state.maintenance_by_circuit["fridge"]["active"] is True
    assert issues == [("fridge", "missing_required_sensor")]


@pytest.mark.asyncio
async def test_maintenance_lifecycle_history_survives_relearn() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(get=lambda entity_id: None),
            data={},
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                },
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_start_maintenance(
        "fridge",
        relearn_on_end=True,
    )
    await coordinator.async_end_maintenance("fridge")

    assert [alert.feature for alert in coordinator.store_data.alerts] == [
        "maintenance_completed",
        "relearning_started",
    ]


@pytest.mark.asyncio
async def test_timed_maintenance_expires_before_processing_context_is_built(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    monkeypatch.setattr(
        coordinator_module,
        "async_track_point_in_time",
        lambda hass, callback, point_in_time: lambda: None,
    )
    current_time = [datetime(2026, 7, 28, 12, 0, tzinfo=UTC)]
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ]
        },
        now_fn=lambda: current_time[0],
    )
    await coordinator.async_start_maintenance(
        "fridge",
        duration="01:30:00",
        relearn_on_end=True,
    )
    active_when_context_built: list[bool] = []
    original_build = coordinator.context_builder.build

    def build_context(now):
        active_when_context_built.append(
            coordinator.store_data.maintenance_by_circuit["fridge"]["active"]
        )
        return original_build(now)

    coordinator.context_builder.build = build_context
    current_time[0] = datetime(2026, 7, 28, 13, 30, tzinfo=UTC)

    async with asyncio.timeout(3):
        await coordinator.async_process_update()

    assert active_when_context_built
    assert not any(active_when_context_built)
    assert coordinator.store_data.maintenance_by_circuit["fridge"]["active"] is False
    assert coordinator.store_data.learning_started_at_by_circuit["fridge"] == (
        current_time[0].isoformat()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["startup", "schedule_refresh"])
async def test_timed_maintenance_expires_without_a_source_update(trigger: str) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 7, 28, 14, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ]
        },
        store_data=FeatureStoreData(
            maintenance_by_circuit={
                "fridge": {
                    "active": True,
                    "started_at": (now - timedelta(hours=2)).isoformat(),
                    "expires_at": (now - timedelta(minutes=30)).isoformat(),
                }
            }
        ),
        now_fn=lambda: now,
    )

    if trigger == "startup":
        await coordinator.async_start(())
    else:
        await coordinator.async_refresh_expected_schedules(now)

    assert coordinator.store_data.maintenance_by_circuit["fridge"]["active"] is False
    assert "fridge" not in coordinator.paused_circuits
    await coordinator.async_stop()


@pytest.mark.asyncio
async def test_timed_maintenance_schedules_its_own_expiry(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    tracked: list[tuple[datetime, Any]] = []
    cancelled: list[bool] = []

    def track_point(hass, callback, point_in_time):
        del hass
        tracked.append((point_in_time, callback))
        return lambda: cancelled.append(True)

    monkeypatch.setattr(
        coordinator_module,
        "async_track_point_in_time",
        track_point,
        raising=False,
    )
    current_time = [datetime(2026, 7, 28, 12, 0, tzinfo=UTC)]
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        now_fn=lambda: current_time[0],
    )
    coordinator.async_relearn_baseline = AsyncMock()

    await coordinator.async_start_maintenance(
        "fridge",
        duration="01:30:00",
        relearn_on_end=True,
    )

    expires_at, callback = tracked[-1]
    assert expires_at == datetime(2026, 7, 28, 13, 30, tzinfo=UTC)

    current_time[0] = expires_at
    await callback(expires_at)

    assert coordinator.store_data.maintenance_by_circuit["fridge"]["active"] is False
    assert "fridge" not in coordinator.paused_circuits
    coordinator.async_relearn_baseline.assert_awaited_once_with("fridge")
    assert cancelled == []


def test_per_circuit_sensitivity_override_controls_alert_policy() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        options={CONF_SENSITIVITY: "balanced"},
        store_data=FeatureStoreData(
            sensitivity_by_circuit={"fridge": "sensitive", "hvac": "quiet"}
        ),
    )

    assert (
        coordinator.settings_controller.sensitivity_for_circuit("unknown") == "balanced"
    )
    assert (
        coordinator.alert_policies.alert_policy_for_circuit("fridge").min_repeated == 3
    )
    assert coordinator.alert_policies.alert_policy_for_circuit("hvac").min_repeated == 4


@pytest.mark.asyncio
async def test_contextual_alert_feedback_only_suppresses_matching_context(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        alert_feedback_fingerprint,
    )
    from custom_components.circuitsetup_energy_analyzer.notifications import (
        notification_id_for_alert,
    )

    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )
    hot_context = {
        "comparison_basis": "contextual",
        "baseline_context": "season=summer|temperature_bin=very_hot",
        "baseline_fallback_level": "exact",
    }
    mild_context = {
        "comparison_basis": "contextual",
        "baseline_context": "season=summer|temperature_bin=mild",
        "baseline_fallback_level": "exact",
    }
    expected_alert = AlertEvidence(
        timestamp=datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="Expected hot day use",
        feature="daily_energy_spike",
        features=hot_context,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store_data=FeatureStoreData(alerts=[expected_alert]),
        now_fn=lambda: datetime(2026, 6, 2, 12, 5, tzinfo=UTC),
    )

    coordinator.state.learning_by_circuit["hvac"] = False
    assert (
        await coordinator.async_mark_alert_expected(
            notification_id_for_alert(expected_alert)
        )
        is True
    )
    assert (
        coordinator.store_data.alert_feedback[
            alert_feedback_fingerprint(expected_alert)
        ]["action"]
        == "expected"
    )

    repeated_hot_alert = AlertEvidence(
        timestamp=datetime(2026, 6, 3, 12, 0, tzinfo=UTC),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="Expected hot day use again",
        feature="daily_energy_spike",
        features=hot_context,
    )
    mild_alert = AlertEvidence(
        timestamp=datetime(2026, 6, 4, 12, 0, tzinfo=UTC),
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="Mild day use needs attention",
        feature="daily_energy_spike",
        features=mild_context,
    )

    await coordinator._notify_alert(repeated_hot_alert)
    await coordinator._notify_alert(mild_alert)

    assert notifications == [mild_alert]


@pytest.mark.asyncio
async def test_alert_feedback_methods_store_fingerprint_key() -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        alert_feedback_fingerprint,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.notifications import (
        notification_id_for_alert,
    )

    alert = AlertEvidence(
        timestamp=datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="reactive_power",
        observed_value=42.0,
        baseline_value=20.0,
        change_ratio=1.1,
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store_data=FeatureStoreData(alerts=[alert]),
        now_fn=lambda: datetime(2026, 6, 2, 12, 5, tzinfo=UTC),
    )

    assert (
        await coordinator.async_mark_alert_expected(notification_id_for_alert(alert))
        is True
    )

    fingerprint = alert_feedback_fingerprint(alert)
    feedback = coordinator.store_data.alert_feedback[fingerprint]
    assert feedback["fingerprint"] == fingerprint
    assert feedback["status"] == "expected"
    assert feedback["action"] == "expected"
    assert feedback["alert_id"] == notification_id_for_alert(alert)
    assert feedback["source_alert_id"] == notification_id_for_alert(alert)
    assert feedback["circuit_id"] == "fridge"
    assert feedback["feature"] == "reactive_power"
    assert feedback["evidence_count"] == 1
    assert feedback["expires_at"] == "2026-08-31T12:05:00+00:00"

    unhelpful_alert = AlertEvidence(
        timestamp=datetime(2026, 6, 2, 12, 1, tzinfo=UTC),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="power_factor",
        observed_value=0.62,
        baseline_value=0.95,
        change_ratio=-0.35,
    )
    coordinator.store_data.alerts.append(unhelpful_alert)

    assert (
        await coordinator.async_mark_alert_unhelpful(
            notification_id_for_alert(unhelpful_alert)
        )
        is True
    )

    unhelpful_fingerprint = alert_feedback_fingerprint(unhelpful_alert)
    assert (
        coordinator.store_data.alert_feedback[unhelpful_fingerprint]["action"]
        == "unhelpful"
    )
    assert (
        coordinator.store_data.alert_feedback[unhelpful_fingerprint]["expires_at"]
        == "2026-07-17T12:05:00+00:00"
    )


@pytest.mark.parametrize(
    ("method_name", "feedback_action"),
    [
        ("async_mark_alert_expected", "expected"),
        ("async_mark_alert_unhelpful", "unhelpful"),
    ],
)
@pytest.mark.asyncio
async def test_alert_feedback_methods_store_feedback_and_retire_visible_alert(
    method_name: str,
    feedback_action: str,
) -> None:
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        alert_feedback_fingerprint,
    )
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.notifications import (
        notification_id_for_alert,
    )

    alert = AlertEvidence(
        timestamp=datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="reactive_power",
        observed_value=42.0,
        baseline_value=20.0,
        change_ratio=1.1,
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store_data=FeatureStoreData(alerts=[alert]),
        now_fn=lambda: datetime(2026, 6, 2, 12, 5, tzinfo=UTC),
    )
    coordinator.state.active_alerts_by_circuit = {"fridge": [alert]}
    coordinator.state.anomaly_score_by_circuit = {"fridge": 1.1}

    alert_id = notification_id_for_alert(alert)
    result = await getattr(coordinator, method_name)(alert_id)

    assert result is True
    fingerprint = alert_feedback_fingerprint(alert)
    assert coordinator.store_data.alert_feedback[fingerprint]["action"] == (
        feedback_action
    )
    assert coordinator.store_data.alert_feedback[fingerprint]["alert_id"] == alert_id
    assert [
        notification_id_for_alert(stored_alert)
        for stored_alert in coordinator.store_data.alerts
    ] == []
    assert coordinator.state.active_alerts_by_circuit.get("fridge", []) == []


@pytest.mark.asyncio
async def test_alert_feedback_methods_report_stale_alert_ids() -> None:
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )
    from custom_components.circuitsetup_energy_analyzer.notifications import (
        notification_id_for_alert,
    )

    alert = AlertEvidence(
        timestamp=datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="reactive_power",
    )
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        store_data=FeatureStoreData(alerts=[alert]),
    )

    assert await coordinator.async_mark_alert_expected("missing-alert") is False
    assert await coordinator.async_mark_alert_unhelpful("missing-alert") is False
    assert await coordinator.async_acknowledge_alert("missing-alert") is False

    alert_id = notification_id_for_alert(alert)
    assert await coordinator.async_mark_alert_expected(alert_id) is True
    assert await coordinator.async_acknowledge_alert(alert_id) is False


@pytest.mark.asyncio
async def test_export_diagnostics_includes_ux_state() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(SimpleNamespace())
    coordinator.state.health_status_by_circuit["fridge"] = "possible_issue"
    coordinator.state.health_summary_by_circuit["fridge"] = "Possible issue"
    coordinator.state.readiness_by_circuit["fridge"] = {"alert_ready": True}
    coordinator.state.learning_progress_by_circuit["fridge"] = {"cycle_count": 3}
    coordinator.state.data_quality_checklist_by_circuit["fridge"] = {
        "required_sensors_present": True
    }
    coordinator.state.alert_evidence_by_circuit["fridge"] = {
        "feature": "reactive_power"
    }
    coordinator.state.sensitivity_by_circuit["fridge"] = "quiet"
    coordinator.state.maintenance_by_circuit["fridge"] = {"active": True}
    coordinator.state.nilm_review_by_circuit["fridge"] = [
        {"signature_id": "on-1", "review_state": "new"}
    ]
    coordinator.state.energy_goal_usage_by_circuit["fridge"] = 102.5
    coordinator.state.energy_goal_status_by_circuit["fridge"] = "over_goal"
    coordinator.state.energy_goal_evidence_by_circuit["fridge"] = {
        "status": "over_goal",
        "daily_goal_kwh": 12.0,
    }
    coordinator.state.run_cycle_count_by_circuit["fridge"] = 4
    coordinator.state.run_cycle_runtime_seconds_by_circuit["fridge"] = 3600.0
    coordinator.state.run_cycle_duty_cycle_by_circuit["fridge"] = 12.5
    coordinator.state.run_cycle_status_by_circuit["fridge"] = "idle"
    coordinator.state.run_cycle_evidence_by_circuit["fridge"] = {
        "status": "idle",
        "start_count": 4,
    }

    await coordinator.async_export_diagnostics("fridge")

    assert coordinator.last_exported_diagnostics["health_status"] == "possible_issue"
    assert coordinator.last_exported_diagnostics["health_summary"] == "Possible issue"
    assert coordinator.last_exported_diagnostics["readiness"] == {"alert_ready": True}
    assert coordinator.last_exported_diagnostics["learning_progress"] == {
        "cycle_count": 3
    }
    assert coordinator.last_exported_diagnostics["data_quality_checklist"] == {
        "required_sensors_present": True
    }
    assert coordinator.last_exported_diagnostics["alert_evidence"] == {
        "feature": "reactive_power"
    }
    assert coordinator.last_exported_diagnostics["sensitivity"] == "quiet"
    assert coordinator.last_exported_diagnostics["maintenance"] == {"active": True}
    assert coordinator.last_exported_diagnostics["nilm_review"] == [
        {"signature_id": "on-1", "review_state": "new"}
    ]
    assert coordinator.last_exported_diagnostics["energy_goal_usage_percent"] == 102.5
    assert coordinator.last_exported_diagnostics["energy_goal_status"] == "over_goal"
    assert coordinator.last_exported_diagnostics["energy_goal_evidence"] == {
        "status": "over_goal",
        "daily_goal_kwh": 12.0,
    }
    assert coordinator.last_exported_diagnostics["run_cycle_count"] == 4
    assert coordinator.last_exported_diagnostics["run_cycle_runtime_seconds"] == 3600.0
    assert coordinator.last_exported_diagnostics["run_cycle_duty_cycle_percent"] == 12.5
    assert coordinator.last_exported_diagnostics["run_cycle_status"] == "idle"
    assert coordinator.last_exported_diagnostics["run_cycle_evidence"] == {
        "status": "idle",
        "start_count": 4,
    }


@pytest.mark.asyncio
async def test_export_diagnostics_includes_appliance_detail_story() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "appliance_profile": "refrigerator",
                    "mode": "single_phase",
                    "sensors": [
                        {
                            "entity_id": "sensor.fridge_power",
                            "role": "real_power",
                        },
                        {
                            "entity_id": "sensor.fridge_energy",
                            "role": "energy",
                        },
                    ],
                }
            ]
        },
        store_data=FeatureStoreData(
            baselines={
                "fridge:daily_energy_kwh": BaselineStats(
                    feature="daily_energy_kwh",
                    sample_count=12,
                    median=1.8,
                    mad=0.1,
                    p10=1.5,
                    p90=2.1,
                    confidence=0.86,
                )
            }
        ),
    )
    coordinator.state.latest_real_power_w_by_circuit["fridge"] = 128.4
    coordinator.state.daily_energy_usage_by_circuit["fridge"] = 2.4
    coordinator.state.run_cycle_status_by_circuit["fridge"] = "running"
    coordinator.state.run_cycle_count_by_circuit["fridge"] = 14
    coordinator.state.run_cycle_runtime_seconds_by_circuit["fridge"] = 7200.0
    coordinator.state.health_summary_by_circuit["fridge"] = "Watch"
    coordinator.state.energy_usage_evidence_by_circuit["fridge"] = {"status": "higher"}

    await coordinator.async_export_diagnostics("fridge")

    detail = coordinator.last_exported_diagnostics["appliance_detail"]
    assert detail["display_name"] == "Kitchen Fridge"
    assert detail["source_type"] == "direct_meter"
    assert detail["current_power_w"] == 128.4
    assert detail["daily_energy_kwh"] == 2.4
    assert detail["runtime_today_seconds"] == 7200.0
    assert detail["run_count_today"] == 14
    assert parse_qs(urlsplit(detail["evidence_path"]).query) == {
        "circuit_id": ["fridge"],
        "entry_id": [coordinator.entry_id],
    }
    comparisons = {item["metric_id"]: item for item in detail["today_vs_normal"]}
    assert comparisons["daily_energy_kwh"]["status"] == "learning"
    assert comparisons["daily_energy_kwh"]["normal_low"] is None
    assert comparisons["daily_energy_kwh"]["normal_high"] is None
    assert comparisons["daily_energy_kwh"]["full_period_normal_low"] == 1.5
    assert comparisons["daily_energy_kwh"]["full_period_normal_high"] == 2.1
    assert detail["expectations"]


@pytest.mark.asyncio
async def test_runtime_learns_power_quality_baselines_for_optional_metrics() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"time": now}

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.fridge_power": "500",
                "sensor.fridge_var": "80",
                "sensor.fridge_va": "506",
                "sensor.fridge_pf": "0.98",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={
                    "unit_of_measurement": {
                        "sensor.fridge_power": "W",
                        "sensor.fridge_var": "var",
                        "sensor.fridge_va": "VA",
                        "sensor.fridge_pf": None,
                    }[entity_id]
                },
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_var", "role": "reactive_power"},
                        {"entity_id": "sensor.fridge_va", "role": "apparent_power"},
                        {"entity_id": "sensor.fridge_pf", "role": "power_factor"},
                    ],
                }
            ],
        },
        now_fn=lambda: holder["time"],
    )

    for offset in range(16):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    learned = coordinator.store_data.baselines.values()
    assert {b.feature for b in learned} == {
        "real_power",
        "reactive_power",
        "apparent_power",
        "power_factor",
        "reactive_to_real_ratio",
        "apparent_to_real_ratio",
        "power_factor_deficit",
        "apparent_power_residual",
    }
    assert all(b.sample_count == 15 for b in learned)
    assert coordinator.state.learning_by_circuit["fridge"] is True


@pytest.mark.asyncio
async def test_runtime_notifies_power_quality_relationship_change_after_maturity(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.fridge_power": "510",
                "sensor.fridge_var": "220",
                "sensor.fridge_va": "560",
                "sensor.fridge_pf": "0.91",
            }
            if holder["time"] < now:
                values.update(
                    {
                        "sensor.fridge_power": "500",
                        "sensor.fridge_var": "80",
                        "sensor.fridge_va": "506",
                        "sensor.fridge_pf": "0.98",
                    }
                )
            return SimpleNamespace(
                state=values[entity_id],
                attributes={
                    "unit_of_measurement": {
                        "sensor.fridge_power": "W",
                        "sensor.fridge_var": "var",
                        "sensor.fridge_va": "VA",
                        "sensor.fridge_pf": None,
                    }[entity_id]
                },
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_var", "role": "reactive_power"},
                        {"entity_id": "sensor.fridge_va", "role": "apparent_power"},
                        {"entity_id": "sensor.fridge_pf", "role": "power_factor"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=index + 1),
                    circuit_id="fridge",
                    event_type=EventType.START,
                )
                for index in range(20)
            ],
            energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(-18, 6):
        holder["time"] = now + timedelta(seconds=10 * offset)
        await coordinator.async_process_update()

    [alert] = [
        a
        for a in notifications
        if a.feature == "reactive_shift_under_stable_real_power"
    ]
    assert alert.repeated_count == 3
    assert alert.features["operating_state"] == "running"
    assert alert.features["baseline_power_w"] == 500
    assert alert.features["var_delta"] == 140
    assert "reactive power" in alert.message
    assert "real power stayed" in alert.message
    assert alert.features["relationship_rms"] > 2.0
    assert coordinator.state.power_quality_score_by_circuit["fridge"] > 2.0
    assert coordinator.state.power_quality_evidence_by_circuit["fridge"]

    await coordinator.async_relearn_baseline("fridge")
    assert not any(
        key.startswith("fridge:pq1:") for key in coordinator.store_data.baselines
    )
    assert "fridge" not in coordinator.state.power_quality_evidence_by_circuit


@pytest.fixture
async def quality_meter(monkeypatch):
    from custom_components.circuitsetup_energy_analyzer.coordinator import (
        EnergyAnalyzerCoordinator,
    )

    now = datetime(2026, 6, 2, 12, tzinfo=UTC)
    states = {}
    sent = []

    async def notify(hass, alert, **kwargs):
        if alert.feature in notifications_module.POWER_QUALITY_ALERT_FEATURES:
            sent.append(alert)

    monkeypatch.setattr(notifications_module, "async_create_alert_notification", notify)
    monkeypatch.setattr(
        notifications_module, "async_dismiss_persistent_notification", AsyncMock()
    )
    store = FeatureStoreData(
        events=[
            CircuitEvent(now - timedelta(hours=i), "fridge", EventType.START)
            for i in range(1, 21)
        ],
        energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
    )
    # Keep unrelated monthly peak warnings out of the recovery checks.
    store.demand_by_circuit["fridge"] = {
        "monthly_peak_windows": [
            {
                "timestamp": (now - timedelta(hours=i)).isoformat(),
                "demand_w": 1000,
                "window_minutes": 15,
            }
            for i in range(1, 6)
        ]
    }
    coordinator = EnergyAnalyzerCoordinator(
        SimpleNamespace(states=states, data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.w", "role": "real_power"},
                        {"entity_id": "sensor.var", "role": "reactive_power"},
                    ],
                }
            ]
        },
        store_data=store,
        now_fn=lambda: now,
    )

    async def feed(watts, var, count=1, *, seconds=10):
        nonlocal now
        for _ in range(count):
            now += timedelta(seconds=seconds)
            for key, value in (("w", watts), ("var", var)):
                if value is not None:
                    states[f"sensor.{key}"] = SimpleNamespace(
                        state=str(value),
                        last_updated=now,
                        attributes={"unit_of_measurement": key},
                    )
            await coordinator.async_process_update()
        return [
            a
            for a in coordinator.state.active_alerts_by_circuit.get("fridge", ())
            if a.feature in notifications_module.POWER_QUALITY_ALERT_FEATURES
        ]

    await feed(500, 80, 18)
    return coordinator, feed, sent


async def test_quality_unavailable_driver_interrupts_confirmation(quality_meter):
    _, feed, sent = quality_meter
    await feed(500, 220, 2)
    await feed(None, "unavailable")
    assert not await feed(500, 220)
    assert not sent
    assert await feed(500, 220, 2)


@pytest.mark.parametrize("end", ["silent", "unavailable", "other_load", "normal"])
async def test_quality_recovery_needs_a_normal_measurement(quality_meter, end):
    coordinator, feed, sent = quality_meter
    await feed(500, 220, 3)
    assert len(sent) == 1
    watts, var = {
        "silent": (None, None),
        "unavailable": (500, "unavailable"),
        "other_load": (600, 70),
        "normal": (500, 80),
    }[end]
    assert not await feed(watts, var, seconds=61 if end == "silent" else 10)
    recovered = [
        a for a in coordinator.store_data.alerts if a.feature == "alert_recovered"
    ]
    assert len(recovered) == int(end == "normal")


async def test_quality_feedback_targets_active_range_and_current_value(quality_meter):
    coordinator, feed, _ = quality_meter
    await feed(600, 70, 18)
    [earlier] = await feed(500, 220, 3)
    await feed(500, 80)
    [initial] = await feed(600, 180, 3)
    [active] = await feed(600, 210)
    alert_id = notifications_module.notification_id_for_alert(active)
    assert alert_id == notifications_module.notification_id_for_alert(initial)
    assert alert_id != notifications_module.notification_id_for_alert(earlier)
    assert await coordinator.async_mark_alert_expected(alert_id)
    [feedback] = coordinator.store_data.alert_feedback.values()
    assert feedback["observed_value"] == 210
    assert feedback["baseline_value"] == 70
    assert earlier in coordinator.store_data.alerts
    assert not await feed(600, 210, 3)


async def test_quality_retries_suppressed_delivery_once_after_clear(quality_meter):
    coordinator, feed, sent = quality_meter
    [first] = await feed(500, 220, 3)
    original = notifications_module.notification_id_for_alert(first)
    assert await coordinator.async_mark_alert_expected(original)
    await feed(500, 80)
    await feed(500, 80, seconds=7200)
    await feed(500, 80, 4)
    assert not await feed(500, 220, 4)
    assert len(sent) == 1
    [(key, decision)] = coordinator.store_data.alert_feedback.items()
    assert await coordinator.evidence_actions.async_clear_feedback(
        key, decision["decided_at"]
    )
    [active] = await feed(500, 220, 4)
    assert len(sent) == 2
    current = notifications_module.notification_id_for_alert(active)
    assert current != original
    assert await coordinator.async_acknowledge_alert(current)
    assert not await feed(500, 220, 4)
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_runtime_detects_motor_power_quality_shift_from_watts_amps_pf_and_var(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 4, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.pool_pump_energy": "348.7",
                "sensor.pool_pump_power": "950",
                "sensor.pool_pump_current": "8.5",
                "sensor.pool_pump_var": "580",
                "sensor.pool_pump_pf": "0.86",
            }
            units = {
                "sensor.pool_pump_energy": "kWh",
                "sensor.pool_pump_power": "W",
                "sensor.pool_pump_current": "A",
                "sensor.pool_pump_var": "var",
                "sensor.pool_pump_pf": "",
            }
            if holder["time"] < now:
                values.update(
                    {
                        "sensor.pool_pump_power": "940",
                        "sensor.pool_pump_var": "220",
                        "sensor.pool_pump_pf": "0.97",
                    }
                )
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": units[entity_id]},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "pool_pump",
                    "name": "Pool Pump",
                    "mode": "single_phase",
                    "appliance_profile": "pool_pump",
                    "sensors": [
                        {"entity_id": "sensor.pool_pump_energy", "role": "energy"},
                        {"entity_id": "sensor.pool_pump_power", "role": "real_power"},
                        {"entity_id": "sensor.pool_pump_current", "role": "current"},
                        {
                            "entity_id": "sensor.pool_pump_var",
                            "role": "reactive_power",
                        },
                        {"entity_id": "sensor.pool_pump_pf", "role": "power_factor"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=index + 1),
                    circuit_id="pool_pump",
                    event_type=EventType.START,
                )
                for index in range(20)
            ],
            energy_usage_by_circuit=_completed_energy_learning_history(
                "pool_pump", now, last_energy_kwh=348.0
            ),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(-18, 3):
        holder["time"] = now + timedelta(seconds=10 * offset)
        await coordinator.async_process_update()

    [alert] = [
        a
        for a in notifications
        if a.feature == "reactive_shift_under_stable_real_power"
    ]
    assert alert.repeated_count == 3
    assert "reactive power changed" in alert.message
    assert alert.features["real_power"] < 1.0
    assert alert.features["reactive_power"] > 1.5
    assert alert.features["reactive_to_real_ratio"] > 1.5
    assert alert.features["power_factor"] > 1.5
    assert alert.features["power_factor_deficit"] > 1.5
    assert coordinator.state.power_quality_score_by_circuit["pool_pump"] > 1.5
    assert coordinator.state.power_quality_evidence_by_circuit["pool_pump"]
    assert coordinator.state.reactive_power_drift_by_circuit["pool_pump"] > 1.0
    assert coordinator.state.power_factor_drift_by_circuit["pool_pump"] > 0.1
    assert coordinator.state.apparent_power_drift_by_circuit["pool_pump"] == 0.0
    assert (
        coordinator.state.metric_consistency_status_by_circuit["pool_pump"]
        == "missing_metrics"
    )


@pytest.mark.asyncio
async def test_runtime_mixed_circuit_tracks_power_quality_without_notification(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mixed_power": "510",
                "sensor.mixed_var": "220",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mixed",
                    "name": "Kitchen Mixed",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [
                        {"entity_id": "sensor.mixed_power", "role": "real_power"},
                        {"entity_id": "sensor.mixed_var", "role": "reactive_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=index + 1),
                    circuit_id="mixed",
                    event_type=EventType.START,
                )
                for index in range(20)
            ],
            baselines={
                "mixed:real_power": BaselineStats(
                    "real_power", 20, 500.0, 20.0, 470.0, 530.0, 1.0
                ),
                "mixed:reactive_power": BaselineStats(
                    "reactive_power", 20, 80.0, 10.0, 65.0, 95.0, 1.0
                ),
                "mixed:reactive_to_real_ratio": BaselineStats(
                    "reactive_to_real_ratio", 20, 0.16, 0.02, 0.12, 0.20, 1.0
                ),
            },
        ),
        now_fn=lambda: now,
    )

    for _ in range(3):
        await coordinator.async_process_update()

    assert notifications == []
    assert "mixed" not in coordinator.state.power_quality_score_by_circuit
    assert "mixed" not in coordinator.state.power_quality_evidence_by_circuit
    assert coordinator.state.learning_by_circuit["mixed"] is False


@pytest.mark.asyncio
async def test_runtime_notifies_daily_energy_usage_spike(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)
    holder = {"time": now, "energy_time": now, "energy": 112.6}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.fridge_power":
                return SimpleNamespace(
                    state="100",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=holder["time"],
                )
            assert entity_id == "sensor.fridge_energy"
            return SimpleNamespace(
                state=str(holder["energy"]),
                attributes={"unit_of_measurement": "kWh"},
                last_updated=holder["energy_time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_energy", "role": "energy"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("fridge", now),
            baselines=_learned_real_power_baselines("fridge", 100.0),
            energy_usage_by_circuit={
                "fridge": {
                    "last_energy_kwh": 100.0,
                    "last_sample_at": "2026-06-03T00:00:00+00:00",
                    "days": [
                        {"date": "2026-05-27", "usage_kwh": 6.0, "complete": True},
                        {"date": "2026-05-28", "usage_kwh": 7.0, "complete": True},
                        {"date": "2026-05-29", "usage_kwh": 8.0, "complete": True},
                        {"date": "2026-05-30", "usage_kwh": 7.0, "complete": True},
                        {"date": "2026-05-31", "usage_kwh": 6.0, "complete": True},
                        {"date": "2026-06-01", "usage_kwh": 8.0, "complete": True},
                        {"date": "2026-06-02", "usage_kwh": 8.0, "complete": True},
                    ],
                }
            },
        ),
        now_fn=lambda: holder["time"],
    )

    coordinator.state.learning_by_circuit["mains"] = False
    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        holder["energy_time"] = holder["time"]
        if offset != 1:
            holder["energy"] += 0.1
        await coordinator.async_process_update()
        if offset == 0:
            for _ in range(2):
                holder["time"] += timedelta(seconds=8)
                await coordinator.async_process_update()
            assert notifications == []

    assert notifications
    alert = notifications[0]
    assert alert.feature == "daily_energy_usage_spike"
    assert "used 12.8 kWh today" in alert.message
    assert "25%" in alert.message
    assert alert.observed_value == 12.8
    assert alert.baseline_value == 12.5
    assert alert.features["baseline_total_kwh"] == 50.0
    assert coordinator.state.daily_energy_usage_by_circuit["fridge"] == 12.8
    assert coordinator.state.energy_usage_share_by_circuit["fridge"] == 25.6


@pytest.mark.asyncio
async def test_runtime_marks_energy_usage_waiting_for_delta() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 5, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.hvac_energy"
            return SimpleNamespace(
                state="108.4",
                attributes={"unit_of_measurement": "kWh"},
                last_updated=now,
            )

    hass = SimpleNamespace(states=FakeStates(), data={DOMAIN: {}})
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        hass,
        entry_id="entry-1",
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_energy", "role": "energy"},
                    ],
                }
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    evidence = coordinator.state.energy_usage_evidence_by_circuit["hvac"]
    assert evidence["status"] == "waiting_for_delta"
    assert evidence["status_label"] == "Waiting For Energy Change"
    assert evidence["status_reason"] == "first_cumulative_sample"
    assert "cumulative kWh" in evidence["status_explanation"]
    assert evidence["suggested_next_check"] == (
        "Let the analyzer see the energy sensor increase, or confirm the circuit "
        "has a cumulative kWh source."
    )


@pytest.mark.asyncio
async def test_runtime_persists_energy_usage_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_energy_usage_settings(
        "fridge",
        window_days=14,
        daily_spike_ratio=0.2,
    )

    assert saved
    assert coordinator.store_data.energy_usage_settings_by_circuit["fridge"] == {
        "window_days": 14,
        "daily_spike_ratio": 0.2,
    }


@pytest.mark.asyncio
async def test_coordinator_waits_for_learning_before_settings_recommendation() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    store_data = FeatureStoreData(
        energy_usage_by_circuit={
            "hvac": {
                "days": [
                    {"usage_kwh": 5.8},
                    {"usage_kwh": 6.1},
                    {"usage_kwh": 7.4},
                    {"usage_kwh": 6.7},
                    {"usage_kwh": 8.9},
                    {"usage_kwh": 9.8},
                    {"usage_kwh": 7.9},
                ],
            }
        },
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "hvac": {"daily_spike_ratio": 0.25},
            },
        },
        store_data=store_data,
        now_fn=lambda: now,
    )

    await coordinator.async_recalculate_setting_recommendations()
    assert "hvac" not in coordinator.state.settings_recommendations_by_circuit

    store_data.events.extend(_completed_learning_events("hvac", now))
    coordinator.state.learning_by_circuit["hvac"] = False
    await coordinator.async_recalculate_setting_recommendations()

    recommendation = coordinator.state.settings_recommendations_by_circuit["hvac"][0]
    assert recommendation["setting_key"] == "daily_spike_ratio"
    assert recommendation["setting_label"] == "Daily Spike Ratio"
    assert recommendation["suggested_value"] == 0.3
    assert coordinator.state.settings_recommendation_count_by_circuit["hvac"] == 1


@pytest.mark.asyncio
async def test_operating_detection_recommendations_after_maturity() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    base = datetime(2026, 5, 25, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=base + timedelta(days=index % 7),
                    circuit_id="fridge",
                    event_type=EventType.STOP,
                    features={
                        OPERATING_IDLE_UPPER_W: 12.0,
                        OPERATING_RUNNING_LOWER_W: 100.0,
                        OPERATING_IDLE_SAMPLE_COUNT: 30,
                        OPERATING_RUNNING_SAMPLE_COUNT: 30,
                    },
                )
                for index in range(20)
            ],
        ),
        now_fn=lambda: now,
    )

    coordinator.state.learning_by_circuit["fridge"] = False
    await coordinator.async_recalculate_setting_recommendations()

    recommendations = coordinator.state.settings_recommendations_by_circuit["fridge"]
    setting_keys = {recommendation["setting_key"] for recommendation in recommendations}
    assert {
        "operating_on_threshold_w",
        "operating_off_threshold_w",
    }.issubset(setting_keys)
    by_key = {
        recommendation["setting_key"]: recommendation
        for recommendation in recommendations
    }
    assert by_key["operating_on_threshold_w"]["suggested_value"] == 55.0
    assert by_key["operating_off_threshold_w"]["suggested_value"] == 20.0


@pytest.mark.asyncio
async def test_repeated_unhelpful_alert_suggests_safe_daily_spike_setting() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer.alerting import (
        alert_feedback_fingerprint,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    prior_alert = AlertEvidence(
        timestamp=now - timedelta(days=1),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Daily usage spike",
        feature="daily_energy_usage_spike",
        observed_value=3.0,
        baseline_value=2.0,
        change_ratio=0.5,
    )
    fingerprint = alert_feedback_fingerprint(prior_alert)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "fridge": {"daily_spike_ratio": 0.25},
            },
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("fridge", now),
            alert_feedback={
                fingerprint: {
                    "fingerprint": fingerprint,
                    "status": "unhelpful",
                    "action": "unhelpful",
                    "decided_at": (now - timedelta(days=1)).isoformat(),
                    "created_at": (now - timedelta(days=2)).isoformat(),
                    "expires_at": (now + timedelta(days=30)).isoformat(),
                    "last_seen": (now - timedelta(days=1)).isoformat(),
                    "circuit_id": "fridge",
                    "feature": "daily_energy_usage_spike",
                    "change_ratio": 0.5,
                    "observed_value": 3.0,
                    "baseline_value": 2.0,
                    "evidence_count": 2,
                },
            },
        ),
        now_fn=lambda: now,
    )

    coordinator.state.learning_by_circuit["fridge"] = False
    await coordinator.async_recalculate_setting_recommendations("fridge")

    recommendation = coordinator.state.settings_recommendations_by_circuit["fridge"][0]
    assert recommendation["setting_key"] == "daily_spike_ratio"
    assert recommendation["suggested_value"] == 0.6
    assert recommendation["current_value"] == 0.25
    assert recommendation["evidence"]["source"] == "unhelpful_alert_feedback"
    assert recommendation["evidence"]["unhelpful_feedback_count"] == 2
    assert (
        coordinator.options[CONF_ADVANCED_SETTINGS]["fridge"]["daily_spike_ratio"]
        == 0.25
    )


@pytest.mark.asyncio
async def test_apply_setting_recommendation_updates_advanced_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import settings_advisor

    recommendation = _settings_recommendation(settings_advisor)
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "hvac": {"daily_spike_ratio": 0.25},
            },
        },
        store_data=FeatureStoreData(
            settings_recommendations={
                recommendation.recommendation_id: recommendation,
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_apply_setting_recommendation(
        recommendation.recommendation_id,
    )

    assert (
        coordinator.options[CONF_ADVANCED_SETTINGS]["hvac"]["daily_spike_ratio"] == 0.3
    )
    assert (
        coordinator.store_data.energy_usage_settings_by_circuit["hvac"][
            "daily_spike_ratio"
        ]
        == 0.3
    )
    assert (
        coordinator.store_data.settings_recommendations[
            recommendation.recommendation_id
        ].status
        is settings_advisor.RecommendationStatus.APPLIED
    )
    recommendations = coordinator.state.settings_recommendations_by_circuit["hvac"]
    assert recommendations[0]["recommendation_id"] == recommendation.recommendation_id
    assert recommendations[0]["status"] == "applied"
    assert (
        coordinator.state.settings_recommendation_count_by_circuit.get("hvac", 0) == 0
    )


@pytest.mark.asyncio
async def test_apply_operating_detection_recommendation_preserves_learned_source() -> (
    None
):
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import settings_advisor

    recommendation = _settings_recommendation(
        settings_advisor,
        recommendation_id="fridge:operating_on_threshold_w:v1",
        unique_key="fridge:operating_on_threshold_w",
        circuit_id="fridge",
        circuit_name="Kitchen Fridge",
        setting_key="operating_on_threshold_w",
        setting_label="Turn-On Power",
        current_value=25.0,
        suggested_value=45.0,
        unit="W",
        feature="operating_detection_thresholds",
        group="Operating Detection",
        apply_payload={"operating_on_threshold_w": 45.0},
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            settings_recommendations={
                recommendation.recommendation_id: recommendation,
            },
        ),
    )

    await coordinator.async_apply_setting_recommendation(
        recommendation.recommendation_id,
    )

    assert (
        coordinator.options[CONF_ADVANCED_SETTINGS]["fridge"][
            "operating_on_threshold_w"
        ]
        == 45.0
    )
    assert (
        coordinator.options[CONF_ADVANCED_SETTINGS]["fridge"][
            "operating_detection_source"
        ]
        == "learned_recommendation"
    )
    assert (
        coordinator.store_data.operating_detection_settings_by_circuit["fridge"][
            "operating_detection_source"
        ]
        == "learned_recommendation"
    )


@pytest.mark.asyncio
async def test_undo_setting_recommendation_restores_previous_value() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import settings_advisor

    recommendation = _settings_recommendation(
        settings_advisor,
        status=settings_advisor.RecommendationStatus.APPLIED,
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "hvac": {"daily_spike_ratio": 0.3},
            },
        },
        store_data=FeatureStoreData(
            energy_usage_settings_by_circuit={"hvac": {"daily_spike_ratio": 0.3}},
            settings_recommendations={
                recommendation.recommendation_id: recommendation,
            },
        ),
    )

    await coordinator.async_undo_setting_recommendation(
        recommendation.recommendation_id,
    )

    assert (
        coordinator.options[CONF_ADVANCED_SETTINGS]["hvac"]["daily_spike_ratio"] == 0.25
    )
    assert (
        coordinator.store_data.energy_usage_settings_by_circuit["hvac"][
            "daily_spike_ratio"
        ]
        == 0.25
    )
    assert (
        coordinator.store_data.settings_recommendations[
            recommendation.recommendation_id
        ].status
        is settings_advisor.RecommendationStatus.PENDING
    )


@pytest.mark.asyncio
async def test_reset_setting_recommendation_restores_builtin_default() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import settings_advisor

    recommendation = _settings_recommendation(
        settings_advisor,
        current_value=0.35,
        suggested_value=0.5,
        apply_payload={"daily_spike_ratio": 0.5},
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "hvac": {"daily_spike_ratio": 0.35},
            },
        },
        store_data=FeatureStoreData(
            energy_usage_settings_by_circuit={"hvac": {"daily_spike_ratio": 0.35}},
            settings_recommendations={
                recommendation.recommendation_id: recommendation,
            },
        ),
    )

    await coordinator.async_reset_setting_recommendation(
        recommendation.recommendation_id,
    )

    assert (
        coordinator.options[CONF_ADVANCED_SETTINGS]["hvac"]["daily_spike_ratio"] == 0.25
    )
    assert (
        coordinator.store_data.energy_usage_settings_by_circuit["hvac"][
            "daily_spike_ratio"
        ]
        == 0.25
    )
    assert (
        coordinator.store_data.settings_recommendations[
            recommendation.recommendation_id
        ].status
        is settings_advisor.RecommendationStatus.STALE
    )


@pytest.mark.asyncio
async def test_deny_setting_recommendation_records_decision() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import settings_advisor

    recommendation = _settings_recommendation(settings_advisor)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            settings_recommendations={
                recommendation.recommendation_id: recommendation,
            },
        ),
        now_fn=lambda: datetime(2026, 6, 3, 9, 30, tzinfo=UTC),
    )

    await coordinator.async_deny_setting_recommendation(
        recommendation.recommendation_id,
    )

    decision = coordinator.store_data.settings_recommendation_decisions[
        recommendation.unique_key
    ]
    assert decision.status is settings_advisor.RecommendationStatus.DENIED
    assert decision.denied_value == recommendation.suggested_value
    assert decision.evidence_fingerprint == (
        settings_advisor.recommendation_evidence_fingerprint(recommendation)
    )
    assert (
        coordinator.store_data.settings_recommendations[
            recommendation.recommendation_id
        ].status
        is settings_advisor.RecommendationStatus.DENIED
    )


@pytest.mark.asyncio
async def test_dismiss_setting_recommendation_records_decision() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import settings_advisor

    recommendation = _settings_recommendation(settings_advisor)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        store_data=FeatureStoreData(
            settings_recommendations={
                recommendation.recommendation_id: recommendation,
            },
        ),
        now_fn=lambda: datetime(2026, 6, 3, 9, 30, tzinfo=UTC),
    )

    await coordinator.async_dismiss_setting_recommendation(
        recommendation.recommendation_id,
    )

    decision = coordinator.store_data.settings_recommendation_decisions[
        recommendation.unique_key
    ]
    assert decision.status is settings_advisor.RecommendationStatus.DISMISSED
    assert decision.denied_value == recommendation.suggested_value
    assert decision.evidence_fingerprint == (
        settings_advisor.recommendation_evidence_fingerprint(recommendation)
    )
    assert (
        coordinator.store_data.settings_recommendations[
            recommendation.recommendation_id
        ].status
        is settings_advisor.RecommendationStatus.DISMISSED
    )


def test_settings_recommendation_notification_id_is_entry_scoped() -> None:

    assert notifications_module.settings_recommendation_notification_id("entry-1") == (
        f"{DOMAIN}_settings_recommendations_entry_1"
    )


@pytest.mark.asyncio
async def test_process_update_builds_settings_recommendation_after_maturity() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda entity_id: SimpleNamespace(
                    state="100",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=now,
                )
            ),
            data={},
        ),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "single_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_power", "role": "real_power"},
                    ],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "hvac": {"daily_spike_ratio": 0.25},
            },
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("hvac", now),
            baselines=_learned_real_power_baselines("hvac", 100.0),
            energy_usage_by_circuit={
                "hvac": {
                    "last_energy_kwh": 0.0,
                    "last_sample_at": (now - timedelta(minutes=5)).isoformat(),
                    "days": [
                        {"date": "2026-05-26", "usage_kwh": 5.8, "complete": True},
                        {"date": "2026-05-27", "usage_kwh": 6.1, "complete": True},
                        {"date": "2026-05-28", "usage_kwh": 7.4, "complete": True},
                        {"date": "2026-05-29", "usage_kwh": 6.7, "complete": True},
                        {"date": "2026-05-30", "usage_kwh": 8.9, "complete": True},
                        {"date": "2026-05-31", "usage_kwh": 9.8, "complete": True},
                        {"date": "2026-06-01", "usage_kwh": 7.9, "complete": True},
                    ],
                }
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.learning_by_circuit["hvac"] is False
    recommendation = coordinator.state.settings_recommendations_by_circuit["hvac"][0]
    assert recommendation["setting_key"] == "daily_spike_ratio"
    assert recommendation["suggested_value"] == 0.3
    assert coordinator.state.settings_recommendation_count_by_circuit["hvac"] == 1


@pytest.mark.asyncio
async def test_process_update_preserves_recommendation_episode_on_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []
    notifications: list[dict[str, Any]] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    async def fake_notification(hass, entry_id, *, total_pending):
        notifications.append(
            {
                "entry_id": entry_id,
                "total_pending": total_pending,
            }
        )

    monkeypatch.setattr(
        notifications_module,
        "async_create_settings_recommendation_notification",
        fake_notification,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    now_holder = {"value": now}
    store_data = FeatureStoreData(
        events=_completed_learning_events("hvac", now),
        baselines=_learned_real_power_baselines("hvac", 100.0),
        energy_usage_by_circuit={
            "hvac": {
                "last_energy_kwh": 0.0,
                "last_sample_at": (now - timedelta(minutes=5)).isoformat(),
                "days": [
                    {"date": "2026-05-26", "usage_kwh": 5.8, "complete": True},
                    {"date": "2026-05-27", "usage_kwh": 6.1, "complete": True},
                    {"date": "2026-05-28", "usage_kwh": 7.4, "complete": True},
                    {"date": "2026-05-29", "usage_kwh": 6.7, "complete": True},
                    {"date": "2026-05-30", "usage_kwh": 8.9, "complete": True},
                    {"date": "2026-05-31", "usage_kwh": 9.8, "complete": True},
                    {"date": "2026-06-01", "usage_kwh": 7.9, "complete": True},
                ],
            }
        },
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda entity_id: SimpleNamespace(
                    state="100",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=now_holder["value"],
                )
            ),
            data={},
        ),
        entry_id="entry-1",
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "single_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_power", "role": "real_power"},
                    ],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "hvac": {"daily_spike_ratio": 0.25},
            },
        },
        store=FakeStore(),
        store_data=store_data,
        now_fn=lambda: now_holder["value"],
    )

    await coordinator.async_process_update()
    first = store_data.settings_recommendations["hvac:daily_spike_ratio:v1"]
    first_created_at = first.created_at
    first_expires_at = first.expires_at
    assert store_data.settings_recommendation_notification_episode_key

    now_holder["value"] = now + timedelta(minutes=5)
    await coordinator.async_process_update()

    repeated = store_data.settings_recommendations["hvac:daily_spike_ratio:v1"]
    assert repeated.created_at == first_created_at
    assert repeated.expires_at == first_expires_at
    assert notifications == [{"entry_id": "entry-1", "total_pending": 1}]

    reloaded = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(
            states=SimpleNamespace(
                get=lambda entity_id: SimpleNamespace(
                    state="100",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=now_holder["value"],
                )
            ),
            data={},
        ),
        entry_id="entry-1",
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "single_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_power", "role": "real_power"},
                    ],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "hvac": {"daily_spike_ratio": 0.25},
            },
        },
        store=FakeStore(),
        store_data=store_data,
        now_fn=lambda: now_holder["value"],
    )
    now_holder["value"] = now + timedelta(minutes=10)
    await reloaded.async_process_update()

    reloaded_recommendation = store_data.settings_recommendations[
        "hvac:daily_spike_ratio:v1"
    ]
    assert reloaded_recommendation.created_at == first_created_at
    assert reloaded_recommendation.expires_at == first_expires_at
    assert notifications == [{"entry_id": "entry-1", "total_pending": 1}]


@pytest.mark.asyncio
async def test_settings_recommendation_episode_survives_retention_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import (
        settings_advisor as advisor,
    )
    from custom_components.circuitsetup_energy_analyzer.managers import (
        recommendation_episodes,
    )

    notifications: list[dict[str, Any]] = []

    class FakeStore:
        def __init__(self, data: FeatureStoreData) -> None:
            self.data = data

        async def async_save(self) -> None:
            return None

    async def fake_notification(hass, entry_id, *, total_pending):
        notifications.append(
            {
                "entry_id": entry_id,
                "total_pending": total_pending,
            }
        )

    monkeypatch.setattr(
        notifications_module,
        "async_create_settings_recommendation_notification",
        fake_notification,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    store_data = FeatureStoreData(
        settings_recommendations={
            f"rec-{index}": _settings_recommendation(
                advisor,
                recommendation_id=f"rec-{index}",
                unique_key=f"hvac:setting:{index}",
                setting_key=f"setting_{index}",
                created_at=now - timedelta(minutes=index),
                expires_at=now + timedelta(days=30),
            )
            for index in range(
                recommendation_episodes.RECOMMENDATION_NOTIFICATION_EPISODE_MAX_ITEMS
                + 10
            )
        },
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_id="entry-1",
        store=FakeStore(store_data),
        store_data=store_data,
        now_fn=lambda: now,
    )
    coordinator.state.learning_by_circuit["hvac"] = False
    coordinator._refresh_settings_recommendation_state(now)
    notify = (
        coordinator.notification_controller
        .async_notify_settings_recommendations_if_needed
    )
    await notify()
    coordinator._apply_retention(now)

    reloaded = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_id="entry-1",
        store=FakeStore(store_data),
        store_data=store_data,
        now_fn=lambda: now,
    )
    reloaded.state.learning_by_circuit["hvac"] = False
    reloaded._refresh_settings_recommendation_state(now)
    notify = (
        reloaded.notification_controller.async_notify_settings_recommendations_if_needed
    )
    await notify()

    assert notifications == [{"entry_id": "entry-1", "total_pending": 110}]


@pytest.mark.asyncio
async def test_set_entity_detail_level_persists_options_and_reloads_entry() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    class FakeConfigEntries:
        def __init__(self) -> None:
            self.updated_options: list[dict[str, Any]] = []
            self.reloaded: list[str] = []

        def async_update_entry(self, entry, *, options):
            self.updated_options.append(options)
            entry.options = MappingProxyType(options)
            return True

        async def async_reload(self, entry_id: str) -> None:
            self.reloaded.append(entry_id)

    entry = _ConfigEntry(entry_id="entry-1", data={}, options=MappingProxyType({}))
    hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda entity_id: None),
        data={},
        config_entries=FakeConfigEntries(),
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        hass,
        entry_id=entry.entry_id,
        entry_data=entry.data,
        options=entry.options,
        config_entry=entry,
    )

    await coordinator.async_set_entity_detail_level(ENTITY_DETAIL_EXPERT)

    assert hass.config_entries.updated_options == [
        {CONF_ENTITY_DETAIL_LEVEL: ENTITY_DETAIL_EXPERT}
    ]
    assert coordinator.options[CONF_ENTITY_DETAIL_LEVEL] == ENTITY_DETAIL_EXPERT
    assert hass.config_entries.reloaded == ["entry-1"]


@pytest.mark.asyncio
async def test_apply_setting_recommendation_persists_config_entry_options() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )
    from custom_components.circuitsetup_energy_analyzer import settings_advisor

    class FakeConfigEntries:
        def __init__(self) -> None:
            self.updated_options: list[dict[str, Any]] = []

        def async_update_entry(self, entry, *, options):
            self.updated_options.append(options)
            entry.options = MappingProxyType(options)
            return True

    recommendation = _settings_recommendation(settings_advisor)
    entry = _ConfigEntry(
        entry_id="entry-1",
        data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        options=MappingProxyType(
            {
                CONF_ADVANCED_SETTINGS: MappingProxyType(
                    {
                        "hvac": MappingProxyType(
                            {"daily_spike_ratio": 0.25},
                        )
                    },
                )
            },
        ),
    )
    store_data = FeatureStoreData(
        settings_recommendations={
            recommendation.recommendation_id: recommendation,
        },
    )
    hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda entity_id: None),
        data={},
        config_entries=FakeConfigEntries(),
    )
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        hass,
        entry_id=entry.entry_id,
        entry_data=entry.data,
        options=entry.options,
        store_data=store_data,
        config_entry=entry,
    )

    await coordinator.async_apply_setting_recommendation(
        recommendation.recommendation_id,
    )

    assert (
        hass.config_entries.updated_options[-1][CONF_ADVANCED_SETTINGS]["hvac"][
            "daily_spike_ratio"
        ]
        == 0.3
    )
    assert (
        coordinator.options[CONF_ADVANCED_SETTINGS]["hvac"]["daily_spike_ratio"] == 0.3
    )

    reloaded = coordinator_module.EnergyAnalyzerCoordinator(
        hass,
        entry_id=entry.entry_id,
        entry_data=entry.data,
        options=entry.options,
        store_data=store_data,
        config_entry=entry,
    )

    assert (
        reloaded.store_data.energy_usage_settings_by_circuit["hvac"][
            "daily_spike_ratio"
        ]
        == 0.3
    )


@pytest.mark.asyncio
async def test_process_update_recommends_capacity_from_current_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    notifications: list[dict[str, Any]] = []

    async def fake_notification(hass, entry_id, *, total_pending):
        notifications.append(
            {
                "entry_id": entry_id,
                "total_pending": total_pending,
            }
        )

    monkeypatch.setattr(
        notifications_module,
        "async_create_settings_recommendation_notification",
        fake_notification,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    now_holder = {"value": now}

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.ev_power":
                return SimpleNamespace(
                    state="6200",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=now_holder["value"],
                )
            assert entity_id == "sensor.ev_current"
            return SimpleNamespace(
                state="31",
                attributes={"unit_of_measurement": "A"},
                last_updated=now_holder["value"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_id="entry-1",
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "ev",
                    "name": "EV Charger",
                    "mode": "single_phase",
                    "appliance_profile": "ev_charger",
                    "sensors": [
                        {"entity_id": "sensor.ev_power", "role": "real_power"},
                        {
                            "entity_id": "sensor.ev_current",
                            "role": "current",
                            "unit": "A",
                        },
                    ],
                }
            ],
        },
        options={
            CONF_ADVANCED_SETTINGS: {
                "ev": {
                    "warning_ratio": 0.9,
                    "standby_threshold_w": 8060.0,
                    "daily_spike_ratio": 0.3,
                },
            },
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("ev", now),
            baselines=_learned_real_power_baselines("ev", 6200.0),
            energy_usage_by_circuit=_completed_energy_learning_history("ev", now),
        ),
        now_fn=lambda: now_holder["value"],
    )

    for index in range(6):
        now_holder["value"] = now + timedelta(minutes=index)
        await coordinator.async_process_update()

    assert "ev" not in coordinator.state.settings_recommendations_by_circuit
    assert notifications == []

    now_holder["value"] = now + timedelta(minutes=6)
    await coordinator.async_process_update()

    recommendation = coordinator.state.settings_recommendations_by_circuit["ev"][0]
    assert recommendation["setting_key"] == "warning_ratio"
    assert recommendation["suggested_value"] == 0.75
    assert coordinator.state.settings_recommendation_count_by_circuit["ev"] == 1
    stored = coordinator.store_data.settings_recommendations["ev:warning_ratio:v1"]
    first_created_at = stored.created_at
    first_expires_at = stored.expires_at
    assert notifications == [{"entry_id": "entry-1", "total_pending": 1}]

    now_holder["value"] = now + timedelta(minutes=7)
    await coordinator.async_process_update()

    repeated = coordinator.store_data.settings_recommendations["ev:warning_ratio:v1"]
    assert repeated.created_at == first_created_at
    assert repeated.expires_at == first_expires_at
    assert notifications == [{"entry_id": "entry-1", "total_pending": 1}]


@pytest.mark.asyncio
async def test_settings_recommendation_notification_creates_persistent_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    calls: list[dict[str, Any]] = []

    def fake_create(hass, message, *, title, notification_id):
        calls.append(
            {
                "hass": hass,
                "message": message,
                "title": title,
                "notification_id": notification_id,
            }
        )

    homeassistant = ModuleType("homeassistant")
    components = ModuleType("homeassistant.components")
    persistent_notification = ModuleType(
        "homeassistant.components.persistent_notification",
    )
    persistent_notification.async_create = fake_create
    components.persistent_notification = persistent_notification
    homeassistant.components = components
    monkeypatch.setitem(sys.modules, "homeassistant", homeassistant)
    monkeypatch.setitem(sys.modules, "homeassistant.components", components)
    monkeypatch.setitem(
        sys.modules,
        "homeassistant.components.persistent_notification",
        persistent_notification,
    )

    await notifications_module.async_create_settings_recommendation_notification(
        SimpleNamespace(),
        "entry-1",
        total_pending=2,
    )

    assert calls == [
        {
            "hass": SimpleNamespace(),
            "message": (
                "There are 2 suggested Advanced Circuit Settings to review: "
                "[Review Suggested Settings](/circuitsetup-energy-analyzer-evidence?"
                "review_suggested_settings=1&entry_id=entry-1)."
            ),
            "title": "CircuitSetup Energy Analyzer suggested settings",
            "notification_id": f"{DOMAIN}_settings_recommendations_entry_1",
        }
    ]


@pytest.mark.asyncio
async def test_runtime_notifies_daily_energy_goal_exceeded(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)
    holder = {"time": now, "energy": 112.0}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.fridge_power":
                return SimpleNamespace(
                    state="100",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=holder["time"],
                )
            assert entity_id == "sensor.fridge_energy"
            return SimpleNamespace(
                state=str(holder["energy"]),
                attributes={"unit_of_measurement": "kWh"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_energy", "role": "energy"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("fridge", now),
            baselines=_learned_real_power_baselines("fridge", 100.0),
            energy_goal_settings_by_circuit={
                "fridge": {"daily_goal_kwh": 12.0, "goal_alert_ratio": 1.0}
            },
            energy_usage_by_circuit=_completed_energy_learning_history(
                "fridge", now, last_energy_kwh=100.0
            ),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        holder["energy"] += 0.1
        await coordinator.async_process_update()

    assert notifications
    alert = notifications[0]
    assert alert.feature == "daily_energy_goal"
    assert "daily goal" in alert.message
    assert alert.observed_value == 12.3
    assert alert.baseline_value == 12.0
    assert coordinator.state.energy_goal_usage_by_circuit["fridge"] == 102.5
    assert coordinator.state.energy_goal_status_by_circuit["fridge"] == "over_goal"
    assert coordinator.state.energy_goal_evidence_by_circuit["fridge"] == {
        "date": "2026-06-03",
        "daily_usage_kwh": 12.3,
        "daily_goal_kwh": 12.0,
        "goal_usage_percent": 102.5,
        "alert_threshold_kwh": 12.0,
        "goal_alert_ratio": 1.0,
        "status": "over_goal",
    }


@pytest.mark.asyncio
async def test_runtime_persists_energy_goal_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_energy_goal_settings(
        "fridge",
        daily_goal_kwh=12.0,
        goal_alert_ratio=1.0,
    )

    assert saved
    assert coordinator.store_data.energy_goal_settings_by_circuit["fridge"] == {
        "daily_goal_kwh": 12.0,
        "goal_alert_ratio": 1.0,
    }


@pytest.mark.asyncio
async def test_runtime_notifies_configured_activity_left_on(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.fridge_power"
            return SimpleNamespace(
                state="210",
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            baselines=_learned_real_power_baselines("fridge", 0.0),
            events=[
                *_completed_learning_events("fridge", now),
                CircuitEvent(
                    timestamp=now - timedelta(minutes=45),
                    circuit_id="fridge",
                    event_type=EventType.START,
                ),
            ],
            activity_alert_settings_by_circuit={"fridge": {"max_active_minutes": 30.0}},
            energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(days=offset)
        coordinator.store_data.events = [
            *_completed_learning_events("fridge", holder["time"]),
            CircuitEvent(
                timestamp=holder["time"] - timedelta(minutes=45),
                circuit_id="fridge",
                event_type=EventType.START,
            ),
        ]
        await coordinator.async_process_update()

    assert notifications
    alert = next(item for item in notifications if item.feature == "activity_left_on")
    assert alert.feature == "activity_left_on"
    assert alert.repeated_count == 3
    assert alert.observed_value >= 45.0
    assert alert.baseline_value == 30.0
    assert "Kitchen Fridge has been active" in alert.message


@pytest.mark.asyncio
async def test_runtime_notifies_configured_activity_inactive_too_long(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.fridge_power"
            return SimpleNamespace(
                state="0",
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            baselines=_learned_real_power_baselines("fridge", 0.0),
            events=[
                *_completed_learning_events("fridge", now),
                CircuitEvent(
                    timestamp=now - timedelta(hours=5),
                    circuit_id="fridge",
                    event_type=EventType.START,
                ),
                CircuitEvent(
                    timestamp=now - timedelta(hours=4),
                    circuit_id="fridge",
                    event_type=EventType.STOP,
                ),
            ],
            activity_alert_settings_by_circuit={"fridge": {"max_idle_minutes": 180.0}},
            energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(days=offset)
        coordinator.store_data.events = [
            *_completed_learning_events("fridge", holder["time"]),
            CircuitEvent(
                timestamp=holder["time"] - timedelta(hours=5),
                circuit_id="fridge",
                event_type=EventType.START,
            ),
            CircuitEvent(
                timestamp=holder["time"] - timedelta(hours=4),
                circuit_id="fridge",
                event_type=EventType.STOP,
            ),
        ]
        await coordinator.async_process_update()

    assert notifications
    alert = next(
        item for item in notifications if item.feature == "activity_inactive_too_long"
    )
    assert alert.feature == "activity_inactive_too_long"
    assert alert.repeated_count == 3
    assert alert.observed_value >= 240.0
    assert alert.baseline_value == 180.0
    assert "Kitchen Fridge has shown no activity" in alert.message
    assert alert.features["max_idle_minutes"] == 180.0


@pytest.mark.asyncio
async def test_runtime_persists_activity_alert_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_activity_alert_settings(
        "fridge",
        max_active_minutes=45.0,
        max_idle_minutes=120.0,
    )

    assert coordinator.store_data.activity_alert_settings_by_circuit["fridge"] == {
        "max_active_minutes": 45.0,
        "max_idle_minutes": 120.0,
    }
    assert saved[-1].activity_alert_settings_by_circuit["fridge"] == {
        "max_active_minutes": 45.0,
        "max_idle_minutes": 120.0,
    }


@pytest.mark.asyncio
async def test_runtime_reports_energy_dashboard_readiness() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.fridge_energy"
            return SimpleNamespace(
                state="42",
                attributes={
                    "unit_of_measurement": "kWh",
                    "device_class": "energy",
                    "state_class": "total_increasing",
                },
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_energy", "role": "energy"},
                    ],
                }
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.energy_dashboard_status_by_circuit["fridge"] == "ready"
    assert coordinator.state.energy_dashboard_evidence_by_circuit["fridge"] == {
        "status": "ready",
        "ready_energy_entities": ["sensor.fridge_energy"],
        "ready_energy_entity_count": 1,
        "ready_energy_entities_has_more": False,
        "ready_energy_entities_omitted_count": 0,
        "ready_power_entities": [],
        "ready_power_entity_count": 0,
        "ready_power_entities_has_more": False,
        "ready_power_entities_omitted_count": 0,
        "issues": [],
        "issue_count": 0,
        "issues_has_more": False,
        "issues_omitted_count": 0,
        "guidance": (
            "Add the ready energy entity to Home Assistant's Energy Dashboard "
            "as an individual device."
        ),
    }


@pytest.mark.asyncio
async def test_runtime_reports_run_cycle_diagnostics_from_retained_events() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)
    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now.replace(hour=1, minute=0),
                    circuit_id="fridge",
                    event_type=EventType.START,
                ),
                CircuitEvent(
                    timestamp=now.replace(hour=1, minute=20),
                    circuit_id="fridge",
                    event_type=EventType.STOP,
                ),
                CircuitEvent(
                    timestamp=now.replace(hour=11, minute=30),
                    circuit_id="fridge",
                    event_type=EventType.START,
                ),
            ]
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.run_cycle_count_by_circuit["fridge"] == 2
    assert coordinator.state.run_cycle_runtime_seconds_by_circuit["fridge"] == 3000.0
    assert coordinator.state.run_cycle_duty_cycle_by_circuit["fridge"] == 6.9
    assert coordinator.state.run_cycle_status_by_circuit["fridge"] == "running"
    assert coordinator.state.run_cycle_evidence_by_circuit["fridge"] == {
        "date": "2026-06-03",
        "status": "running",
        "start_count": 2,
        "completed_cycle_count": 1,
        "runtime_seconds": 3000.0,
        "average_cycle_seconds": 1200.0,
        "active_cycle_seconds": 1800.0,
        "duty_cycle_percent": 6.9,
        "day_elapsed_seconds": 43200.0,
        "first_start": "2026-06-03T01:00:00+00:00",
        "last_start": "2026-06-03T11:30:00+00:00",
        "last_stop": "2026-06-03T01:20:00+00:00",
        "scope": "today",
        "evidence_source": "retained_start_stop_events",
        "comparison_mode": "same_time_of_day",
        "as_of": "2026-06-03T12:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_runtime_merges_short_gap_cycles_for_activity_state() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.washer_power"
            return SimpleNamespace(
                state="0",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "washer",
                    "name": "Washer",
                    "mode": "single_phase",
                    "appliance_profile": "washer",
                    "sensors": [
                        {"entity_id": "sensor.washer_power", "role": "real_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now.replace(hour=1, minute=0),
                    circuit_id="washer",
                    event_type=EventType.START,
                ),
                CircuitEvent(
                    timestamp=now.replace(hour=1, minute=10),
                    circuit_id="washer",
                    event_type=EventType.STOP,
                ),
                CircuitEvent(
                    timestamp=now.replace(hour=1, minute=11),
                    circuit_id="washer",
                    event_type=EventType.START,
                ),
                CircuitEvent(
                    timestamp=now.replace(hour=1, minute=20),
                    circuit_id="washer",
                    event_type=EventType.STOP,
                ),
            ]
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.run_cycle_count_by_circuit["washer"] == 1
    assert coordinator.state.run_cycle_runtime_seconds_by_circuit["washer"] == 1140.0
    assert coordinator.state.run_cycle_status_by_circuit["washer"] == "idle"


@pytest.mark.asyncio
async def test_runtime_notifies_repeated_long_run_cycle_after_maturity(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 16, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.fridge_power"
            return SimpleNamespace(
                state="0",
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    events: list[CircuitEvent] = []
    for day_offset in range(1, 21):
        start = now - timedelta(days=day_offset, hours=2)
        events.extend(
            [
                CircuitEvent(
                    timestamp=start,
                    circuit_id="fridge",
                    event_type=EventType.START,
                ),
                CircuitEvent(
                    timestamp=start + timedelta(minutes=20),
                    circuit_id="fridge",
                    event_type=EventType.STOP,
                ),
            ]
        )
    events.append(
        CircuitEvent(
            timestamp=now - timedelta(minutes=45),
            circuit_id="fridge",
            event_type=EventType.START,
        )
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Kitchen Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=events,
            baselines=_learned_real_power_baselines("fridge", 0.0),
            energy_usage_by_circuit=_completed_energy_learning_history("fridge", now),
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(days=offset)
        daily_events: list[CircuitEvent] = []
        for day_offset in range(1, 21):
            start = holder["time"] - timedelta(days=day_offset, hours=2)
            daily_events.extend(
                [
                    CircuitEvent(
                        timestamp=start,
                        circuit_id="fridge",
                        event_type=EventType.START,
                    ),
                    CircuitEvent(
                        timestamp=start + timedelta(minutes=20),
                        circuit_id="fridge",
                        event_type=EventType.STOP,
                    ),
                ]
            )
        daily_events.append(
            CircuitEvent(
                timestamp=holder["time"] - timedelta(minutes=45),
                circuit_id="fridge",
                event_type=EventType.START,
            )
        )
        coordinator.store_data.events = daily_events
        await coordinator.async_process_update()

    assert notifications
    alert = notifications[0]
    assert alert.feature == "run_cycle_duration_s"
    assert alert.repeated_count == 3
    assert "Kitchen Fridge has been running" in alert.message
    assert alert.observed_value >= 2700.0
    assert alert.baseline_value == 1200.0
    assert alert.features["baseline_sample_count"] == 20.0
    assert coordinator.store_data.baselines["fridge:run_cycle_duration_s"].median == (
        1200.0
    )


@pytest.mark.asyncio
async def test_runtime_tracks_peak_demand_and_notifies_limit(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 15, tzinfo=UTC)
    holder = {"time": now, "power": 2600.0}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.ev_power"
            return SimpleNamespace(
                state=str(holder["power"]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "ev",
                    "name": "EV Charger",
                    "mode": "single_phase",
                    "appliance_profile": "ev_charger",
                    "demand_limit_w": 2000.0,
                    "sensors": [
                        {"entity_id": "sensor.ev_power", "role": "real_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("ev", now),
            baselines=_learned_real_power_baselines("ev", 2600.0),
            energy_usage_by_circuit=_completed_energy_learning_history("ev", now),
            demand_by_circuit={
                "ev": {
                    "samples": [
                        {
                            "timestamp": "2026-06-03T12:00:00+00:00",
                            "real_power_w": 2200.0,
                        },
                        {
                            "timestamp": "2026-06-03T12:05:00+00:00",
                            "real_power_w": 2400.0,
                        },
                        {
                            "timestamp": "2026-06-03T12:10:00+00:00",
                            "real_power_w": 2600.0,
                        },
                    ],
                    "daily_peaks": [],
                }
            },
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    # At 12:17 the window includes 3 min at 2200 W, 5 at 2400 W and 7 at 2600 W.
    assert notifications
    alert = notifications[0]
    assert alert.feature == "demand_limit"
    assert "EV Charger demand averaged 2453.3 W" in alert.message
    assert "configured 2000 W limit" in alert.message
    assert alert.observed_value == 2453.3
    assert alert.baseline_value == 2000.0
    assert coordinator.state.current_demand_w_by_circuit["ev"] == 2453.3
    assert coordinator.state.peak_demand_w_by_circuit["ev"] == 2453.3
    assert coordinator.state.demand_limit_usage_by_circuit["ev"] == 122.7


@pytest.mark.asyncio
async def test_runtime_tracks_monthly_peak_demand_rank_and_notifies(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 15, tzinfo=UTC)
    holder = {"time": now, "power": 3700.0}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.mains_power"
            return SimpleNamespace(
                state=str(holder["power"]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("mains", now),
            baselines=_learned_real_power_baselines("mains", 3700.0),
            energy_usage_by_circuit=_completed_energy_learning_history("mains", now),
            demand_by_circuit={
                "mains": {
                    "samples": [],
                    "daily_peaks": [],
                    "monthly_peak_windows": [
                        {
                            "timestamp": "2026-06-01T18:15:00+00:00",
                            "demand_w": 5000.0,
                            "window_minutes": 15,
                        },
                        {
                            "timestamp": "2026-06-02T17:30:00+00:00",
                            "demand_w": 4500.0,
                            "window_minutes": 15,
                        },
                        {
                            "timestamp": "2026-06-03T07:45:00+00:00",
                            "demand_w": 4000.0,
                            "window_minutes": 15,
                        },
                    ],
                }
            },
        ),
        now_fn=lambda: holder["time"],
    )

    coordinator.state.learning_by_circuit["mains"] = False
    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    assert coordinator.state.demand_peak_rank_by_circuit["mains"] == 4
    assert (
        coordinator.state.demand_peak_status_by_circuit["mains"] == "near_monthly_peak"
    )
    assert coordinator.state.demand_evidence_by_circuit["mains"] == {
        "date": "2026-06-03",
        "current_demand_w": 3700.0,
        "peak_demand_w": 3700.0,
        "demand_window_minutes": 15,
        "demand_limit_w": None,
        "demand_limit_usage_percent": 0.0,
        "status": "unconfigured",
        "monthly_peak_rank": 4,
        "monthly_peak_status": "near_monthly_peak",
        "monthly_peak_cutoff_w": 4000.0,
        "monthly_peak_usage_percent": 92.5,
        "monthly_peak_rank_count": 3,
        "monthly_peak_warning_ratio": 0.9,
    }
    assert notifications
    alert = notifications[0]
    assert alert.feature == "demand_monthly_peak"
    assert "Mains demand averaged 3700 W" in alert.message
    assert "within 92.5% of this month's #3 demand window cutoff" in alert.message
    assert alert.observed_value == 3700.0
    assert alert.baseline_value == 4000.0
    assert alert.features["monthly_peak_usage_percent"] == 92.5


@pytest.mark.asyncio
async def test_runtime_persists_demand_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_demand_settings(
        "hvac",
        window_minutes=30,
        demand_limit_w=4500.0,
    )

    assert saved
    assert coordinator.store_data.demand_settings_by_circuit["hvac"] == {
        "window_minutes": 30,
        "demand_limit_w": 4500.0,
    }


@pytest.mark.asyncio
async def test_runtime_tracks_circuit_capacity_and_notifies_limit(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 18, 0, tzinfo=UTC)
    holder = {"time": now, "current": 34.0}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.ev_power":
                return SimpleNamespace(
                    state="6800",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=holder["time"],
                )
            assert entity_id == "sensor.ev_current"
            return SimpleNamespace(
                state=str(holder["current"]),
                attributes={"unit_of_measurement": "A"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "ev",
                    "name": "EV Charger",
                    "mode": "single_phase",
                    "appliance_profile": "ev_charger",
                    "sensors": [
                        {"entity_id": "sensor.ev_power", "role": "real_power"},
                        {"entity_id": "sensor.ev_current", "role": "current"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("ev", now),
            baselines=_learned_real_power_baselines("ev", 6800.0),
            energy_usage_by_circuit=_completed_energy_learning_history("ev", now),
            capacity_settings_by_circuit={
                "ev": {"breaker_amps": 40.0, "warning_ratio": 0.8}
            },
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    assert notifications
    alert = notifications[0]
    assert alert.feature == "circuit_capacity"
    assert alert.repeated_count == 3
    assert alert.observed_value == 34.0
    assert alert.baseline_value == 32.0
    assert "EV Charger current is 34 A" in alert.message
    assert coordinator.state.capacity_usage_by_circuit["ev"] == 85.0
    assert coordinator.state.capacity_status_by_circuit["ev"] == "over_limit"
    assert coordinator.state.capacity_evidence_by_circuit["ev"] == {
        "status": "over_limit",
        "current_amps": 34.0,
        "breaker_amps": 40.0,
        "warning_threshold_amps": 32.0,
        "capacity_usage_percent": 85.0,
        "warning_ratio": 0.8,
        "current_source": "current_sensor",
    }


@pytest.mark.asyncio
async def test_runtime_persists_capacity_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "ev",
                    "name": "EV Charger",
                    "mode": "single_phase",
                    "appliance_profile": "ev_charger",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_capacity_settings(
        "ev",
        breaker_amps=40.0,
        warning_ratio=0.8,
    )

    assert saved
    assert coordinator.store_data.capacity_settings_by_circuit["ev"] == {
        "breaker_amps": 40.0,
        "warning_ratio": 0.8,
    }


@pytest.mark.asyncio
async def test_runtime_calculates_mains_balance_from_monitored_circuits() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_power": "5000",
                "sensor.hvac_power": "2400",
                "sensor.fridge_power": "300",
                "sensor.solar_power": "-1500",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "solar",
                    "name": "Solar",
                    "mode": "single_phase",
                    "appliance_profile": "solar_inverter",
                    "sensors": [
                        {"entity_id": "sensor.solar_power", "role": "real_power"},
                    ],
                },
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.balance_power_w_by_circuit["mains"] == 2300.0
    assert coordinator.state.monitored_power_w_by_circuit["mains"] == 2700.0
    assert coordinator.state.monitored_coverage_percent_by_circuit["mains"] == 54.0
    assert coordinator.state.balance_status_by_circuit["mains"] == "tracking"
    assert coordinator.state.balance_evidence_by_circuit["mains"] == {
        "mains_power_w": 5000.0,
        "monitored_power_w": 2700.0,
        "balance_power_w": 2300.0,
        "monitored_coverage_percent": 54.0,
        "monitored_circuit_count": 2.0,
        "status": "tracking",
    }


@pytest.mark.asyncio
async def test_runtime_calculates_solar_flow_from_mains_and_generation() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_power": "-500",
                "sensor.solar_power": "-2000",
                "sensor.pool_pump_power": "800",
                "sensor.water_heater_power": "0",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "solar",
                    "name": "Solar",
                    "mode": "single_phase",
                    "appliance_profile": "solar_inverter",
                    "sensors": [
                        {"entity_id": "sensor.solar_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "pool",
                    "name": "Pool Pump",
                    "mode": "dual_phase",
                    "appliance_profile": "pool_pump",
                    "sensors": [
                        {
                            "entity_id": "sensor.pool_pump_power",
                            "role": "real_power",
                        },
                    ],
                },
                {
                    "circuit_id": "water_heater",
                    "name": "Water Heater",
                    "mode": "dual_phase",
                    "appliance_profile": "water_heater",
                    "sensors": [
                        {
                            "entity_id": "sensor.water_heater_power",
                            "role": "real_power",
                        },
                    ],
                },
            ],
        },
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.solar_generation_w_by_circuit["mains"] == 2000.0
    assert coordinator.state.solar_site_consumption_w_by_circuit["mains"] == 1500.0
    assert coordinator.state.solar_grid_import_w_by_circuit["mains"] == 0.0
    assert coordinator.state.solar_grid_export_w_by_circuit["mains"] == 500.0
    assert coordinator.state.solar_self_consumption_percent_by_circuit["mains"] == 75.0
    assert coordinator.state.solar_powered_percent_by_circuit["mains"] == 100.0
    assert coordinator.state.solar_flow_status_by_circuit["mains"] == "exporting"
    assert coordinator.state.solar_surplus_w_by_circuit["mains"] == 500.0
    assert coordinator.state.solar_load_shift_w_by_circuit["mains"] == 500.0
    assert (
        coordinator.state.solar_surplus_status_by_circuit["mains"]
        == "surplus_available"
    )
    assert coordinator.state.solar_flexible_load_power_w_by_circuit["mains"] == 800.0
    assert (
        coordinator.state.solar_flexible_load_coverage_percent_by_circuit["mains"]
        == 100.0
    )
    assert (
        coordinator.state.solar_load_shift_status_by_circuit["mains"]
        == "active_solar_supported"
    )
    assert coordinator.state.solar_flow_evidence_by_circuit["mains"] == {
        "mains_net_power_w": -500.0,
        "solar_generation_w": 2000.0,
        "grid_import_w": 0.0,
        "grid_export_w": 500.0,
        "site_consumption_w": 1500.0,
        "solar_used_on_site_w": 1500.0,
        "self_consumption_percent": 75.0,
        "solar_powered_percent": 100.0,
        "solar_surplus_w": 500.0,
        "load_shift_available_w": 500.0,
        "solar_surplus_threshold_w": 500.0,
        "high_solar_surplus_threshold_w": 1500.0,
        "generation_circuit_count": 1.0,
        "status": "exporting",
        "solar_surplus_status": "surplus_available",
    }
    assert coordinator.state.solar_load_shift_evidence_by_circuit["mains"] == {
        "status": "active_solar_supported",
        "solar_surplus_status": "surplus_available",
        "active_flexible_load_power_w": 800.0,
        "solar_load_shift_available_w": 500.0,
        "grid_import_w": 0.0,
        "solar_coverage_percent": 100.0,
        "active_flexible_load_count": 1,
        "idle_flexible_load_count": 1,
        "unavailable_flexible_load_count": 0,
        "candidate_loads": [
            {
                "circuit_id": "pool",
                "name": "Pool Pump",
                "appliance_profile": "pool_pump",
                "current_power_w": 800.0,
                "state": "active",
            },
            {
                "circuit_id": "water_heater",
                "name": "Water Heater",
                "appliance_profile": "water_heater",
                "current_power_w": 0.0,
                "state": "idle",
            },
        ],
    }


@pytest.mark.asyncio
async def test_runtime_tracks_always_on_and_notifies_limit(monkeypatch) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 8, 0, tzinfo=UTC)
    holder = {"time": now, "power": 46.0}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.office_power"
            return SimpleNamespace(
                state=str(holder["power"]),
                attributes={"unit_of_measurement": "W"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office",
                    "name": "Office",
                    "mode": "single_phase",
                    "appliance_profile": "motor_load",
                    "standby_threshold_w": 8.0,
                    "always_on_alert_w": 25.0,
                    "standby_min_samples": 6,
                    "sensors": [
                        {"entity_id": "sensor.office_power", "role": "real_power"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("office", now),
            baselines=_learned_real_power_baselines("office", 46.0),
            energy_usage_by_circuit=_completed_energy_learning_history("office", now),
            standby_by_circuit={
                "office": {
                    "standby_sample_format": "1m-min-v1",
                    "samples": [
                        {
                            "timestamp": f"2026-06-03T{hour:02d}:00:00+00:00",
                            "real_power_w": 45.0,
                        }
                        for hour in range(8)
                    ],
                }
            },
        ),
        now_fn=lambda: holder["time"],
    )

    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    assert notifications
    alert = notifications[0]
    assert alert.feature == "always_on_power"
    assert "Office Always On is 45 W" in alert.message
    assert "configured 25 W limit" in alert.message
    assert coordinator.state.always_on_power_w_by_circuit["office"] == 45.0
    assert coordinator.state.standby_status_by_circuit["office"] == "on"
    assert coordinator.state.always_on_limit_usage_by_circuit["office"] == 180.0


@pytest.mark.asyncio
async def test_runtime_clears_standby_state_for_generation_circuit() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 8, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.solar_power"
            return SimpleNamespace(
                state="-500",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "solar",
                    "name": "Solar",
                    "mode": "single_phase",
                    "appliance_profile": "solar_inverter",
                    "power_flow": "generation",
                    "sensors": [
                        {"entity_id": "sensor.solar_power", "role": "real_power"},
                    ],
                }
            ],
        },
        now_fn=lambda: now,
    )
    coordinator.state.always_on_power_w_by_circuit["solar"] = 25.0
    coordinator.state.standby_threshold_w_by_circuit["solar"] = 8.0
    coordinator.state.standby_status_by_circuit["solar"] = "standby"
    coordinator.state.always_on_limit_usage_by_circuit["solar"] = 120.0
    coordinator.state.standby_evidence_by_circuit["solar"] = {"status": "standby"}

    await coordinator.async_process_update()

    assert "solar" not in coordinator.state.always_on_power_w_by_circuit
    assert "solar" not in coordinator.state.standby_threshold_w_by_circuit
    assert "solar" not in coordinator.state.standby_status_by_circuit
    assert "solar" not in coordinator.state.always_on_limit_usage_by_circuit
    assert "solar" not in coordinator.state.standby_evidence_by_circuit


@pytest.mark.asyncio
async def test_runtime_persists_standby_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office",
                    "name": "Office",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_standby_settings(
        "office",
        window_hours=48,
        standby_threshold_w=10.0,
        always_on_alert_w=30.0,
    )

    assert saved
    assert coordinator.store_data.standby_settings_by_circuit["office"] == {
        "window_hours": 48,
        "standby_threshold_w": 10.0,
        "always_on_alert_w": 30.0,
    }


@pytest.mark.asyncio
async def test_runtime_compares_utility_to_configured_mains_energy_and_notifies(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)
    holder = {"time": now}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_power": "1000",
                "sensor.opower_current_bill_usage": "120",
                "sensor.panel_import_energy": "135",
            }
            units = {
                "sensor.mains_power": "W",
                "sensor.opower_current_bill_usage": "kWh",
                "sensor.panel_import_energy": "kWh",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": units[entity_id]},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("mains", now),
            baselines=_learned_real_power_baselines("mains", 1000.0),
            energy_usage_by_circuit=_completed_energy_learning_history("mains", now),
            utility_comparison_settings_by_circuit={
                "mains": {
                    "utility_energy_entity": "sensor.opower_current_bill_usage",
                    "measured_energy_entities": ["sensor.panel_import_energy"],
                    "tolerance_percent": 10.0,
                }
            },
        ),
        now_fn=lambda: holder["time"],
    )

    coordinator.state.learning_by_circuit["mains"] = False
    for offset in range(3):
        holder["time"] = now + timedelta(minutes=offset)
        await coordinator.async_process_update()

    assert notifications
    alert = notifications[0]
    assert alert.feature == "utility_energy_mismatch"
    assert alert.repeated_count == 3
    assert alert.observed_value == 135.0
    assert alert.baseline_value == 120.0
    assert alert.change_ratio == 0.125
    assert "Utility comparison mismatch" in alert.message
    assert "Mains measured 135 kWh" in alert.message
    assert coordinator.state.utility_comparison_status_by_circuit["mains"] == (
        "mismatch"
    )
    assert (
        coordinator.state.utility_comparison_difference_kwh_by_circuit["mains"] == 15.0
    )
    assert (
        coordinator.state.utility_comparison_difference_percent_by_circuit["mains"]
        == 12.5
    )
    assert coordinator.state.utility_comparison_evidence_by_circuit["mains"] == {
        "status": "mismatch",
        "utility_energy_entity": "sensor.opower_current_bill_usage",
        "utility_statistic_id": "",
        "utility_source_id": "sensor.opower_current_bill_usage",
        "utility_source_type": "entity",
        "utility_statistic_period": "day",
        "measured_energy_entities": ["sensor.panel_import_energy"],
        "comparison_source": "explicit_entities",
        "measured_source_type": "entity_state",
        "period_start": None,
        "period_end": None,
        "utility_data_lag_hours": None,
        "utility_kwh": 120.0,
        "measured_kwh": 135.0,
        "difference_kwh": 15.0,
        "difference_percent": 12.5,
        "absolute_difference_percent": 12.5,
        "tolerance_percent": 10.0,
    }


@pytest.mark.asyncio
async def test_runtime_sums_circuit_energy_when_measured_entities_omitted() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_power": "1000",
                "sensor.opower_current_bill_usage": "50",
                "sensor.fridge_energy": "20",
                "sensor.hvac_energy": "42",
                "sensor.solar_energy": "100",
            }
            units = {
                "sensor.mains_power": "W",
                "sensor.opower_current_bill_usage": "kWh",
                "sensor.fridge_energy": "kWh",
                "sensor.hvac_energy": "kWh",
                "sensor.solar_energy": "kWh",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": units[entity_id]},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_energy", "role": "energy"},
                    ],
                },
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_energy", "role": "energy"},
                    ],
                },
                {
                    "circuit_id": "solar",
                    "name": "Solar",
                    "mode": "single_phase",
                    "appliance_profile": "solar_inverter",
                    "sensors": [
                        {"entity_id": "sensor.solar_energy", "role": "energy"},
                    ],
                },
            ],
        },
        store_data=FeatureStoreData(
            utility_comparison_settings_by_circuit={
                "mains": {
                    "utility_energy_entity": "sensor.opower_current_bill_usage",
                    "tolerance_percent": 10.0,
                }
            }
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.utility_comparison_status_by_circuit["mains"] == (
        "mismatch"
    )
    assert (
        coordinator.state.utility_comparison_difference_kwh_by_circuit["mains"] == 12.0
    )
    assert (
        coordinator.state.utility_comparison_difference_percent_by_circuit["mains"]
        == 24.0
    )
    assert coordinator.state.utility_comparison_evidence_by_circuit["mains"] == {
        "status": "mismatch",
        "utility_energy_entity": "sensor.opower_current_bill_usage",
        "utility_statistic_id": "",
        "utility_source_id": "sensor.opower_current_bill_usage",
        "utility_source_type": "entity",
        "utility_statistic_period": "day",
        "measured_energy_entities": [
            "sensor.fridge_energy",
            "sensor.hvac_energy",
        ],
        "comparison_source": "circuit_energy_sum",
        "measured_source_type": "entity_state",
        "period_start": None,
        "period_end": None,
        "utility_data_lag_hours": None,
        "utility_kwh": 50.0,
        "measured_kwh": 62.0,
        "difference_kwh": 12.0,
        "difference_percent": 24.0,
        "absolute_difference_percent": 24.0,
        "tolerance_percent": 10.0,
    }


@pytest.mark.asyncio
async def test_runtime_compares_opower_statistics_with_measured_mains_statistics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 5, 0, 0, tzinfo=UTC)
    period_start = datetime(2026, 6, 2, 0, 0, tzinfo=UTC)
    period_end = datetime(2026, 6, 3, 0, 0, tzinfo=UTC)
    calls: list[dict[str, object]] = []

    def timestamp_ms(value: datetime) -> int:
        return int(value.timestamp() * 1000)

    def fake_statistics_during_period(
        hass: object,
        start_time: datetime,
        end_time: datetime | None,
        statistic_ids: set[str],
        period: str,
        units: dict[str, str],
        types: set[str],
    ) -> dict[str, list[dict[str, float]]]:
        del hass
        calls.append(
            {
                "start_time": start_time,
                "end_time": end_time,
                "statistic_ids": statistic_ids,
                "period": period,
                "units": units,
                "types": types,
            }
        )
        if statistic_ids == {"opower:utility_elec_consumption"}:
            return {
                "opower:utility_elec_consumption": [
                    {
                        "start": timestamp_ms(
                            datetime(2026, 6, 1, 0, 0, tzinfo=UTC),
                        ),
                        "end": timestamp_ms(period_start),
                        "change": 29.0,
                    },
                    {
                        "start": timestamp_ms(period_start),
                        "end": timestamp_ms(period_end),
                        "change": 30.0,
                    },
                ]
            }
        if statistic_ids == {"sensor.mains_import_energy"}:
            assert start_time == period_start
            assert end_time == period_end
            return {
                "sensor.mains_import_energy": [
                    {
                        "start": timestamp_ms(period_start),
                        "end": timestamp_ms(period_end),
                        "change": 36.0,
                    }
                ]
            }
        return {}

    monkeypatch.setattr(
        coordinator_module,
        "_ha_statistics_during_period",
        fake_statistics_during_period,
        raising=False,
    )

    class FakeRecorder:
        async def async_add_executor_job(self, target, *args):
            return target(*args)

    monkeypatch.setattr(
        coordinator_module,
        "_ha_recorder_get_instance",
        lambda hass: FakeRecorder(),
        raising=False,
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.mains_power"
            return SimpleNamespace(
                state="1000",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
            ],
        },
        store_data=FeatureStoreData(
            utility_comparison_settings_by_circuit={
                "mains": {
                    "utility_statistic_id": "opower:utility_elec_consumption",
                    "utility_source_type": "statistics",
                    "measured_energy_entities": ["sensor.mains_import_energy"],
                    "tolerance_percent": 10.0,
                }
            }
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert calls[0]["statistic_ids"] == {"opower:utility_elec_consumption"}
    assert calls[0]["period"] == "day"
    assert calls[1]["statistic_ids"] == {"sensor.mains_import_energy"}
    assert coordinator.state.utility_comparison_status_by_circuit["mains"] == (
        "mismatch"
    )
    assert (
        coordinator.state.utility_comparison_difference_kwh_by_circuit["mains"] == 6.0
    )
    assert (
        coordinator.state.utility_comparison_difference_percent_by_circuit["mains"]
        == 20.0
    )
    assert coordinator.state.utility_comparison_evidence_by_circuit["mains"] == {
        "status": "mismatch",
        "utility_energy_entity": "",
        "utility_statistic_id": "opower:utility_elec_consumption",
        "utility_source_id": "opower:utility_elec_consumption",
        "utility_source_type": "statistics",
        "utility_statistic_period": "day",
        "measured_energy_entities": ["sensor.mains_import_energy"],
        "comparison_source": "explicit_entities",
        "measured_source_type": "statistics",
        "period_start": "2026-06-02T00:00:00+00:00",
        "period_end": "2026-06-03T00:00:00+00:00",
        "utility_data_lag_hours": 48.0,
        "utility_kwh": 30.0,
        "measured_kwh": 36.0,
        "difference_kwh": 6.0,
        "difference_percent": 20.0,
        "absolute_difference_percent": 20.0,
        "tolerance_percent": 10.0,
    }


@pytest.mark.asyncio
async def test_runtime_compares_opower_statistics_with_configured_circuit_sum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 5, 0, 0, tzinfo=UTC)
    period_start = datetime(2026, 6, 2, 0, 0, tzinfo=UTC)
    period_end = datetime(2026, 6, 3, 0, 0, tzinfo=UTC)
    measured_statistic_ids: list[set[str]] = []

    def timestamp_ms(value: datetime) -> int:
        return int(value.timestamp() * 1000)

    def fake_statistics_during_period(
        hass: object,
        start_time: datetime,
        end_time: datetime | None,
        statistic_ids: set[str],
        period: str,
        units: dict[str, str],
        types: set[str],
    ) -> dict[str, list[dict[str, float]]]:
        del hass, period, units, types
        if statistic_ids == {"opower:utility_elec_consumption"}:
            return {
                "opower:utility_elec_consumption": [
                    {
                        "start": timestamp_ms(period_start),
                        "end": timestamp_ms(period_end),
                        "change": 50.0,
                    }
                ]
            }
        measured_statistic_ids.append(statistic_ids)
        assert start_time == period_start
        assert end_time == period_end
        return {
            "sensor.fridge_energy": [
                {
                    "start": timestamp_ms(period_start),
                    "end": timestamp_ms(period_end),
                    "change": 20.0,
                }
            ],
            "sensor.hvac_energy": [
                {
                    "start": timestamp_ms(period_start),
                    "end": timestamp_ms(period_end),
                    "change": 32.0,
                }
            ],
        }

    monkeypatch.setattr(
        coordinator_module,
        "_ha_statistics_during_period",
        fake_statistics_during_period,
        raising=False,
    )

    class FakeRecorder:
        async def async_add_executor_job(self, target, *args):
            return target(*args)

    monkeypatch.setattr(
        coordinator_module,
        "_ha_recorder_get_instance",
        lambda hass: FakeRecorder(),
        raising=False,
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mains_power": "1000",
                "sensor.fridge_energy": "20",
                "sensor.hvac_energy": "32",
                "sensor.solar_energy": "100",
            }
            units = {
                "sensor.mains_power": "W",
                "sensor.fridge_energy": "kWh",
                "sensor.hvac_energy": "kWh",
                "sensor.solar_energy": "kWh",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": units[entity_id]},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_energy", "role": "energy"},
                    ],
                },
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "sensors": [
                        {"entity_id": "sensor.hvac_energy", "role": "energy"},
                    ],
                },
                {
                    "circuit_id": "solar",
                    "name": "Solar",
                    "mode": "single_phase",
                    "appliance_profile": "solar_inverter",
                    "sensors": [
                        {"entity_id": "sensor.solar_energy", "role": "energy"},
                    ],
                },
            ],
        },
        store_data=FeatureStoreData(
            utility_comparison_settings_by_circuit={
                "mains": {
                    "utility_statistic_id": "opower:utility_elec_consumption",
                    "utility_source_type": "statistics",
                    "tolerance_percent": 10.0,
                }
            }
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert measured_statistic_ids == [{"sensor.fridge_energy", "sensor.hvac_energy"}]
    assert coordinator.state.utility_comparison_status_by_circuit["mains"] == (
        "tracking"
    )
    assert coordinator.state.utility_comparison_evidence_by_circuit["mains"][
        "measured_energy_entities"
    ] == ["sensor.fridge_energy", "sensor.hvac_energy"]
    assert (
        coordinator.state.utility_comparison_evidence_by_circuit["mains"][
            "comparison_source"
        ]
        == "circuit_energy_sum"
    )
    assert (
        coordinator.state.utility_comparison_evidence_by_circuit["mains"][
            "measured_source_type"
        ]
        == "statistics"
    )
    assert (
        coordinator.state.utility_comparison_difference_kwh_by_circuit["mains"] == 2.0
    )


@pytest.mark.asyncio
async def test_runtime_handles_unavailable_recorder_statistics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 5, 0, 0, tzinfo=UTC)

    def broken_statistics_during_period(*args, **kwargs):
        raise RuntimeError("recorder is not available")

    monkeypatch.setattr(
        coordinator_module,
        "_ha_statistics_during_period",
        broken_statistics_during_period,
        raising=False,
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.mains_power"
            return SimpleNamespace(
                state="1000",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
            ],
        },
        store_data=FeatureStoreData(
            utility_comparison_settings_by_circuit={
                "mains": {
                    "utility_statistic_id": "opower:utility_elec_consumption",
                    "utility_source_type": "statistics",
                    "measured_energy_entities": ["sensor.mains_import_energy"],
                    "tolerance_percent": 10.0,
                }
            }
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.utility_comparison_status_by_circuit["mains"] == (
        "missing_utility"
    )
    assert (
        coordinator.state.utility_comparison_evidence_by_circuit["mains"][
            "utility_source_type"
        ]
        == "statistics"
    )


@pytest.mark.asyncio
async def test_recorder_statistics_use_recorder_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 5, 0, 0, tzinfo=UTC)
    recorder_jobs: list[tuple[object, tuple[object, ...]]] = []

    def fake_statistics_during_period(
        hass: object,
        start_time: datetime,
        end_time: datetime | None,
        statistic_ids: set[str],
        period: str,
        units: dict[str, str],
        types: set[str],
    ) -> dict[str, list[dict[str, float]]]:
        del hass, start_time, end_time, statistic_ids, period, units, types
        return {"sensor.energy": [{"sum": 12.3}]}

    class FakeRecorder:
        async def async_add_executor_job(self, target, *args):
            recorder_jobs.append((target, args))
            return target(*args)

    def fake_get_instance(hass: object) -> FakeRecorder:
        del hass
        return FakeRecorder()

    monkeypatch.setattr(
        coordinator_module,
        "_ha_statistics_during_period",
        fake_statistics_during_period,
        raising=False,
    )
    monkeypatch.setattr(
        coordinator_module,
        "_ha_recorder_get_instance",
        fake_get_instance,
        raising=False,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}),
        entry_data={CONF_CIRCUITS: []},
        now_fn=lambda: now,
    )

    utility_sources = coordinator.utility_energy_sources
    statistics = await utility_sources.recorder_statistics_during_period(
        statistic_ids={"sensor.energy"},
        start_time=now - timedelta(days=1),
        end_time=now,
        period="day",
    )

    assert recorder_jobs
    target, args = recorder_jobs[0]
    assert target is fake_statistics_during_period
    assert args == (
        coordinator.hass,
        now - timedelta(days=1),
        now,
        {"sensor.energy"},
        "day",
        {"energy": "kWh"},
        {"change", "sum", "state"},
    )
    assert statistics == {"sensor.energy": [{"sum": 12.3}]}


@pytest.mark.asyncio
async def test_recorder_statistics_skip_generic_executor_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 5, 0, 0, tzinfo=UTC)
    generic_jobs: list[object] = []
    statistics_calls = 0

    def fake_statistics_during_period(*args, **kwargs):
        nonlocal statistics_calls
        del args, kwargs
        statistics_calls += 1
        return {"sensor.energy": [{"sum": 12.3}]}

    async def async_add_executor_job(target, *args):
        generic_jobs.append(target)
        return target(*args)

    monkeypatch.setattr(
        coordinator_module,
        "_ha_statistics_during_period",
        fake_statistics_during_period,
        raising=False,
    )
    monkeypatch.setattr(
        coordinator_module,
        "_ha_recorder_get_instance",
        lambda hass: None,
        raising=False,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(data={}, async_add_executor_job=async_add_executor_job),
        entry_data={CONF_CIRCUITS: []},
        now_fn=lambda: now,
    )

    utility_sources = coordinator.utility_energy_sources
    statistics = await utility_sources.recorder_statistics_during_period(
        statistic_ids={"sensor.energy"},
        start_time=now - timedelta(days=1),
        end_time=now,
        period="day",
    )

    assert statistics == {}
    assert generic_jobs == []
    assert statistics_calls == 0


@pytest.mark.asyncio
async def test_runtime_utility_comparison_setup_issue_creates_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 5, 0, 0, tzinfo=UTC)
    issues: list[tuple[str, str]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        issues.append((circuit_id, problem))

    def broken_statistics_during_period(*args, **kwargs):
        raise RuntimeError("recorder is not available")

    monkeypatch.setattr(
        coordinator_module,
        "_ha_statistics_during_period",
        broken_statistics_during_period,
        raising=False,
    )
    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.mains_power"
            return SimpleNamespace(
                state="1000",
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "power_flow": "mains_net",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"},
                    ],
                },
            ],
        },
        store_data=FeatureStoreData(
            utility_comparison_settings_by_circuit={
                "mains": {
                    "utility_statistic_id": "opower:utility_elec_consumption",
                    "utility_source_type": "statistics",
                    "measured_energy_entities": ["sensor.mains_import_energy"],
                    "tolerance_percent": 10.0,
                }
            }
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert ("mains", "utility_comparison_missing_utility_source") in issues


@pytest.mark.asyncio
async def test_runtime_utility_comparison_missing_measured_creates_specific_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    created: list[tuple[str, str, dict[str, str]]] = []

    async def fake_issue(
        hass,
        circuit_id,
        problem,
        severity=Severity.WARNING,
        **kwargs,
    ) -> None:
        created.append((circuit_id, problem, kwargs["data"]))

    monkeypatch.setattr(
        repairs,
        "async_create_circuit_issue",
        fake_issue,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 5, 0, 0, tzinfo=UTC),
    )
    coordinator.state.utility_comparison_status_by_circuit["mains"] = "missing_measured"
    coordinator.store_data.utility_comparison_settings_by_circuit["mains"] = {
        "utility_energy_entity": "sensor.utility_kwh",
    }

    await coordinator._sync_setup_health_repairs("mains")

    assert created == [
        (
            "mains",
            "utility_comparison_missing_measured_source",
            {
                "circuit_name": "Mains",
                "reason": (
                    "Utility comparison is enabled, but measured kWh has no data."
                ),
                "recommended_action": "Add measured kWh source for Mains",
                "source_entities": [],
            },
        )
    ]


@pytest.mark.asyncio
async def test_runtime_utility_comparison_setup_repair_clears_when_tracking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    deleted: list[tuple[str, str]] = []

    async def fake_delete(hass, circuit_id, problem, *, entry_id) -> None:
        deleted.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_delete_circuit_issue",
        fake_delete,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [
                        {"entity_id": "sensor.mains_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 5, 0, 0, tzinfo=UTC),
    )
    coordinator._active_repair_issues.update(
        {
            ("mains", "utility_comparison_source_mismatch"),
            ("mains", "utility_comparison_missing_utility_source"),
            ("mains", "utility_comparison_missing_measured_source"),
        }
    )
    coordinator.state.utility_comparison_status_by_circuit["mains"] = "tracking"

    await coordinator._sync_setup_health_repairs("mains")

    assert deleted == [
        ("mains", "utility_comparison_missing_measured_source"),
        ("mains", "utility_comparison_missing_utility_source"),
        ("mains", "utility_comparison_source_mismatch"),
    ]


@pytest.mark.asyncio
async def test_runtime_setup_health_repair_clears_after_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    deleted: list[tuple[str, str]] = []

    async def fake_delete(hass, circuit_id, problem, *, entry_id) -> None:
        del hass
        deleted.append((circuit_id, problem))

    monkeypatch.setattr(
        repairs,
        "async_delete_circuit_issue",
        fake_delete,
    )
    monkeypatch.setattr(
        repairs,
        "existing_circuit_problem_issues",
        lambda hass, circuit_id, problems, *, entry_id: {
            ("fridge", "missing_electrical_metrics"),
            ("fridge", "missing_energy_source"),
        },
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"}
                    ],
                }
            ]
        },
        now_fn=lambda: datetime(2026, 6, 5, 0, 0, tzinfo=UTC),
    )
    coordinator.state.energy_dashboard_status_by_circuit["fridge"] = "ready"

    await coordinator._sync_setup_health_repairs("fridge")

    assert deleted == [
        ("fridge", "missing_electrical_metrics"),
        ("fridge", "missing_energy_source"),
    ]


@pytest.mark.asyncio
async def test_runtime_persists_utility_comparison_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mains",
                    "name": "Mains",
                    "mode": "mains_nilm",
                    "appliance_profile": "mains_nilm",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_utility_comparison_settings(
        "mains",
        utility_energy_entity="sensor.opower_current_bill_usage",
        utility_statistic_id="opower:utility_elec_consumption",
        utility_source_type="auto",
        utility_statistic_period="day",
        measured_energy_entities=["sensor.panel_import_energy"],
        tolerance_percent=8.5,
    )

    assert saved
    assert coordinator.store_data.utility_comparison_settings_by_circuit["mains"] == {
        "utility_energy_entity": "sensor.opower_current_bill_usage",
        "utility_statistic_id": "opower:utility_elec_consumption",
        "utility_source_type": "auto",
        "utility_statistic_period": "day",
        "measured_energy_entities": ["sensor.panel_import_energy"],
        "tolerance_percent": 8.5,
    }


def test_standby_settings_default_to_two_day_low_watermark_window() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "office",
                    "name": "Office",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [],
                }
            ],
        },
    )

    settings = coordinator.processor_runtime.standby_settings_for_config(
        coordinator.circuit_configs[0],
        "office",
    )

    assert settings.window_hours == 48


@pytest.mark.asyncio
async def test_runtime_tracks_billing_cycle_and_notifies_budget(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 10, 18, 0, tzinfo=UTC)
    holder = {"time": now, "energy": 200.0}
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            if entity_id == "sensor.fridge_power":
                return SimpleNamespace(
                    state="100",
                    attributes={"unit_of_measurement": "W"},
                    last_updated=holder["time"],
                )
            assert entity_id == "sensor.fridge_energy"
            return SimpleNamespace(
                state=str(holder["energy"]),
                attributes={"unit_of_measurement": "kWh"},
                last_updated=holder["time"],
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "billing_cycle_start_day": 1,
                    "billing_cycle_budget_kwh": 250.0,
                    "billing_cycle_budget_alert_ratio": 1.0,
                    "billing_cycle_min_elapsed_days": 3,
                    "sensors": [
                        {"entity_id": "sensor.fridge_power", "role": "real_power"},
                        {"entity_id": "sensor.fridge_energy", "role": "energy"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            events=_completed_learning_events("fridge", now),
            baselines=_learned_real_power_baselines("fridge", 100.0),
            energy_usage_by_circuit=_completed_energy_learning_history(
                "fridge", now, last_energy_kwh=190.0
            ),
            billing_by_circuit={
                "fridge": {
                    "cycle_start": "2026-06-01",
                    "cycle_end": "2026-07-01",
                    "cycle_usage_kwh": 90.0,
                    "last_energy_kwh": 190.0,
                    "last_sample_at": "2026-06-10T00:00:00+00:00",
                }
            },
        ),
        now_fn=lambda: holder["time"],
    )

    for hour in (18, 19, 20):
        holder["time"] = datetime(2026, 6, 10, hour, 0, tzinfo=UTC)
        await coordinator.async_process_update()

    assert len(notifications) == 1
    alert = notifications[0]
    assert alert.feature == "billing_cycle_budget"
    assert "Fridge is projected to use 300 kWh" in alert.message
    assert "configured 250 kWh billing-cycle budget" in alert.message
    assert coordinator.state.billing_cycle_usage_kwh_by_circuit["fridge"] == 100.0
    assert coordinator.state.billing_cycle_forecast_kwh_by_circuit["fridge"] == 300.0
    assert coordinator.state.billing_cycle_budget_usage_by_circuit["fridge"] == 40.0
    assert (
        coordinator.state.billing_cycle_status_by_circuit["fridge"]
        == "projected_over_budget"
    )


@pytest.mark.asyncio
async def test_runtime_persists_billing_cycle_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_billing_cycle_settings(
        "fridge",
        cycle_start_day=15,
        budget_kwh=300.0,
        budget_alert_ratio=0.9,
    )

    assert saved
    assert coordinator.store_data.billing_settings_by_circuit["fridge"] == {
        "cycle_start_day": 15,
        "budget_kwh": 300.0,
        "budget_alert_ratio": 0.9,
    }


@pytest.mark.asyncio
async def test_runtime_tracks_time_of_use_cost() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 8, 18, 0, tzinfo=UTC)

    class FakeStates:
        def get(self, entity_id: str):
            assert entity_id == "sensor.hvac_energy"
            return SimpleNamespace(
                state="104",
                attributes={"unit_of_measurement": "kWh"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "hvac",
                    "name": "HVAC",
                    "mode": "dual_phase",
                    "appliance_profile": "hvac",
                    "cost_cycle_start_day": 1,
                    "default_rate_per_kwh": 0.10,
                    "sensors": [
                        {"entity_id": "sensor.hvac_energy", "role": "energy"},
                    ],
                }
            ],
        },
        store_data=FeatureStoreData(
            cost_settings_by_circuit={
                "__global__": {
                    "tou_rate_per_kwh": 0.30,
                    "tou_start": "17:00",
                    "tou_end": "21:00",
                    "tou_weekdays": "0,1,2,3,4",
                    "tou_name": "Peak",
                }
            },
            cost_by_circuit={
                "hvac": {
                    "cycle_start": "2026-06-01",
                    "cycle_end": "2026-07-01",
                    "cycle_cost": 5.0,
                    "last_energy_kwh": 100.0,
                    "last_sample_at": "2026-06-08T16:30:00+00:00",
                }
            },
        ),
        now_fn=lambda: now,
    )

    await coordinator.async_process_update()

    assert coordinator.state.cost_current_rate_by_circuit["hvac"] == 0.30
    assert coordinator.state.cost_cycle_by_circuit["hvac"] == 5.0
    assert coordinator.state.cost_cycle_forecast_by_circuit["hvac"] == 18.75
    assert coordinator.state.cost_cycle_status_by_circuit["hvac"] == "unavailable"
    assert coordinator.state.cost_status_by_circuit["hvac"] == "tou_peak"
    assert coordinator.state.cost_evidence_by_circuit["hvac"]["active_rate_name"] == (
        "Peak"
    )


@pytest.mark.asyncio
async def test_runtime_persists_cost_settings() -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    saved: list[FeatureStoreData] = []

    class FakeStore:
        data: FeatureStoreData | None = None

        async def async_save(self) -> None:
            assert self.data is not None
            saved.append(self.data)

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=SimpleNamespace(get=lambda entity_id: None), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "fridge",
                    "name": "Fridge",
                    "mode": "single_phase",
                    "appliance_profile": "refrigerator",
                    "sensors": [],
                }
            ],
        },
        store=FakeStore(),
    )

    await coordinator.async_set_cost_settings(
        "fridge",
        cycle_start_day=1,
    )

    assert saved
    assert coordinator.store_data.cost_settings_by_circuit["fridge"] == {
        "cycle_start_day": 1,
    }


@pytest.mark.asyncio
async def test_runtime_mixed_circuit_suppresses_power_quality_notification(
    monkeypatch,
) -> None:
    from custom_components.circuitsetup_energy_analyzer import (
        coordinator as coordinator_module,
    )

    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    notifications: list[AlertEvidence] = []

    async def fake_notification(hass, alert, **kwargs) -> None:
        notifications.append(alert)

    monkeypatch.setattr(
        notifications_module, "async_create_alert_notification", fake_notification
    )

    class FakeStates:
        def get(self, entity_id: str):
            values = {
                "sensor.mixed_power": "170",
                "sensor.mixed_var": "90",
            }
            return SimpleNamespace(
                state=values[entity_id],
                attributes={"unit_of_measurement": "W"},
                last_updated=now,
            )

    coordinator = coordinator_module.EnergyAnalyzerCoordinator(
        SimpleNamespace(states=FakeStates(), data={}),
        entry_data={
            CONF_CIRCUITS: [
                {
                    "circuit_id": "mixed",
                    "name": "Kitchen Mixed",
                    "mode": "mixed",
                    "appliance_profile": "mixed",
                    "sensors": [
                        {"entity_id": "sensor.mixed_power", "role": "real_power"},
                        {"entity_id": "sensor.mixed_var", "role": "reactive_power"},
                    ],
                }
            ],
        },
        options={CONF_SENSITIVITY: "sensitive"},
        store_data=FeatureStoreData(
            events=[
                CircuitEvent(
                    timestamp=now - timedelta(hours=index + 1),
                    circuit_id="mixed",
                    event_type=EventType.START,
                )
                for index in range(20)
            ],
            baselines={
                "mixed:real_power": BaselineStats(
                    "real_power", 20, 100.0, 5.0, 90.0, 110.0, 1.0
                ),
                "mixed:reactive_power": BaselineStats(
                    "reactive_power", 20, 80.0, 10.0, 65.0, 95.0, 1.0
                ),
            },
        ),
        now_fn=lambda: now,
    )

    for _ in range(3):
        await coordinator.async_process_update()

    assert notifications == []
    assert coordinator.state.active_alerts_by_circuit.get("mixed", []) == []
    assert "mixed" not in coordinator.state.power_quality_score_by_circuit
    assert "mixed" not in coordinator.state.power_quality_evidence_by_circuit
