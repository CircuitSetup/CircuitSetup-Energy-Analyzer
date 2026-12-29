from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.circuitsetup_energy_analyzer.appliance_notifications import (
    alert_notification_category,
)
from custom_components.circuitsetup_energy_analyzer.managers import (
    notification_controller,
)
from custom_components.circuitsetup_energy_analyzer.models import (
    AlertEvidence,
    CircuitEvent,
    EventType,
    Severity,
)
from custom_components.circuitsetup_energy_analyzer.notifications import (
    alert_notification_message,
    notification_id_for_alert,
)


def test_nilm_finished_notifications_respect_the_default_opt_out() -> None:
    """Do not turn on routine NILM completion notifications implicitly."""
    now = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        store_data=SimpleNamespace(
            appliance_notification_preferences={},
            notification_delivery_state={},
            settings_recommendation_notification_episode_key=(),
        ),
    )
    controller = notification_controller.NotificationController(coordinator)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="hvac_2",
        severity=Severity.INFO,
        message="Condensate Pump 2: a detected estimated run ended.",
        feature="nilm_appliance_finished",
        features={
            "source_type": "nilm_estimate",
            "appliance_key": "nilm:condensate-pump-2",
            "notification_type": "finished",
            "confidence": 1.0,
        },
    )

    decision, appliance_key, category = controller._delivery_decision(alert)

    assert decision.action == "suppress"
    assert decision.reason == "category_disabled"
    assert appliance_key == "nilm:condensate-pump-2"
    assert category == "finished_running"


@pytest.mark.asyncio
async def test_dismiss_circuit_alerts_prunes_delivery_queues(monkeypatch) -> None:
    now = datetime(2026, 7, 31, tzinfo=UTC)
    target = AlertEvidence(now, "fridge", Severity.WARNING, "cycle", feature="cycle")
    aggregate = AlertEvidence(
        now, "fridge", Severity.WARNING, "capacity", feature="circuit_capacity"
    )
    other = AlertEvidence(now, "washer", Severity.WARNING, "cycle", feature="cycle")
    target_id = notification_id_for_alert(target)
    other_id = notification_id_for_alert(other)
    aggregate_id = notification_id_for_alert(aggregate)
    dirty = []
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(),
        store_data=SimpleNamespace(
            alerts=[target, aggregate, other],
            settings_recommendation_notification_episode_key=(),
            notification_delivery_state={
                "deferred": [
                    {"alert_id": target_id}, {"alert_id": aggregate_id},
                    {"alert_id": other_id},
                ],
                "daily": [{"alert_id": target_id}, {"alert_id": aggregate_id}],
                "weekly": [{"alert_id": target_id}, {"alert_id": aggregate_id}],
                "summary_recovery_alert_ids": [target_id, aggregate_id],
            },
        ),
        state=SimpleNamespace(active_alerts_by_circuit={}),
        store_persistence=SimpleNamespace(mark_dirty=lambda: dirty.append(True)),
    )
    controller = notification_controller.NotificationController(coordinator)
    monkeypatch.setattr(controller, "async_dismiss_alert_notification", AsyncMock())

    await controller.async_dismiss_circuit_alert_notifications("fridge")

    assert coordinator.store_data.notification_delivery_state == {
        "deferred": [{"alert_id": aggregate_id}, {"alert_id": other_id}],
        "daily": [{"alert_id": aggregate_id}],
        "weekly": [{"alert_id": aggregate_id}],
        "summary_recovery_alert_ids": [aggregate_id],
    }
    assert dirty == [True]


@pytest.mark.asyncio
async def test_learning_completion_lifecycle_is_opt_in_and_once_per_epoch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)
    clock = {"now": now}
    created: list[AlertEvidence] = []

    async def create_notification(hass, alert, *, config=None, entry_id=None) -> None:
        del hass, config
        assert entry_id == "second"
        created.append(alert)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    coordinator = SimpleNamespace(
        entry_id="second",
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: clock["now"],
        state=SimpleNamespace(
            learning_by_circuit={"fridge": False},
            energy_usage_evidence_by_circuit={},
        ),
        circuit_registry=SimpleNamespace(
            config_for_circuit=lambda circuit_id: SimpleNamespace(name="Fridge"),
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={
                "circuit:fridge": {"lifecycle_update": True},
            },
            notification_delivery_state={},
            learning_started_at_by_circuit={
                "fridge": "2026-07-20T12:00:00+00:00",
            },
            alerts=[],
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_learning_transitions({"fridge": True}, now)
    await controller.async_notify_learning_transitions(
        {"fridge": False},
        now + timedelta(minutes=1),
    )
    next_epoch = "2026-08-01T12:00:00+00:00"
    coordinator.store_data.learning_started_at_by_circuit["fridge"] = next_epoch
    clock["now"] = now + timedelta(days=4)
    await controller.async_notify_learning_transitions(
        {"fridge": True},
        clock["now"],
    )

    assert [alert.feature for alert in created] == [
        "learning_completed",
        "learning_completed",
    ]
    assert [alert.feature for alert in coordinator.store_data.alerts] == [
        "learning_completed",
        "learning_completed",
    ]
    assert coordinator.store_data.notification_delivery_state[
        "lifecycle_episodes"
    ] == [f"fridge|learning_completed:{next_epoch}"]
    message = alert_notification_message(
        coordinator.store_data.alerts[0],
        config=SimpleNamespace(name="Fridge"),
    )
    assert "Open appliance evidence" in message
    assert "Observed value" not in message
    assert "Repeated observations" not in message


@pytest.mark.asyncio
async def test_natural_alert_resolution_emits_one_lifecycle_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)
    active_alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Fridge runtime changed.",
        feature="run_cycle_duration_s",
    )
    companion_alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Fridge source quality changed.",
        feature="metric_consistency",
    )
    simultaneous_alert = AlertEvidence(
        timestamp=now + timedelta(seconds=30),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Fridge context changed.",
        feature="water_flow_correlation",
    )
    user_dismissed_alert = AlertEvidence(
        timestamp=now + timedelta(minutes=1),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Fridge energy changed.",
        feature="daily_energy_usage_spike",
    )
    maintenance_suppressed_alert = AlertEvidence(
        timestamp=now + timedelta(minutes=2),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Fridge demand changed.",
        feature="demand_limit",
    )
    unprocessed_alert = AlertEvidence(
        timestamp=now + timedelta(minutes=3),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Fridge electrical behavior changed.",
        feature="power_factor_shift_under_load",
    )
    finished_alert = AlertEvidence(
        timestamp=now + timedelta(minutes=4),
        circuit_id="fridge",
        severity=Severity.INFO,
        message="Fridge finished running.",
        feature="finished_running",
        features={"notification_type": "finished_running"},
    )
    created: list[AlertEvidence] = []
    dismissed: list[str] = []
    paused: set[str] = set()

    async def create_notification(hass, alert, *, config=None, entry_id=None) -> None:
        del hass, config
        created.append(alert)

    async def dismiss_notification(hass, notification_id: str) -> None:
        del hass
        dismissed.append(notification_id)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    monkeypatch.setattr(
        notification_controller.notifications,
        "async_dismiss_persistent_notification",
        dismiss_notification,
    )
    state = SimpleNamespace(
        learning_by_circuit={"fridge": False},
        energy_usage_evidence_by_circuit={},
        active_alerts_by_circuit={"fridge": [active_alert, companion_alert]},
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=state,
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: circuit_id in paused,
            has_suppressed_alert_feedback=lambda alert: False,
        ),
        circuit_registry=SimpleNamespace(
            config_for_circuit=lambda circuit_id: SimpleNamespace(name="Fridge"),
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={
                "circuit:fridge": {
                    "finished_running": True,
                    "lifecycle_update": True,
                },
            },
            notification_delivery_state={},
            learning_started_at_by_circuit={},
            alerts=[active_alert, companion_alert],
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_alert(active_alert)
    await controller.async_notify_alert(companion_alert)
    state.active_alerts_by_circuit = {"fridge": [companion_alert]}
    await controller.async_sync_alert_notifications()

    assert [alert.feature for alert in coordinator.store_data.alerts].count(
        "alert_recovered"
    ) == 0

    coordinator.store_data.alerts.append(simultaneous_alert)
    state.active_alerts_by_circuit = {
        "fridge": [companion_alert, simultaneous_alert]
    }
    await controller.async_notify_alert(simultaneous_alert)
    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications()

    assert [alert.feature for alert in coordinator.store_data.alerts].count(
        "alert_recovered"
    ) == 1

    coordinator.store_data.alerts.append(user_dismissed_alert)
    state.active_alerts_by_circuit = {"fridge": [user_dismissed_alert]}
    await controller.async_notify_alert(user_dismissed_alert)
    await controller.async_dismiss_alert_notification(
        notification_id_for_alert(user_dismissed_alert)
    )
    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications()

    coordinator.store_data.alerts.append(maintenance_suppressed_alert)
    state.active_alerts_by_circuit = {"fridge": [maintenance_suppressed_alert]}
    paused.clear()
    await controller.async_notify_alert(maintenance_suppressed_alert)
    paused.add("fridge")
    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications()

    paused.clear()
    coordinator.store_data.alerts.append(finished_alert)
    state.active_alerts_by_circuit = {"fridge": [finished_alert]}
    await controller.async_notify_alert(finished_alert)
    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications()

    coordinator.store_data.alerts.append(unprocessed_alert)
    state.active_alerts_by_circuit = {"fridge": [unprocessed_alert]}
    await controller.async_notify_alert(unprocessed_alert)
    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications({"washer"})

    assert notification_id_for_alert(unprocessed_alert) not in dismissed
    assert [alert.feature for alert in coordinator.store_data.alerts].count(
        "alert_recovered"
    ) == 1

    await controller.async_sync_alert_notifications({"fridge"})

    assert sorted(dismissed) == sorted(
        [
            notification_id_for_alert(active_alert),
            notification_id_for_alert(companion_alert),
            notification_id_for_alert(simultaneous_alert),
            notification_id_for_alert(user_dismissed_alert),
            notification_id_for_alert(maintenance_suppressed_alert),
            notification_id_for_alert(finished_alert),
            notification_id_for_alert(unprocessed_alert),
        ]
    )
    assert [alert.feature for alert in created].count("alert_recovered") >= 1
    assert [alert.feature for alert in coordinator.store_data.alerts].count(
        "alert_recovered"
    ) == 2


@pytest.mark.parametrize("delivery_mode", ["daily_summary", "weekly_digest"])
@pytest.mark.asyncio
async def test_summary_alert_resolution_records_lifecycle_recovery(
    delivery_mode: str,
) -> None:
    now = datetime(2026, 7, 28, 12, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Dryer runtime changed.",
        feature="run_cycle_duration_s",
    )
    state = SimpleNamespace(
        learning_by_circuit={"dryer": False},
        energy_usage_evidence_by_circuit={},
        active_alerts_by_circuit={"dryer": [alert]},
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=state,
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: False,
            has_suppressed_alert_feedback=lambda alert: False,
        ),
        circuit_registry=SimpleNamespace(
            config_for_circuit=lambda circuit_id: SimpleNamespace(name="Dryer"),
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={
                "circuit:dryer": {
                    "delivery_mode": delivery_mode,
                    "lifecycle_update": True,
                },
            },
            notification_delivery_state={},
            learning_started_at_by_circuit={},
            alerts=[alert],
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_alert(alert)
    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications({"dryer"})

    assert [item.feature for item in coordinator.store_data.alerts].count(
        "alert_recovered"
    ) == 1


@pytest.mark.asyncio
async def test_nilm_recovery_uses_assignment_identity_and_preferences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 28, 12, tzinfo=UTC)
    alerts = [
        AlertEvidence(
            timestamp=now,
            circuit_id="mains",
            severity=Severity.WARNING,
            message=f"{display_name} energy changed.",
            feature="nilm_unusual_energy",
            features={
                "appliance_key": f"nilm:{assignment_id}",
                "display_name": display_name,
                "source_type": "nilm_estimate",
                "notification_type": "unusual_energy",
                "notification_key": f"{assignment_id}:unusual_energy",
            },
        )
        for assignment_id, display_name in (
            ("dishwasher", "Dishwasher"),
            ("dryer", "Dryer"),
        )
    ]
    created: list[AlertEvidence] = []

    async def create_notification(
        hass, created_alert, *, config=None, entry_id=None
    ) -> None:
        del hass, config
        created.append(created_alert)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    monkeypatch.setattr(
        notification_controller.notifications,
        "async_dismiss_persistent_notification",
        AsyncMock(),
    )
    state = SimpleNamespace(
        learning_by_circuit={"mains": False},
        energy_usage_evidence_by_circuit={},
        active_alerts_by_circuit={"mains": alerts},
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=state,
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: False,
            has_suppressed_alert_feedback=lambda alert: False,
        ),
        circuit_registry=SimpleNamespace(
            config_for_circuit=lambda circuit_id: SimpleNamespace(name="Mains"),
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={
                "nilm:dishwasher": {"lifecycle_update": True},
                "nilm:dryer": {"lifecycle_update": True},
            },
            notification_delivery_state={},
            learning_started_at_by_circuit={},
            alerts=list(alerts),
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    for alert in alerts:
        await controller.async_notify_alert(alert)
    state.active_alerts_by_circuit = {"mains": [alerts[1]]}
    await controller.async_sync_alert_notifications({"mains"})

    first_recoveries = [
        alert for alert in created if alert.feature == "alert_recovered"
    ]
    assert [
        recovery.features["appliance_key"] for recovery in first_recoveries
    ] == ["nilm:dishwasher"]

    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications({"mains"})

    recoveries = [
        alert for alert in created if alert.feature == "alert_recovered"
    ]
    assert {
        recovery.features["appliance_key"]: (
            recovery.features["display_name"],
            recovery.message,
        )
        for recovery in recoveries
    } == {
        "nilm:dishwasher": (
            "Dishwasher",
            "Dishwasher returned to its expected behavior.",
        ),
        "nilm:dryer": (
            "Dryer",
            "Dryer returned to its expected behavior.",
        ),
    }


@pytest.mark.asyncio
async def test_alert_notifications_are_dismissed_when_evidence_is_no_longer_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_alert = AlertEvidence(
        timestamp=datetime(2026, 7, 22, 12, 0, tzinfo=UTC),
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Dryer runtime changed.",
        feature="run_cycle_duration_s",
    )
    resolved_alert = AlertEvidence(
        timestamp=datetime(2026, 7, 22, 11, 0, tzinfo=UTC),
        circuit_id="washer",
        severity=Severity.WARNING,
        message="Washer energy use changed.",
        feature="daily_energy_usage_spike",
    )
    dismissed: list[str] = []

    async def dismiss_notification(hass: object, notification_id: str) -> None:
        del hass
        dismissed.append(notification_id)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_dismiss_persistent_notification",
        dismiss_notification,
        raising=False,
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(),
        state=SimpleNamespace(
            active_alerts_by_circuit={"dryer": [active_alert]},
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            alerts=[resolved_alert, active_alert],
        ),
    )
    controller = notification_controller.NotificationController(coordinator)
    controller.notified_alert_ids.update(
        {
            notification_id_for_alert(resolved_alert),
            notification_id_for_alert(active_alert),
        }
    )

    await controller.async_sync_alert_notifications()

    assert dismissed == [notification_id_for_alert(resolved_alert)]
    assert controller.notified_alert_ids == {notification_id_for_alert(active_alert)}


def test_notification_controller_episode_key_uses_public_current_time() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    seen: list[datetime] = []
    recommendation = SimpleNamespace(
        recommendation_id="rec-1",
        circuit_id="fridge",
        setting_key="daily_spike_ratio",
        current_value=0.25,
        suggested_value=0.35,
        apply_payload={},
        reason="Observed variation.",
        feature="energy_usage",
        evidence={"days": 7},
    )

    def pending_recommendations(timestamp: datetime) -> list[object]:
        seen.append(timestamp)
        return [recommendation]

    coordinator = SimpleNamespace(
        current_time=lambda: now,
        state=SimpleNamespace(learning_by_circuit={"fridge": False}),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
        ),
        settings_controller=SimpleNamespace(
            pending_settings_recommendations=pending_recommendations,
        ),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    key = controller.settings_recommendation_episode_key()

    assert seen == [now]
    assert key


def test_notification_controller_owns_episode_key_compaction() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    recommendations = [
        SimpleNamespace(
            recommendation_id=f"rec-{index}",
            circuit_id="fridge",
            setting_key="daily_spike_ratio",
            current_value=0.25,
            suggested_value=0.35,
            apply_payload={},
            reason="Observed variation.",
            feature="energy_usage",
            evidence={"index": index},
        )
        for index in range(101)
    ]
    coordinator = SimpleNamespace(
        current_time=lambda: now,
        state=SimpleNamespace(learning_by_circuit={"fridge": False}),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
        ),
        settings_controller=SimpleNamespace(
            pending_settings_recommendations=lambda timestamp: recommendations,
        ),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    key = controller.settings_recommendation_episode_key()

    assert key == (
        ("version", "sha256:v1"),
        ("pending_count", "101"),
        ("fingerprint", key[2][1]),
    )
    assert len(key[2][1]) == 64


@pytest.mark.asyncio
async def test_settings_notification_repeats_only_for_new_suggestions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)

    def recommendation(recommendation_id: str, *, evidence: int) -> SimpleNamespace:
        return SimpleNamespace(
            recommendation_id=recommendation_id,
            circuit_id="fridge",
            setting_key="daily_spike_ratio",
            current_value=0.25,
            suggested_value=0.35,
            apply_payload={},
            reason=f"Observed variation {evidence}.",
            feature="energy_usage",
            evidence={"days": evidence},
        )

    pending = [recommendation("rec-1", evidence=7)]
    notifications_created: list[int] = []

    async def create_notification(hass, entry_id, *, total_pending):
        del hass, entry_id
        notifications_created.append(total_pending)

    async def save_if_dirty(timestamp):
        assert timestamp == now

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_settings_recommendation_notification",
        create_notification,
    )
    state = SimpleNamespace(
        settings_recommendation_count_by_circuit={"fridge": 1},
        learning_by_circuit={"fridge": True},
    )
    coordinator = SimpleNamespace(
        current_time=lambda: now,
        hass=SimpleNamespace(),
        entry_id="entry-1",
        state=state,
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
        ),
        settings_controller=SimpleNamespace(
            pending_settings_recommendations=lambda timestamp: pending,
        ),
        store_persistence=SimpleNamespace(
            mark_dirty=lambda: None,
            async_save_if_dirty=save_if_dirty,
        ),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    await controller.async_notify_settings_recommendations_if_needed()
    assert notifications_created == []

    state.learning_by_circuit["fridge"] = False
    state.energy_usage_evidence_by_circuit = {
        "fridge": {"status": "learning"},
    }
    await controller.async_notify_settings_recommendations_if_needed()
    assert notifications_created == []

    state.energy_usage_evidence_by_circuit["fridge"]["status"] = "tracking"
    await controller.async_notify_settings_recommendations_if_needed()
    pending[0] = recommendation("rec-1", evidence=8)
    await controller.async_notify_settings_recommendations_if_needed()
    pending.append(recommendation("rec-2", evidence=7))
    state.settings_recommendation_count_by_circuit = {"fridge": 2}
    await controller.async_notify_settings_recommendations_if_needed()
    pending.pop(0)
    state.settings_recommendation_count_by_circuit = {"fridge": 1}
    await controller.async_notify_settings_recommendations_if_needed()

    assert notifications_created == [1, 2]


@pytest.mark.asyncio
async def test_settings_notification_is_dismissed_when_no_suggestions_are_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dismissed: list[str] = []

    async def dismiss_notification(hass: object, notification_id: str) -> None:
        del hass
        dismissed.append(notification_id)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_dismiss_persistent_notification",
        dismiss_notification,
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(),
        entry_id="entry-1",
        state=SimpleNamespace(
            settings_recommendation_count_by_circuit={},
            learning_by_circuit={},
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(("rec-1",),),
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_settings_recommendations_if_needed()

    assert dismissed == [
        notification_controller.notifications.settings_recommendation_notification_id(
            "entry-1"
        )
    ]
    assert controller.settings_recommendation_notification_episode_key == ()


def test_settings_recommendation_notification_opens_panel_review() -> None:
    from custom_components.circuitsetup_energy_analyzer import notifications

    assert notifications._settings_recommendations_options_path("entry-1") == (
        "/circuitsetup-energy-analyzer-evidence?"
        "review_suggested_settings=1&entry_id=entry-1"
    )


@pytest.mark.asyncio
async def test_notification_controller_uses_pause_controller_before_suppressing(
    monkeypatch,
) -> None:
    alert = AlertEvidence(
        timestamp=datetime(2026, 6, 30, 13, 30, tzinfo=UTC),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        feature="runtime",
    )
    created: list[AlertEvidence] = []

    async def create_notification(
        hass, alert_to_create, *, config=None, entry_id=None
    ) -> None:
        del hass, config
        created.append(alert_to_create)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )

    class _EvidenceActions:
        def alerts_paused(self, circuit_id: str) -> bool:
            coordinator.paused_circuits.discard(circuit_id)
            return False

        def has_suppressed_alert_feedback(self, alert_to_check: AlertEvidence) -> bool:
            del alert_to_check
            return False

    coordinator = SimpleNamespace(
        hass=SimpleNamespace(),
        paused_circuits={"fridge"},
        state=SimpleNamespace(learning_by_circuit={"fridge": False}),
        evidence_actions=_EvidenceActions(),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=SimpleNamespace(settings_recommendation_notification_episode_key=()),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    await controller.async_notify_alert(alert)

    assert created == [alert]


@pytest.mark.asyncio
async def test_alert_notifications_wait_for_live_learning_state(
    monkeypatch,
) -> None:
    created: list[AlertEvidence] = []

    async def create_notification(hass, alert, *, config=None, entry_id=None) -> None:
        del hass, config
        created.append(alert)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    now = datetime(2026, 7, 20, 12, tzinfo=UTC)
    routine_alert = AlertEvidence(
        timestamp=now,
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Runtime changed",
        feature="run_cycle_duration_s",
    )
    obvious_alert = AlertEvidence(
        timestamp=now,
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Circuit capacity exceeded",
        feature="circuit_capacity",
    )
    error_alert = AlertEvidence(
        timestamp=now,
        circuit_id="dryer",
        severity=Severity.ERROR,
        message="Critical issue",
        feature="critical_issue",
    )
    state = SimpleNamespace(learning_by_circuit={})
    config = SimpleNamespace(circuit_id="dryer")
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=state,
        processor_runtime=SimpleNamespace(
            learning_mature=lambda circuit_config, timestamp: True,
        ),
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: False,
            has_suppressed_alert_feedback=lambda alert: False,
        ),
        circuit_registry=SimpleNamespace(
            config_for_circuit=lambda circuit_id: config,
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={},
            notification_delivery_state={},
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_alert(routine_alert)
    assert created == []

    state.learning_by_circuit["dryer"] = True
    await controller.async_notify_alert(obvious_alert)
    await controller.async_notify_alert(error_alert)
    assert created == []

    state.learning_by_circuit["dryer"] = False
    await controller.async_notify_alert(routine_alert)
    await controller.async_notify_alert(obvious_alert)
    await controller.async_notify_alert(error_alert)
    assert created == [routine_alert, obvious_alert, error_alert]


def test_self_mature_cold_storage_alert_bypasses_shared_learning() -> None:
    controller = notification_controller.NotificationController(
        SimpleNamespace(
            state=SimpleNamespace(learning_by_circuit={"fridge": True}),
            store_data=SimpleNamespace(
                settings_recommendation_notification_episode_key=(),
            ),
        )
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
    not_ready_signature = replace(
        ready_signature,
        features={
            "signature_ready": True,
            "signature_baseline_windows": 95.0,
            "signature_baseline_confidence": 1.0,
        },
    )
    ordinary_alert = replace(
        ready_signature,
        feature="run_cycle_duration_s",
    )

    assert controller.learning_allows_alert(ready_signature) is True
    assert controller.learning_allows_alert(not_ready_signature) is False
    assert controller.learning_allows_alert(ordinary_alert) is False


@pytest.mark.asyncio
async def test_self_mature_cold_storage_alert_recovers_during_shared_learning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 7, 29, 22, 0, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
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
    created: list[AlertEvidence] = []

    async def create_notification(
        hass, created_alert, *, config=None, entry_id=None
    ) -> None:
        del hass, config
        created.append(created_alert)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    monkeypatch.setattr(
        notification_controller.notifications,
        "async_dismiss_persistent_notification",
        AsyncMock(),
    )
    state = SimpleNamespace(
        learning_by_circuit={"fridge": False},
        active_alerts_by_circuit={"fridge": [alert]},
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=state,
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: False,
            has_suppressed_alert_feedback=lambda candidate: False,
        ),
        circuit_registry=SimpleNamespace(
            config_for_circuit=lambda circuit_id: SimpleNamespace(name="Fridge"),
        ),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={
                "circuit:fridge": {"lifecycle_update": True},
            },
            notification_delivery_state={},
            learning_started_at_by_circuit={},
            alerts=[alert],
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_alert(alert)
    state.learning_by_circuit["fridge"] = True
    state.active_alerts_by_circuit = {}
    await controller.async_sync_alert_notifications({"fridge"})

    assert [item.feature for item in created] == [
        "cold_storage_cycle_signature_change",
        "alert_recovered",
    ]


@pytest.mark.asyncio
async def test_hvac_response_notification_obeys_shared_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[AlertEvidence] = []
    paused = {"value": False}
    suppressed = {"value": False}

    async def create_notification(hass, alert, *, config=None, entry_id=None) -> None:
        del hass, config
        created.append(alert)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    now = datetime(2026, 7, 29, 12, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="heat_pump",
        severity=Severity.WARNING,
        message="HVAC response slowed.",
        feature="hvac_response_slower",
        features={"notification_type": "appliance_health_issue"},
    )
    state = SimpleNamespace(learning_by_circuit={"heat_pump": True})
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=state,
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: paused["value"],
            has_suppressed_alert_feedback=lambda candidate: suppressed["value"],
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={},
            notification_delivery_state={},
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_alert(alert)
    state.learning_by_circuit["heat_pump"] = False
    paused["value"] = True
    await controller.async_notify_alert(alert)
    paused["value"] = False
    suppressed["value"] = True
    await controller.async_notify_alert(alert)
    suppressed["value"] = False
    await controller.async_notify_alert(alert)

    assert alert_notification_category(alert.feature) == "appliance_health_issue"
    assert created == [alert]


@pytest.mark.asyncio
async def test_alert_notifications_wait_for_energy_learning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[AlertEvidence] = []

    async def create_notification(hass, alert, *, config=None, entry_id=None) -> None:
        del hass, config
        created.append(alert)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    now = datetime(2026, 7, 22, 12, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="hvac",
        severity=Severity.WARNING,
        message="Runtime changed",
        feature="run_cycle_duration_s",
    )
    state = SimpleNamespace(
        learning_by_circuit={"hvac": False},
        energy_usage_evidence_by_circuit={
            "hvac": {"status": "learning"},
        },
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=state,
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: False,
            has_suppressed_alert_feedback=lambda alert: False,
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            appliance_notification_preferences={},
            notification_delivery_state={},
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_notify_alert(alert)
    assert created == []

    state.energy_usage_evidence_by_circuit["hvac"]["status"] = "tracking"
    await controller.async_notify_alert(alert)
    assert created == [alert]


@pytest.mark.asyncio
async def test_notification_preferences_gate_and_defer_alerts(monkeypatch) -> None:
    sent: list[AlertEvidence] = []

    async def create_notification(
        hass, alert_to_create, *, config=None, entry_id=None
    ) -> None:
        del hass, config
        sent.append(alert_to_create)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    now = datetime(2026, 7, 14, 3, 30, tzinfo=UTC)
    alerts = [
        AlertEvidence(
            timestamp=now,
            circuit_id="dryer",
            severity=Severity.WARNING,
            message="Electrical issue",
            feature="voltage_sag",
        ),
        AlertEvidence(
            timestamp=now,
            circuit_id="dryer",
            severity=Severity.WARNING,
            message="Runtime issue",
            feature="run_cycle_duration_s",
        ),
    ]
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        appliance_notification_preferences={
            "circuit:dryer": {
                "electrical_issue": False,
                "quiet_hours_start": time(22).isoformat(timespec="minutes"),
                "quiet_hours_end": time(7).isoformat(timespec="minutes"),
            }
        },
        notification_delivery_state={},
        alerts=alerts,
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        current_time=lambda: now,
        state=SimpleNamespace(learning_by_circuit={"dryer": False}),
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: False,
            has_suppressed_alert_feedback=lambda alert: False,
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    await controller.async_notify_alert(alerts[0])
    await controller.async_notify_alert(alerts[1])

    assert sent == []
    assert len(store_data.notification_delivery_state["deferred"]) == 1
    assert store_data.notification_delivery_state["deferred"][0][
        "defer_until"
    ] == "2026-07-14T07:00:00-04:00"

    coordinator.state.learning_by_circuit["dryer"] = True
    await controller.async_dispatch_due(datetime(2026, 7, 14, 12, tzinfo=UTC))
    assert sent == []
    assert store_data.notification_delivery_state["deferred"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("queue", ["deferred", "daily"])
async def test_queued_alerts_recheck_pause_and_feedback_at_delivery(
    monkeypatch, queue: str
) -> None:
    now = datetime(2026, 7, 13, 23, tzinfo=UTC)
    alerts = [
        AlertEvidence(
            timestamp=now,
            circuit_id=circuit,
            severity=Severity.WARNING,
            message="Runtime changed",
            feature="run_cycle_duration_s",
        )
        for circuit in ("dryer", "washer", "pump")
    ]
    send = AsyncMock()
    summary = AsyncMock()
    monkeypatch.setattr(
        notification_controller.notifications, "async_create_alert_notification", send
    )
    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_daily_summary_notification",
        summary,
    )
    paused: set[str] = set()
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        current_time=lambda: now,
        state=SimpleNamespace(
            learning_by_circuit={a.circuit_id: False for a in alerts},
            active_alerts_by_circuit={a.circuit_id: [a] for a in alerts},
        ),
        evidence_actions=SimpleNamespace(
            alerts_paused=paused.__contains__,
            has_suppressed_alert_feedback=lambda a: a.circuit_id == "washer",
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda _: None),
        store_data=SimpleNamespace(
            alerts=alerts,
            appliance_notification_preferences={
                f"circuit:{alert.circuit_id}": {"delivery_mode": "daily_summary"}
                for alert in alerts
                if queue == "daily"
            },
            notification_delivery_state={},
            settings_recommendation_notification_episode_key=(),
        ),
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)
    for alert in alerts:
        controller._queue_notification(
            alert=alert,
            appliance_key=f"circuit:{alert.circuit_id}",
            category="unusual_runtime",
            action="defer" if queue == "deferred" else "queue_daily",
            defer_until=now + timedelta(hours=8),
        )
    paused.add("dryer")
    await controller.async_dispatch_due(now + timedelta(hours=9))
    assert coordinator.store_data.notification_delivery_state[queue] == []
    paused.clear()
    await controller.async_dispatch_due(now + timedelta(hours=10))
    if queue == "deferred":
        assert [call.args[1] for call in send.await_args_list] == [alerts[2]]
    else:
        assert [call.args[1] for call in summary.await_args_list] == [[alerts[2]]]


@pytest.mark.asyncio
async def test_deferred_alert_is_dropped_after_its_evidence_clears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[AlertEvidence] = []

    async def create_notification(hass, alert, *, config=None, entry_id=None) -> None:
        del hass, config
        sent.append(alert)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    alert = AlertEvidence(
        timestamp=datetime(2026, 7, 14, 3, 30, tzinfo=UTC),
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Runtime issue",
        feature="run_cycle_duration_s",
    )
    alert_id = notification_id_for_alert(alert)
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        notification_delivery_state={
            "deferred": [
                {
                    "alert_id": alert_id,
                    "defer_until": "2026-07-14T07:00:00+00:00",
                }
            ]
        },
        alerts=[alert],
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        state=SimpleNamespace(
            learning_by_circuit={"dryer": False},
            active_alerts_by_circuit={},
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_dispatch_due(datetime(2026, 7, 14, 8, tzinfo=UTC))

    assert sent == []
    assert store_data.notification_delivery_state["deferred"] == []


@pytest.mark.asyncio
async def test_finished_run_notifications_use_distinct_ids(monkeypatch) -> None:
    notification_ids: list[str] = []

    async def create_notification(hass, alert, *, config=None, entry_id=None) -> None:
        del hass, config
        notification_ids.append(notification_id_for_alert(alert))

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_alert_notification",
        create_notification,
    )
    first_stop = datetime(2026, 7, 13, 12, tzinfo=UTC)
    events = [
        CircuitEvent(
            timestamp=first_stop,
            circuit_id="dryer",
            event_type=EventType.STOP,
        ),
        CircuitEvent(
            timestamp=first_stop + timedelta(hours=1),
            circuit_id="dryer",
            event_type=EventType.STOP,
        ),
    ]
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        appliance_notification_preferences={
            "circuit:dryer": {"finished_running": True}
        },
        notification_delivery_state={},
        alerts=[],
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        state=SimpleNamespace(learning_by_circuit={"dryer": False}),
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda circuit_id: False,
            has_suppressed_alert_feedback=lambda alert: False,
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    alerts = await controller.async_notify_finished_events(
        events,
        first_stop + timedelta(hours=1),
    )

    assert len(alerts) == 2
    assert len(notification_ids) == 2
    assert notification_ids[0] != notification_ids[1]


def test_synthetic_weekly_queue_items_do_not_rank_as_energy_users() -> None:
    items = notification_controller._items_with_weekly_queue(
        [],
        [
            {
                "appliance_key": "circuit:dryer",
                "category": "unusual_runtime",
            }
        ],
    )

    assert items[0]["comparable_energy"] is False
    digest = notification_controller.build_weekly_digest(
        items,
        now=datetime(2026, 7, 13, 12, tzinfo=UTC),
        time_zone=notification_controller.ZoneInfo("UTC"),
    )
    assert digest.top_energy_users == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [False, True])
async def test_weekly_queue_builds_digest_when_global_digest_is_disabled(
    paused: bool,
) -> None:
    alert = AlertEvidence(
        timestamp=datetime(2026, 7, 8, 12, tzinfo=UTC),
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Runtime changed",
        feature="run_cycle_duration_s",
    )
    active_alert = AlertEvidence(
        timestamp=datetime(2026, 7, 9, 12, tzinfo=UTC),
        circuit_id="washer",
        severity=Severity.WARNING,
        message="Washer energy changed",
        feature="daily_energy_spike",
    )
    completed_days = [
        {
            "date": (
                datetime(2026, 6, 29, tzinfo=UTC) + timedelta(days=offset)
            ).date().isoformat(),
            "usage_kwh": 1.0,
            "complete": True,
        }
        for offset in range(14)
    ]
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        appliance_notification_preferences={
            f"circuit:{circuit_id}": {"delivery_mode": "weekly_digest"}
            for circuit_id in ("dryer", "washer")
        },
        notification_delivery_state={
            "weekly": [
                {
                    "alert_id": notification_id_for_alert(alert),
                    "appliance_key": "circuit:dryer",
                    "category": "unusual_runtime",
                    "queued_at": "2026-07-08T12:00:00+00:00",
                },
                {
                    "alert_id": notification_id_for_alert(active_alert),
                    "appliance_key": "circuit:washer",
                    "category": "unusual_energy",
                    "queued_at": "2026-07-09T12:00:00+00:00",
                }
            ]
        },
        weekly_digest_settings={"enabled": False, "delivery": "panel_only"},
        energy_usage_by_circuit={
            "dryer": {"days": completed_days},
            "washer": {"days": completed_days},
        },
        nilm_appliance_assignments_by_circuit={},
        nilm_session_history_by_circuit={},
        alerts=[alert, active_alert],
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        circuit_configs=(
            SimpleNamespace(
                circuit_id="dryer",
                name="Dryer",
                mode=SimpleNamespace(value="single_phase"),
            ),
            SimpleNamespace(
                circuit_id="washer",
                name="Washer",
                mode=SimpleNamespace(value="single_phase"),
            ),
        ),
        state=SimpleNamespace(
            active_alerts_by_circuit={"washer": [active_alert]},
            learning_by_circuit={"dryer": False, "washer": False},
            learning_progress_by_circuit={
                "dryer": {"alert_ready": True},
                "washer": {"alert_ready": True},
            },
        ),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    coordinator.paused_circuits = {"dryer"} if paused else set()
    coordinator.evidence_actions = SimpleNamespace(
        alerts_paused=coordinator.paused_circuits.__contains__,
        has_suppressed_alert_feedback=lambda _: False,
    )
    controller = notification_controller.NotificationController(coordinator)
    await controller.async_refresh_weekly_digest(
        datetime(2026, 7, 13, 12, tzinfo=UTC)
    )

    assert store_data.weekly_digest_settings["latest_report"]["week_start"] == (
        "2026-07-06"
    )
    report = store_data.weekly_digest_settings["latest_report"]
    assert [item["appliance_key"] for item in report["observed_alerts"]] == (
        [] if paused else ["circuit:dryer"]
    )
    assert [item["appliance_key"] for item in report["unresolved_items"]] == [
        "circuit:washer"
    ]
    assert store_data.notification_delivery_state["weekly"] == []


@pytest.mark.asyncio
async def test_weekly_digest_waits_for_each_mature_circuit_to_roll_over() -> None:
    now = datetime(2026, 7, 13, 12, tzinfo=UTC)
    start = datetime(2026, 6, 29, tzinfo=UTC)
    completed_days = [
        {
            "date": (start + timedelta(days=offset)).date().isoformat(),
            "usage_kwh": 1.0,
            "complete": True,
        }
        for offset in range(14)
    ]
    pending_days = [dict(day) for day in completed_days]
    pending_days[-1]["complete"] = False
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        appliance_notification_preferences={},
        notification_delivery_state={},
        weekly_digest_settings={"enabled": True, "delivery": "panel_only"},
        energy_usage_by_circuit={
            "dryer": {
                "days": completed_days,
                "last_sample_at": "2026-07-13T00:05:00+00:00",
            },
            "washer": {
                "days": pending_days,
                "last_sample_at": "2026-07-12T23:55:00+00:00",
            },
        },
        nilm_appliance_assignments_by_circuit={},
        nilm_session_history_by_circuit={},
        alerts=[],
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        circuit_configs=tuple(
            SimpleNamespace(
                circuit_id=circuit_id,
                name=circuit_id.title(),
                mode=SimpleNamespace(value="single_phase"),
            )
            for circuit_id in ("dryer", "washer")
        ),
        state=SimpleNamespace(
            active_alerts_by_circuit={},
            learning_by_circuit={"dryer": False, "washer": False},
            learning_progress_by_circuit={
                "dryer": {"alert_ready": True},
                "washer": {"alert_ready": True},
            },
        ),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_refresh_weekly_digest(now)

    assert "last_weekly_digest_key" not in store_data.notification_delivery_state
    assert "latest_report" not in store_data.weekly_digest_settings

    pending_days[-1]["complete"] = True
    store_data.energy_usage_by_circuit["washer"]["last_sample_at"] = (
        "2026-07-13T00:05:00+00:00"
    )
    await controller.async_refresh_weekly_digest(now)

    assert store_data.notification_delivery_state["last_weekly_digest_key"] == (
        "weekly_appliance_digest:2026-07-06"
    )
    assert {
        item["appliance_key"]
        for item in store_data.weekly_digest_settings["latest_report"][
            "top_energy_users"
        ]
    } == {"circuit:dryer", "circuit:washer"}


@pytest.mark.parametrize("cause", ["missing", "learning", "paused"])
@pytest.mark.asyncio
async def test_weekly_queue_drops_ineligible_alerts_without_sending_a_digest(
    monkeypatch,
    cause: str,
) -> None:
    notifications_created: list[object] = []

    async def create_notification(hass, digest, *, entry_id=None) -> None:
        del hass
        notifications_created.append(digest)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_weekly_digest_notification",
        create_notification,
    )
    now = datetime(2026, 7, 8, 12, tzinfo=UTC)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Runtime changed",
        feature="run_cycle_duration_s",
    )
    alert_id = notification_id_for_alert(alert)
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        appliance_notification_preferences={
            "circuit:dryer": {"delivery_mode": "weekly_digest"}
        },
        notification_delivery_state={
            "weekly": [
                {
                    "alert_id": alert_id,
                    "appliance_key": "circuit:dryer",
                    "category": "unusual_runtime",
                    "queued_at": now.isoformat(),
                }
            ]
        },
        weekly_digest_settings={
            "enabled": False,
            "delivery": "persistent_notification",
        },
        alerts=[] if cause == "missing" else [alert],
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        state=SimpleNamespace(learning_by_circuit={"dryer": cause == "learning"}),
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda _: cause == "paused",
            has_suppressed_alert_feedback=lambda _: False,
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_refresh_weekly_digest(
        datetime(2026, 7, 13, 12, tzinfo=UTC)
    )

    assert notifications_created == []
    assert store_data.notification_delivery_state["weekly"] == []
    assert "latest_report" not in store_data.weekly_digest_settings


@pytest.mark.asyncio
async def test_weekly_queue_waits_until_its_local_week_has_completed() -> None:
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        appliance_notification_preferences={},
        notification_delivery_state={
            "weekly": [
                {
                    "alert_id": "runtime-change",
                    "appliance_key": "circuit:dryer",
                    "category": "unusual_runtime",
                    "queued_at": "2026-07-14T12:00:00+00:00",
                }
            ]
        },
        weekly_digest_settings={"enabled": False, "delivery": "panel_only"},
        energy_usage_by_circuit={},
        nilm_appliance_assignments_by_circuit={},
        nilm_session_history_by_circuit={},
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        circuit_configs=(),
        state=SimpleNamespace(
            active_alerts_by_circuit={},
            learning_progress_by_circuit={},
        ),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    await controller.async_refresh_weekly_digest(
        datetime(2026, 7, 15, 12, tzinfo=UTC)
    )

    assert "latest_report" not in store_data.weekly_digest_settings
    assert len(store_data.notification_delivery_state["weekly"]) == 1


@pytest.mark.asyncio
async def test_daily_queue_waits_for_next_home_assistant_local_day(monkeypatch) -> None:
    summaries: list[str] = []

    async def create_summary(hass, alerts, *, summary_date, entry_id=None) -> None:
        del hass, alerts
        summaries.append(summary_date)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_daily_summary_notification",
        create_summary,
    )
    alert = AlertEvidence(
        timestamp=datetime(2026, 7, 13, 23, tzinfo=UTC),
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Runtime changed",
        feature="run_cycle_duration_s",
    )
    alert_id = notification_id_for_alert(alert)
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        notification_delivery_state={
            "daily": [
                {
                    "alert_id": alert_id,
                    "queued_at": "2026-07-13T23:00:00+00:00",
                }
            ]
        },
        alerts=[alert],
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="America/New_York")),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    await controller.async_dispatch_due(datetime(2026, 7, 14, 1, tzinfo=UTC))

    assert summaries == []
    assert store_data.notification_delivery_state["daily"]


@pytest.mark.asyncio
async def test_daily_queue_deduplicates_observed_alerts_by_id(monkeypatch) -> None:
    created_summaries: list[list[AlertEvidence]] = []

    async def create_summary(hass, alerts, *, summary_date, entry_id=None) -> None:
        del hass
        assert summary_date == "2026-07-13"
        created_summaries.append(list(alerts))

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_daily_summary_notification",
        create_summary,
    )
    alert = AlertEvidence(
        timestamp=datetime(2026, 7, 13, 12, tzinfo=UTC),
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Dryer energy changed",
        feature="daily_energy_spike",
    )
    alert_id = notification_id_for_alert(alert)
    queued = {
        "alert_id": alert_id,
        "queued_at": "2026-07-13T12:00:00+00:00",
    }
    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        appliance_notification_preferences={
            "circuit:dryer": {"delivery_mode": "daily_summary"}
        },
        notification_delivery_state={"daily": [queued, dict(queued)]},
        alerts=[alert],
    )
    coordinator = SimpleNamespace(
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda _: False,
            has_suppressed_alert_feedback=lambda _: False,
        ),
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        state=SimpleNamespace(
            active_alerts_by_circuit={},
            learning_by_circuit={"dryer": False},
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )

    await notification_controller.NotificationController(
        coordinator
    ).async_dispatch_due(datetime(2026, 7, 14, 1, tzinfo=UTC))

    assert len(created_summaries) == 1
    assert [alert.feature for alert in created_summaries[0]] == [
        "daily_energy_spike"
    ]
    assert store_data.notification_delivery_state["daily"] == []


@pytest.mark.asyncio
async def test_mobile_weekly_digest_reports_every_non_empty_section() -> None:
    calls: list[tuple[str, str, dict[str, str]]] = []

    class Services:
        async def async_call(self, domain, service, data, *, blocking) -> None:
            assert blocking is True
            calls.append((domain, service, data))

    coordinator = SimpleNamespace(
        hass=SimpleNamespace(services=Services()),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
        ),
    )
    digest = SimpleNamespace(
        biggest_changes=(object(),),
        top_energy_users=(object(),),
        observed_alerts=(object(),),
        unresolved_items=(object(),),
        nilm_review_items=(object(),),
        load_shift_opportunities=(object(),),
    )

    await notification_controller.NotificationController(
        coordinator
    )._async_send_mobile_digest(
        digest,
        {"notify_service": "notify.mobile_app_phone"},
    )

    assert calls == [
        (
            "notify",
            "mobile_app_phone",
            {
                "title": "Weekly Appliance Digest",
                "message": (
                    "1 meaningful changes; 1 top energy users; 1 observed alerts; "
                    "1 unresolved items; 1 NILM review items; "
                    "1 load-shifting opportunities."
                ),
            },
        )
    ]


@pytest.mark.asyncio
async def test_dispatch_due_skips_alert_history_when_queues_are_empty() -> None:
    class AlertHistory:
        def __iter__(self):
            raise AssertionError("alert history should not be scanned")

    store_data = SimpleNamespace(
        settings_recommendation_notification_episode_key=(),
        notification_delivery_state={},
        alerts=AlertHistory(),
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda circuit_id: None),
        store_data=store_data,
        store_persistence=SimpleNamespace(mark_dirty=lambda: None),
    )
    controller = notification_controller.NotificationController(
        coordinator,
    )

    await controller.async_dispatch_due(datetime(2026, 7, 14, 1, tzinfo=UTC))

@pytest.fixture
def delivery_coordinator():
    return SimpleNamespace(
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="UTC")),
        entry_id="meter-one",
        state=SimpleNamespace(
            active_alerts_by_circuit={},
            learning_by_circuit={"dryer": False, "washer": False},
        ),
        evidence_actions=SimpleNamespace(
            alerts_paused=lambda _: False,
            has_suppressed_alert_feedback=lambda _: False,
        ),
        circuit_registry=SimpleNamespace(config_for_circuit=lambda _: None),
        store_data=SimpleNamespace(
            settings_recommendation_notification_episode_key=(),
            notification_delivery_state={},
            appliance_notification_preferences={},
            weekly_digest_settings={},
            alerts=[],
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["immediate", "daily_summary", "weekly_digest"])
async def test_queued_delivery_respects_switching_notifications_off(
    delivery_coordinator, monkeypatch, mode
) -> None:
    sent = AsyncMock()
    for method in (
        "async_create_alert_notification",
        "async_create_daily_summary_notification",
        "async_create_weekly_digest_notification",
    ):
        monkeypatch.setattr(notification_controller.notifications, method, sent)
    now = datetime(2026, 7, 12, 23, tzinfo=UTC)
    coordinator = delivery_coordinator
    coordinator.current_time = lambda: now
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Runtime changed",
        feature="run_cycle_duration_s",
    )
    coordinator.state.active_alerts_by_circuit = {"dryer": [alert]}
    coordinator.store_data.alerts = [alert]
    preferences = {
        "delivery_mode": mode,
        "quiet_hours_start": "22:00",
        "quiet_hours_end": "07:00",
    }
    coordinator.store_data.appliance_notification_preferences["circuit:dryer"] = (
        preferences
    )
    controller = notification_controller.NotificationController(coordinator)
    await controller.async_notify_alert(alert)
    expected_queue = {
        "immediate": "deferred",
        "daily_summary": "daily",
        "weekly_digest": "weekly",
    }[mode]
    assert coordinator.store_data.notification_delivery_state[expected_queue]

    preferences["delivery_mode"] = "disabled"
    now += timedelta(days=2)
    await controller.async_dispatch_due(now)
    await controller.async_refresh_weekly_digest(now)

    sent.assert_not_awaited()
    assert coordinator.store_data.notification_delivery_state[expected_queue] == []


@pytest.mark.asyncio
async def test_partial_startup_evaluations_only_dismiss_historical_alerts(
    delivery_coordinator, monkeypatch
) -> None:
    dismissed = []

    async def dismiss(hass, alert_id):
        dismissed.append(alert_id)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_dismiss_persistent_notification",
        dismiss,
    )
    now = datetime(2026, 7, 12, 23, tzinfo=UTC)
    history = [
        AlertEvidence(
            timestamp=now,
            circuit_id=circuit_id,
            severity=Severity.WARNING,
            message="Runtime changed",
            feature="run_cycle_duration_s",
        )
        for circuit_id in ("washer", "dryer")
    ]
    coordinator = delivery_coordinator
    coordinator.store_data.alerts = list(history)
    coordinator.current_time = lambda: now
    controller = notification_controller.NotificationController(coordinator)
    for alert in history:
        await controller.async_sync_alert_notifications({alert.circuit_id})

    assert len(dismissed) == 2
    assert coordinator.store_data.alerts == history


@pytest.mark.asyncio
async def test_daily_summary_selects_queued_occurrence_and_latest_legacy_evidence(
    delivery_coordinator, monkeypatch
) -> None:
    messages = []

    async def create(hass, alerts, **kwargs):
        messages.extend(alert.message for alert in alerts)

    monkeypatch.setattr(
        notification_controller.notifications,
        "async_create_daily_summary_notification",
        create,
    )
    # The two 01:30 readings have different offsets but the same local time.
    now = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    local = now.astimezone(notification_controller.ZoneInfo("America/New_York"))
    coordinator = delivery_coordinator
    coordinator.current_time = lambda: now
    older = AlertEvidence(
        timestamp=local.replace(fold=0),
        circuit_id="dryer",
        severity=Severity.WARNING,
        message="Earlier Dryer alert",
        feature="run_cycle_duration_s",
    )
    newer = replace(older, timestamp=local, message="Later Dryer alert")
    washer = replace(older, circuit_id="washer", message="Earlier Washer alert")
    latest_washer = replace(washer, timestamp=now, message="Later Washer alert")
    coordinator.store_data.alerts = [newer, latest_washer, older, washer]
    coordinator.store_data.appliance_notification_preferences = {
        f"circuit:{circuit_id}": {"delivery_mode": "daily_summary"}
        for circuit_id in ("dryer", "washer")
    }
    controller = notification_controller.NotificationController(coordinator)
    await controller.async_notify_alert(older)
    coordinator.store_data.notification_delivery_state["daily"].append(
        {"alert_id": notification_id_for_alert(washer), "queued_at": now.isoformat()}
    )

    now += timedelta(days=1)
    await controller.async_dispatch_due(now)

    assert messages == ["Earlier Dryer alert", "Later Washer alert"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_weekly_digest_skips_scans_when_empty_disabled_or_already_sent(
    delivery_coordinator, enabled
) -> None:
    class AlertHistory:
        def __iter__(self):
            raise AssertionError("alert history should not be scanned")

    coordinator = delivery_coordinator
    coordinator.store_data.alerts = AlertHistory()
    coordinator.store_data.weekly_digest_settings["enabled"] = enabled
    if enabled:
        coordinator.store_data.notification_delivery_state["last_weekly_digest_key"] = (
            "weekly_appliance_digest:2026-07-06"
        )
    controller = notification_controller.NotificationController(coordinator)

    await controller.async_refresh_weekly_digest(datetime(2026, 7, 14, tzinfo=UTC))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_service", [False, True])
async def test_failed_weekly_mobile_delivery_retries_without_marking_sent(
    delivery_coordinator, missing_service
) -> None:
    coordinator = delivery_coordinator
    settings = coordinator.store_data.weekly_digest_settings
    settings.update(
        enabled=True, delivery="mobile_notification", notify_service="notify.phone"
    )
    calls = []
    available = not missing_service

    async def call(domain, service, data, **kwargs):
        calls.append((domain, service))
        if len(calls) == 1 and not missing_service:
            raise RuntimeError("temporary notification error")

    coordinator.hass.services = SimpleNamespace(
        async_call=call, has_service=lambda _domain, _service: available
    )
    controller = notification_controller.NotificationController(coordinator)
    state = coordinator.store_data.notification_delivery_state
    now = datetime(2026, 7, 14, tzinfo=UTC)

    await controller.async_refresh_weekly_digest(now)
    assert "last_weekly_digest_key" not in state
    assert len(calls) == (0 if missing_service else 1)
    available = True

    await controller.async_refresh_weekly_digest(now + timedelta(seconds=1))
    assert "last_weekly_digest_key" not in state
    assert len(calls) == (0 if missing_service else 1)

    await controller.async_refresh_weekly_digest(now + timedelta(hours=1))
    assert state["last_weekly_digest_key"] == "weekly_appliance_digest:2026-07-06"
    assert len(calls) == (1 if missing_service else 2)
