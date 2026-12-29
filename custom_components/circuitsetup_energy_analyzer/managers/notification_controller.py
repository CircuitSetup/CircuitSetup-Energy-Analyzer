from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .. import notifications
from ..appliance_notifications import (
    alert_notification_category,
    decide_notification_delivery,
    mixed_circuit_allows_alert,
    preferences_from_dict,
)
from ..cold_storage import (
    COLD_STORAGE_MIN_BASELINE_CONFIDENCE,
    COLD_STORAGE_MIN_BASELINE_WINDOWS,
    COLD_STORAGE_SIGNATURE_FEATURE,
)
from ..local_time import mapping_datetime
from ..models import AlertEvidence, CircuitEvent, EventType, Severity
from ..nilm_virtual import nilm_virtual_appliance_alerts
from ..state import circuit_is_learning
from ..weekly_digest import (
    build_weekly_digest,
    completed_week_bounds,
    digest_idempotence_key,
    digest_items_for_coordinator,
    weekly_digest_rollover_ready,
)
from .recommendation_episodes import compact_settings_recommendation_episode_key

_LIFECYCLE_MESSAGES = {
    "learning_completed": "{appliance} finished learning its normal behavior.",
    "alert_recovered": "{appliance} returned to its expected behavior.",
}
_LOGGER = logging.getLogger(__name__)
_WEEKLY_DIGEST_RETRY_DELAY = timedelta(minutes=15)
_WEEKLY_DIGEST_MAX_ATTEMPTS = 3


def _is_self_mature_cold_storage_alert(alert: AlertEvidence) -> bool:
    features = alert.features
    try:
        window_count = int(features.get("signature_baseline_windows") or 0)
        confidence = float(features.get("signature_baseline_confidence") or 0.0)
    except (TypeError, ValueError):
        return False
    return (
        alert.feature == COLD_STORAGE_SIGNATURE_FEATURE
        and features.get("signature_ready") is True
        and window_count >= COLD_STORAGE_MIN_BASELINE_WINDOWS
        and confidence >= COLD_STORAGE_MIN_BASELINE_CONFIDENCE
    )


def _is_self_mature_mains_power_quality_alert(alert: AlertEvidence) -> bool:
    return (
        str(alert.features.get("source") or "") == "mains_power_quality"
        and alert.event_type
        in {
            EventType.VOLTAGE_SAG,
            EventType.VOLTAGE_SWELL,
            EventType.VOLTAGE_IMBALANCE,
            EventType.FREQUENCY_DROP,
            EventType.FREQUENCY_SPIKE,
        }
        and alert.features.get("notification_eligible") is True
    )


class NotificationController:
    """Coordinate persistent notifications and duplicate suppression."""

    def __init__(
        self,
        coordinator: Any,
    ) -> None:
        self._coordinator = coordinator
        self._compact_settings_recommendation_episode_key = (
            compact_settings_recommendation_episode_key
        )
        self.notified_alert_ids: set[str] = set()
        self._managed_alert_notification_ids: set[str] = set()
        self._startup_alert_notification_ids: set[str] = set()
        self._alert_notifications_initialized = False
        self._weekly_digest_in_flight = False
        self._weekly_digest_retry_key: tuple[str, str, str] | None = None
        self._weekly_digest_retry_after: datetime | None = None
        self._weekly_digest_attempts = 0
        self.settings_recommendation_notification_episode_key = (
            self._stored_settings_recommendation_episode_key()
        )
        store_data = self._coordinator.store_data
        store_data.settings_recommendation_notification_episode_key = (
            self.settings_recommendation_notification_episode_key
        )

    def _delivery_allowed(self, alert: AlertEvidence) -> bool:
        """A pause or feedback can take effect after an alert was queued."""
        return (
            self.learning_allows_alert(alert)
            and not self._coordinator.evidence_actions.alerts_paused(alert.circuit_id)
            and not self._coordinator.evidence_actions.has_suppressed_alert_feedback(
                alert
            )
        )

    async def async_notify_alert(self, alert: AlertEvidence) -> None:
        """Create one persistent alert notification when it is not suppressed."""
        if not self._delivery_allowed(alert):
            return
        alert_id = notifications.notification_id_for_alert(alert)
        if alert_id in self.notified_alert_ids:
            return
        decision, appliance_key, category = self._delivery_decision(alert)
        if decision.action == "suppress":
            return
        if decision.action != "send":
            self.notified_alert_ids.add(alert_id)
            self._queue_notification(
                alert=alert,
                appliance_key=appliance_key,
                category=category,
                action=decision.action,
                defer_until=decision.defer_until,
            )
            return
        self.notified_alert_ids.add(alert_id)
        await notifications.async_create_alert_notification(
            self._coordinator.hass,
            alert,
            entry_id=getattr(self._coordinator, "entry_id", None),
            config=self._coordinator.circuit_registry.config_for_circuit(
                alert.circuit_id
            ),
        )
        self._managed_alert_notification_ids.add(alert_id)
        self._record_delivery(
            appliance_key,
            category,
            self._current_time(alert.timestamp),
        )

    def learning_allows_alert(self, alert: AlertEvidence) -> bool:
        """Return whether learned evidence is ready for this alert."""
        return (
            self._is_lifecycle_alert(alert)
            or _is_self_mature_cold_storage_alert(alert)
            or _is_self_mature_mains_power_quality_alert(alert)
            or not self._circuit_is_learning(alert.circuit_id)
        )

    def _circuit_is_learning(self, circuit_id: str) -> bool:
        return circuit_is_learning(
            getattr(self._coordinator, "state", None),
            circuit_id,
        )

    async def async_sync_alert_notifications(
        self,
        evaluated_circuit_ids: set[str] | None = None,
    ) -> None:
        """Dismiss alert notifications whose evidence is no longer active."""
        delivery_state = self._delivery_state()
        stored_summary_ids = delivery_state.get("summary_recovery_alert_ids", ())
        summary_recovery_ids = {
            str(alert_id)
            for alert_id in (
                stored_summary_ids if isinstance(stored_summary_ids, list) else ()
            )
            if isinstance(alert_id, str) and alert_id
        }
        for queue_key in ("daily", "weekly"):
            queue = delivery_state.get(queue_key, ())
            summary_recovery_ids.update(
                str(item.get("alert_id") or "")
                for item in (queue if isinstance(queue, list) else ())
                if isinstance(item, dict)
                if item.get("alert_id")
            )
        if not self._alert_notifications_initialized:
            self._startup_alert_notification_ids.update(
                notifications.notification_id_for_alert(alert)
                for alert in getattr(self._coordinator.store_data, "alerts", ())
                if not self._is_lifecycle_alert(alert)
            )
            self._alert_notifications_initialized = True
        active_alert_ids = self._active_alert_ids()
        self._managed_alert_notification_ids.update(
            self._startup_alert_notification_ids & active_alert_ids
        )
        self._startup_alert_notification_ids.difference_update(active_alert_ids)
        recoverable_ids = self._managed_alert_notification_ids | summary_recovery_ids
        dismissible_ids = (
            self._managed_alert_notification_ids | self._startup_alert_notification_ids
        )
        tracked_alert_ids = dismissible_ids | summary_recovery_ids
        alerts_by_id = self._stored_alert_index()
        # A still-active warning may have qualified during a temporary suppression.
        active = getattr(self._coordinator.state, "active_alerts_by_circuit", {})
        for circuit_id, alerts in active.items():
            if (
                evaluated_circuit_ids is not None
                and circuit_id not in evaluated_circuit_ids
            ):
                continue
            for alert in alerts:
                if alert.feature not in notifications.POWER_QUALITY_ALERT_FEATURES:
                    continue
                alert_id = notifications.notification_id_for_alert(alert)
                if (
                    (alert_id, None) in alerts_by_id
                    and alert_id not in self.notified_alert_ids
                ):
                    await self.async_notify_alert(alert)
        recovered_by_appliance: dict[
            tuple[str, str],
            tuple[str, AlertEvidence],
        ] = {}
        for alert_id in sorted(tracked_alert_ids - active_alert_ids):
            recovered_alert = alerts_by_id.get((alert_id, None))
            if (
                evaluated_circuit_ids is not None
                and (
                    recovered_alert is None
                    or recovered_alert.circuit_id not in evaluated_circuit_ids
                )
            ):
                continue
            if alert_id in dismissible_ids:
                await self.async_dismiss_alert_notification(alert_id)
            else:
                self.notified_alert_ids.discard(alert_id)
            if (
                alert_id in recoverable_ids
                and recovered_alert is not None
                and not self._coordinator.evidence_actions.alerts_paused(
                    recovered_alert.circuit_id
                )
                and self.learning_allows_alert(recovered_alert)
                and self._is_actionable_alert(recovered_alert)
                and (
                    "notification_key" not in recovered_alert.features
                    or recovered_alert.feature
                    not in notifications.POWER_QUALITY_ALERT_FEATURES
                    or self._coordinator._power_quality_processor.confirmed_recovery(
                        recovered_alert
                    )
                )
                and not any(
                    self._is_actionable_alert(active_alert)
                    and self._appliance_key(active_alert)
                    == self._appliance_key(recovered_alert)
                    for active_alert in getattr(
                        self._coordinator.state,
                        "active_alerts_by_circuit",
                        {},
                    ).get(recovered_alert.circuit_id, ())
                )
            ):
                recovered_by_appliance[
                    (recovered_alert.circuit_id, self._appliance_key(recovered_alert))
                ] = (
                    alert_id,
                    recovered_alert,
                )
        for (
            circuit_id,
            appliance_key,
        ), (alert_id, recovered_alert) in sorted(recovered_by_appliance.items()):
            recovered_features = recovered_alert.features
            display_name = str(recovered_features.get("display_name") or "")
            source_type = str(recovered_features.get("source_type") or "")
            await self.async_notify_lifecycle_update(
                circuit_id,
                feature="alert_recovered",
                message=self._lifecycle_message(
                    circuit_id,
                    "alert_recovered",
                    display_name=display_name,
                ),
                episode_key=(
                    f"alert_recovered:{alert_id}:"
                    f"{recovered_alert.timestamp.isoformat()}"
                ),
                now=self._current_time(),
                appliance_key=appliance_key,
                display_name=display_name,
                source_type=source_type,
            )
        if evaluated_circuit_ids is None:
            self._managed_alert_notification_ids.intersection_update(
                active_alert_ids
            )
            self.notified_alert_ids.intersection_update(active_alert_ids)
            remaining_summary_ids = summary_recovery_ids & active_alert_ids
            self._set_summary_recovery_alert_ids(
                delivery_state,
                remaining_summary_ids,
            )
            return
        self._managed_alert_notification_ids = {
            alert_id
            for alert_id in self._managed_alert_notification_ids
            if alert_id in active_alert_ids
            or (alert := alerts_by_id.get((alert_id, None))) is None
            or alert.circuit_id not in evaluated_circuit_ids
        }
        self.notified_alert_ids = {
            alert_id
            for alert_id in self.notified_alert_ids
            if alert_id in active_alert_ids
            or (alert := alerts_by_id.get((alert_id, None))) is None
            or alert.circuit_id not in evaluated_circuit_ids
        }
        self._set_summary_recovery_alert_ids(
            delivery_state,
            {
                alert_id
                for alert_id in summary_recovery_ids
                if alert_id in active_alert_ids
                or (alert := alerts_by_id.get((alert_id, None))) is None
                or alert.circuit_id not in evaluated_circuit_ids
            },
        )

    async def async_notify_learning_transitions(
        self,
        previous_learning: dict[str, bool],
        now: datetime,
    ) -> None:
        """Retain and optionally notify one completion per learning epoch."""
        for circuit_id, was_learning in previous_learning.items():
            if not was_learning or self._circuit_is_learning(circuit_id):
                continue
            epoch = getattr(
                self._coordinator.store_data,
                "learning_started_at_by_circuit",
                {},
            ).get(circuit_id, "initial")
            await self.async_notify_lifecycle_update(
                circuit_id,
                feature="learning_completed",
                message=self._lifecycle_message(
                    circuit_id,
                    "learning_completed",
                ),
                episode_key=f"learning_completed:{epoch}",
                now=now,
            )

    async def async_notify_lifecycle_update(
        self,
        circuit_id: str,
        *,
        feature: str,
        message: str,
        episode_key: str,
        now: datetime,
        appliance_key: str | None = None,
        display_name: str | None = None,
        source_type: str | None = None,
    ) -> None:
        """Retain and deliver one opt-in appliance lifecycle update."""
        if not self._remember_lifecycle_episode(
            circuit_id,
            feature,
            episode_key,
        ):
            return
        alert = AlertEvidence(
            timestamp=now,
            circuit_id=circuit_id,
            severity=Severity.INFO,
            message=message,
            feature=feature,
            features={
                "notification_type": "lifecycle_update",
                "notification_key": episode_key,
                "appliance_key": appliance_key or f"circuit:{circuit_id}",
                **({"display_name": display_name} if display_name else {}),
                **({"source_type": source_type} if source_type else {}),
            },
        )
        self._coordinator.store_data.alerts.append(alert)
        self._mark_store_dirty()
        alerts_paused = getattr(
            getattr(self._coordinator, "evidence_actions", None),
            "alerts_paused",
            None,
        )
        if callable(alerts_paused) and alerts_paused(circuit_id):
            return
        decision, appliance_key, category = self._delivery_decision(alert)
        if decision.action == "suppress":
            return
        if decision.action != "send":
            self._queue_notification(
                alert=alert,
                appliance_key=appliance_key,
                category=category,
                action=decision.action,
                defer_until=decision.defer_until,
            )
            return
        await notifications.async_create_alert_notification(
            self._coordinator.hass,
            alert,
            entry_id=getattr(self._coordinator, "entry_id", None),
            config=self._coordinator.circuit_registry.config_for_circuit(
                circuit_id
            ),
        )
        self._record_delivery(appliance_key, category, now)

    async def async_dismiss_alert_notification(self, alert_id: str) -> None:
        """Dismiss one managed alert notification by its evidence id."""
        await notifications.async_dismiss_persistent_notification(
            self._coordinator.hass,
            notifications.alert_persistent_notification_id(
                alert_id, getattr(self._coordinator, "entry_id", None)
            ),
        )
        self._managed_alert_notification_ids.discard(alert_id)
        self._startup_alert_notification_ids.discard(alert_id)
        self.notified_alert_ids.discard(alert_id)

    async def async_dismiss_circuit_alert_notifications(
        self,
        circuit_id: str,
    ) -> None:
        """Dismiss retained and active alert notifications for one circuit."""
        alerts = list(getattr(self._coordinator.store_data, "alerts", ()))
        alerts.extend(
            getattr(
                self._coordinator.state,
                "active_alerts_by_circuit",
                {},
            ).get(circuit_id, ())
        )
        alert_ids = {
            notifications.notification_id_for_alert(alert)
            for alert in alerts
            if alert.circuit_id == circuit_id
            and not mixed_circuit_allows_alert(alert.feature)
        }
        await self.async_dismiss_alert_notification_ids(alert_ids)

    async def async_dismiss_alert_notification_ids(
        self,
        alert_ids: set[str],
    ) -> None:
        """Dismiss exact alert IDs and prune their queued delivery state."""
        delivery = self._delivery_state()
        queue_changed = False
        for queue_name in ("deferred", "daily", "weekly"):
            queue = delivery.get(queue_name)
            if not isinstance(queue, list):
                continue
            retained = [
                item
                for item in queue
                if not isinstance(item, dict) or item.get("alert_id") not in alert_ids
            ]
            if retained != queue:
                delivery[queue_name] = retained
                queue_changed = True
        summary_ids = delivery.get("summary_recovery_alert_ids")
        if isinstance(summary_ids, list):
            retained_summary_ids = [
                alert_id for alert_id in summary_ids if alert_id not in alert_ids
            ]
            if retained_summary_ids != summary_ids:
                delivery["summary_recovery_alert_ids"] = retained_summary_ids
                queue_changed = True
        if queue_changed:
            self._coordinator.store_persistence.mark_dirty()
        for alert_id in sorted(alert_ids):
            await self.async_dismiss_alert_notification(alert_id)

    def _active_alert_ids(self) -> set[str]:
        state = getattr(self._coordinator, "state", None)
        return {
            notifications.notification_id_for_alert(alert)
            for alerts in getattr(state, "active_alerts_by_circuit", {}).values()
            for alert in alerts
        }

    def _stored_alert_index(
        self, *, include_occurrences: bool = False
    ) -> dict[tuple[str, datetime | None], AlertEvidence]:
        alerts: dict[tuple[str, datetime | None], AlertEvidence] = {}
        for alert in getattr(self._coordinator.store_data, "alerts", ()):
            alert_id = notifications.notification_id_for_alert(alert)
            latest = alerts.get((alert_id, None))
            if (
                latest is None
                or alert.timestamp.timestamp() > latest.timestamp.timestamp()
            ):
                alerts[alert_id, None] = alert
            if include_occurrences:
                alerts.setdefault((alert_id, alert.timestamp.astimezone(UTC)), alert)
        return alerts

    async def async_dispatch_due(self, now: datetime) -> None:
        """Deliver deferred alerts whose local quiet window has ended."""
        state = self._delivery_state()
        pending = state.get("deferred", [])
        if not isinstance(pending, list):
            pending = []
        daily_queue = state.get("daily", [])
        if not pending and (not isinstance(daily_queue, list) or not daily_queue):
            return
        remaining: list[dict[str, Any]] = []
        alerts_by_id = self._stored_alert_index(include_occurrences=True)
        active_alert_ids = self._active_alert_ids()
        for item in pending:
            if not isinstance(item, dict):
                continue
            due = mapping_datetime(item.get("defer_until"))
            alert_id = str(item.get("alert_id") or "")
            if due is not None and due > now:
                remaining.append(item)
                continue
            alert = alerts_by_id.get(_queued_alert_key(item))
            if (
                alert is None
                or (
                    alert_id not in active_alert_ids
                    and not self._is_lifecycle_alert(alert)
                )
                or not self._delivery_allowed(alert)
            ):
                continue
            decision, appliance_key, category = self._delivery_decision(alert, now=now)
            if decision.action == "defer":
                remaining.append(
                    {**item, "defer_until": decision.defer_until.isoformat()}
                )
                continue
            if decision.action != "send":
                continue
            await notifications.async_create_alert_notification(
                self._coordinator.hass,
                alert,
                entry_id=getattr(self._coordinator, "entry_id", None),
                config=self._coordinator.circuit_registry.config_for_circuit(
                    alert.circuit_id
                ),
            )
            if not self._is_lifecycle_alert(alert):
                self._managed_alert_notification_ids.add(alert_id)
            self._record_delivery(
                appliance_key,
                category,
                now,
            )
        if remaining != pending:
            state["deferred"] = remaining
            self._mark_store_dirty()
        await self._async_dispatch_daily_summary(now, alerts_by_id)

    async def async_refresh_weekly_digest(self, now: datetime) -> None:
        """Build at most one opt-in digest per local week."""
        if self._weekly_digest_in_flight:
            return
        settings = getattr(
            self._coordinator.store_data,
            "weekly_digest_settings",
            {},
        )
        state = self._delivery_state()
        weekly_queue = state.get("weekly", [])
        if not isinstance(settings, dict):
            settings = {}
            self._coordinator.store_data.weekly_digest_settings = settings
        enabled = settings.get("enabled") is True
        if not enabled and not weekly_queue:
            return
        configured_zone = str(
            getattr(getattr(self._coordinator.hass, "config", None), "time_zone", "UTC")
            or "UTC"
        )
        try:
            time_zone = ZoneInfo(configured_zone)
        except (KeyError, ValueError):
            time_zone = ZoneInfo("UTC")
        week_start, week_end = completed_week_bounds(now, time_zone)
        digest_key = digest_idempotence_key(week_start)
        due_weekly: list[dict[str, Any]] = []
        pending_weekly: list[dict[str, Any]] = []
        for item in weekly_queue if isinstance(weekly_queue, list) else ():
            if not isinstance(item, dict):
                continue
            queued_at = mapping_datetime(item.get("queued_at"))
            if (
                queued_at is not None
                and queued_at.astimezone(time_zone).date() <= week_end
            ):
                due_weekly.append(item)
            else:
                pending_weekly.append(item)
        if due_weekly:
            alerts_by_id = self._stored_alert_index(include_occurrences=True)
            eligible = [
                item
                for item in due_weekly
                if (alert := alerts_by_id.get(_queued_alert_key(item))) is not None
                and self._delivery_allowed(alert)
                and self._delivery_decision(alert, now=now)[0].action == "queue_weekly"
            ]
            if eligible != due_weekly:
                state["weekly"] = eligible + pending_weekly
                self._mark_store_dirty()
            due_weekly = eligible
        has_due_weekly = bool(due_weekly)
        if not has_due_weekly and (
            not enabled or state.get("last_weekly_digest_key") == digest_key
        ):
            return
        delivery = str(settings.get("delivery") or "panel_only")
        retry_key = (digest_key, delivery, str(settings.get("notify_service") or ""))
        if retry_key != self._weekly_digest_retry_key:
            self._weekly_digest_retry_key = retry_key
            self._weekly_digest_retry_after = None
            self._weekly_digest_attempts = 0
        if self._weekly_digest_attempts >= _WEEKLY_DIGEST_MAX_ATTEMPTS or (
            self._weekly_digest_retry_after is not None
            and now < self._weekly_digest_retry_after
        ):
            return
        if not weekly_digest_rollover_ready(
            self._coordinator,
            now=now,
            time_zone=time_zone,
        ):
            return
        digest_items = digest_items_for_coordinator(
            self._coordinator,
            now=now,
            time_zone=time_zone,
        )
        digest = build_weekly_digest(
            _items_with_weekly_queue(digest_items, due_weekly),
            now=now,
            time_zone=time_zone,
        )
        report = digest.as_dict()
        if settings.get("latest_report") != report:
            settings["latest_report"] = report
            self._mark_store_dirty()
        delivered = False
        self._weekly_digest_in_flight = True
        try:
            if delivery == "persistent_notification":
                delivered = await notifications.async_create_weekly_digest_notification(
                    self._coordinator.hass,
                    digest,
                    entry_id=getattr(self._coordinator, "entry_id", None),
                )
            elif delivery == "mobile_notification":
                delivered = await self._async_send_mobile_digest(digest, settings)
            else:
                delivered = True
        except Exception:
            _LOGGER.exception("Could not send the weekly appliance digest")
        finally:
            self._weekly_digest_in_flight = False
        if not delivered:
            self._weekly_digest_attempts += 1
            self._weekly_digest_retry_after = now + _WEEKLY_DIGEST_RETRY_DELAY
            return
        self._weekly_digest_attempts = 0
        self._weekly_digest_retry_after = None
        state["last_weekly_digest_key"] = digest_key
        if has_due_weekly:
            # A service call can yield while a new alert is queued or pruned.
            state["weekly"] = [
                item for item in state.get("weekly", ()) if item not in due_weekly
            ]
        self._mark_store_dirty()

    async def _async_dispatch_daily_summary(
        self,
        now: datetime,
        alerts_by_id: dict[tuple[str, datetime | None], AlertEvidence],
    ) -> None:
        state = self._delivery_state()
        queue = state.get("daily", [])
        if not isinstance(queue, list) or not queue:
            return
        local_now = self._local_time(now)
        ready: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for item in queue:
            queued_at = (
                mapping_datetime(item.get("queued_at"))
                if isinstance(item, dict)
                else None
            )
            if (
                queued_at is not None
                and self._local_time(queued_at).date() < local_now.date()
            ):
                ready.append(item)
            elif isinstance(item, dict):
                pending.append(item)
        alerts_by_ready_id: dict[str, AlertEvidence] = {}
        for item in ready:
            key = _queued_alert_key(item)
            alert = alerts_by_id.get(key)
            if (
                alert is not None
                and self._delivery_allowed(alert)
                and self._delivery_decision(alert, now=now)[0].action == "queue_daily"
            ):
                latest = alerts_by_ready_id.get(key[0])
                if (
                    latest is None
                    or alert.timestamp.timestamp() > latest.timestamp.timestamp()
                ):
                    alerts_by_ready_id[key[0]] = alert
        alerts = list(alerts_by_ready_id.values())
        if alerts:
            await notifications.async_create_daily_summary_notification(
                self._coordinator.hass,
                alerts,
                summary_date=(local_now.date() - timedelta(days=1)).isoformat(),
                entry_id=getattr(self._coordinator, "entry_id", None),
            )
            state["last_daily_summary_date"] = local_now.date().isoformat()
        if pending != queue:
            state["daily"] = pending
            self._mark_store_dirty()

    async def async_notify_nilm_virtual_appliances(
        self,
        now: Any,
    ) -> list[AlertEvidence]:
        """Create notifications for published NILM virtual appliance alerts."""
        active_alerts: list[AlertEvidence] = []
        for alert in nilm_virtual_appliance_alerts(self._coordinator, now=now):
            if not self.learning_allows_alert(alert):
                continue
            alert = self._coordinator.evidence_actions.alert_with_feedback(alert)
            alert_id = notifications.notification_id_for_alert(alert)
            if alert.feedback_status != "expected":
                active_alerts.append(alert)
            if alert_id in self.notified_alert_ids:
                continue
            if not any(
                notifications.notification_id_for_alert(stored_alert) == alert_id
                for stored_alert in self._coordinator.store_data.alerts
            ):
                self._coordinator.store_data.alerts.append(alert)
                self._coordinator.store_persistence.mark_dirty()
            await self.async_notify_alert(alert)
        return active_alerts

    async def async_notify_finished_events(
        self,
        events: list[CircuitEvent],
        now: datetime,
    ) -> list[AlertEvidence]:
        """Notify opted-in direct appliances when a retained run stops."""
        alerts: list[AlertEvidence] = []
        for event in events:
            if event.event_type is not EventType.STOP:
                continue
            if str(event.features.get("transition_reason") or "") == (
                "source_data_unavailable"
            ):
                continue
            alert = AlertEvidence(
                timestamp=event.timestamp,
                circuit_id=event.circuit_id,
                severity=Severity.INFO,
                message=(
                    f"{event.circuit_id.replace('_', ' ').title()} finished running."
                ),
                event_type=event.event_type,
                feature="finished_running",
                features={
                    "source_type": "direct_meter",
                    "appliance_key": f"circuit:{event.circuit_id}",
                    "notification_type": "finished_running",
                    "notification_key": event.timestamp.isoformat(),
                    "evaluated_at": now.isoformat(),
                },
            )
            if not self.learning_allows_alert(alert):
                continue
            decision, _, _ = self._delivery_decision(alert)
            if decision.action == "suppress":
                continue
            self._coordinator.store_data.alerts.append(alert)
            self._mark_store_dirty()
            alerts.append(alert)
            await self.async_notify_alert(alert)
        return alerts

    async def async_notify_settings_recommendations_if_needed(self) -> None:
        """Notify again only when the pending set gains a new recommendation."""
        counts = self._coordinator.state.settings_recommendation_count_by_circuit
        total_pending = sum(
            count
            for circuit_id, count in counts.items()
            if not self._circuit_is_learning(circuit_id)
        )
        if total_pending <= 0:
            await notifications.async_dismiss_persistent_notification(
                self._coordinator.hass,
                notifications.settings_recommendation_notification_id(
                    self._coordinator.entry_id
                ),
            )
            if sum(counts.values()) <= 0:
                self.set_settings_recommendation_notification_episode_key(())
            return

        episode_key = self.settings_recommendation_episode_key()
        if episode_key == self.settings_recommendation_notification_episode_key:
            return
        recommendation_ids = _recommendation_ids(episode_key)
        notified_ids = _recommendation_ids(
            self.settings_recommendation_notification_episode_key
        )
        if (
            recommendation_ids is not None
            and notified_ids is not None
            and recommendation_ids <= notified_ids
        ):
            return

        self.set_settings_recommendation_notification_episode_key(episode_key)
        await notifications.async_create_settings_recommendation_notification(
            self._coordinator.hass,
            self._coordinator.entry_id,
            total_pending=total_pending,
        )
        self._coordinator.store_persistence.mark_dirty()
        await self._coordinator.store_persistence.async_save_if_dirty(
            self._coordinator.current_time()
        )

    def settings_recommendation_episode_key(
        self,
    ) -> tuple[tuple[str, ...], ...]:
        """Return the duplicate-suppression key for pending recommendations."""
        parts: list[tuple[str, ...]] = []
        pending_recommendations = (
            self._coordinator.settings_controller.pending_settings_recommendations
        )
        for recommendation in pending_recommendations(self._coordinator.current_time()):
            if self._circuit_is_learning(recommendation.circuit_id):
                continue
            parts.append((str(recommendation.recommendation_id),))
        return self._compact_settings_recommendation_episode_key(tuple(sorted(parts)))

    def set_settings_recommendation_notification_episode_key(
        self,
        episode_key: tuple[tuple[str, ...], ...],
    ) -> None:
        """Persist the latest settings recommendation notification episode key."""
        if episode_key == self.settings_recommendation_notification_episode_key:
            return
        self.settings_recommendation_notification_episode_key = episode_key
        store_data = self._coordinator.store_data
        store_data.settings_recommendation_notification_episode_key = episode_key
        self._coordinator.store_persistence.mark_dirty()

    def _stored_settings_recommendation_episode_key(
        self,
    ) -> tuple[tuple[str, ...], ...]:
        store_data = self._coordinator.store_data
        return self._compact_settings_recommendation_episode_key(
            tuple(
                tuple(str(item) for item in part)
                for part in (
                    store_data.settings_recommendation_notification_episode_key
                )
            )
        )

    def _delivery_decision(
        self, alert: AlertEvidence, *, now: datetime | None = None
    ) -> tuple[Any, str, str]:
        features = dict(alert.features)
        appliance_key = str(
            features.get("appliance_key") or f"circuit:{alert.circuit_id}"
        )
        notification_type = str(features.get("notification_type") or "")
        pump_transition = alert.feature in {
            "pump_incident_opened",
            "pump_incident_cleared",
        }
        if pump_transition:
            category = "unusual_runtime"
        elif notification_type == "lifecycle_update":
            category = "lifecycle_update"
        elif "finished" in notification_type or "finished" in alert.feature:
            category = "finished_running"
        else:
            category = alert_notification_category(alert.feature)
        preferences_by_appliance = getattr(
            self._coordinator.store_data,
            "appliance_notification_preferences",
            {},
        )
        raw = (
            preferences_by_appliance.get(appliance_key, {})
            if isinstance(preferences_by_appliance, dict)
            else {}
        )
        source_type = str(features.get("source_type") or "direct_meter")
        preferences = preferences_from_dict(raw, appliance_key=appliance_key)
        now = self._local_time(now or self._current_time(alert.timestamp))
        cooldowns = self._delivery_state().get("cooldowns", {})
        last_sent = (
            mapping_datetime(cooldowns.get(f"{appliance_key}|{category}"))
            if isinstance(cooldowns, dict)
            else None
        )
        confidence = _float_or_none(features.get("confidence"))
        decision = decide_notification_delivery(
            preferences,
            category=category,
            now=now,
            source_type=source_type,
            confidence=confidence,
            # Pump incident edges already have a persistent, per-episode delivery key.
            last_sent_at=None if pump_transition else last_sent,
        )
        if str(getattr(alert.severity, "value", alert.severity)) == "error":
            decision = type(decision)("send", "critical")
        return decision, appliance_key, category

    def _delivery_state(self) -> dict[str, Any]:
        store_data = self._coordinator.store_data
        state = getattr(store_data, "notification_delivery_state", None)
        if not isinstance(state, dict):
            state = {}
            store_data.notification_delivery_state = state
        return state

    def _remember_lifecycle_episode(
        self,
        circuit_id: str,
        feature: str,
        episode_key: str,
    ) -> bool:
        state = self._delivery_state()
        episodes = state.setdefault("lifecycle_episodes", [])
        if not isinstance(episodes, list):
            episodes = []
            state["lifecycle_episodes"] = episodes
        stored_key = f"{circuit_id}|{episode_key}"
        if stored_key in episodes:
            return False
        if feature == "learning_completed":
            prefix = f"{circuit_id}|learning_completed:"
            episodes[:] = [
                item
                for item in episodes
                if not str(item).startswith(prefix)
            ]
        episodes.append(stored_key)
        del episodes[:-100]
        return True

    @staticmethod
    def _is_lifecycle_alert(alert: AlertEvidence) -> bool:
        return alert.features.get("notification_type") == "lifecycle_update"

    @staticmethod
    def _is_actionable_alert(alert: AlertEvidence) -> bool:
        return alert.severity in {Severity.WARNING, Severity.ERROR}

    @staticmethod
    def _appliance_key(alert: AlertEvidence) -> str:
        return str(
            alert.features.get("appliance_key")
            or f"circuit:{alert.circuit_id}"
        )

    def _lifecycle_message(
        self,
        circuit_id: str,
        feature: str,
        *,
        display_name: str = "",
    ) -> str:
        if not display_name:
            registry = getattr(self._coordinator, "circuit_registry", None)
            config_for_circuit = getattr(registry, "config_for_circuit", None)
            config = (
                config_for_circuit(circuit_id)
                if callable(config_for_circuit)
                else None
            )
            display_name = str(getattr(config, "name", "") or circuit_id)
        return _LIFECYCLE_MESSAGES[feature].format(
            appliance=display_name
        )

    def _queue_notification(
        self,
        *,
        alert: AlertEvidence,
        appliance_key: str,
        category: str,
        action: str,
        defer_until: datetime | None,
    ) -> None:
        alert_id = notifications.notification_id_for_alert(alert)
        state = self._delivery_state()
        queue_key = {
            "defer": "deferred",
            "queue_daily": "daily",
            "queue_weekly": "weekly",
        }[action]
        queue = state.setdefault(queue_key, [])
        if not isinstance(queue, list):
            queue = []
            state[queue_key] = queue
        queue.append(
            {
                "alert_id": alert_id,
                "alert_timestamp": alert.timestamp.isoformat(),
                "appliance_key": appliance_key,
                "category": category,
                "queued_at": self._current_time().isoformat(),
                "defer_until": defer_until.isoformat() if defer_until else None,
            }
        )
        del queue[:-100]
        if action in {"queue_daily", "queue_weekly"} and category != "lifecycle_update":
            recovery_ids = state.setdefault("summary_recovery_alert_ids", [])
            if not isinstance(recovery_ids, list):
                recovery_ids = []
                state["summary_recovery_alert_ids"] = recovery_ids
            if alert_id not in recovery_ids:
                recovery_ids.append(alert_id)
                del recovery_ids[:-100]
        self._mark_store_dirty()

    def _set_summary_recovery_alert_ids(
        self,
        state: dict[str, Any],
        alert_ids: set[str],
    ) -> None:
        retained = sorted(alert_ids)[-100:]
        if state.get("summary_recovery_alert_ids") == retained:
            return
        state["summary_recovery_alert_ids"] = retained
        self._mark_store_dirty()

    def _record_delivery(
        self,
        appliance_key: str,
        category: str,
        now: datetime,
    ) -> None:
        state = self._delivery_state()
        cooldowns = state.setdefault("cooldowns", {})
        if not isinstance(cooldowns, dict):
            cooldowns = {}
            state["cooldowns"] = cooldowns
        cooldowns[f"{appliance_key}|{category}"] = now.isoformat()
        if len(cooldowns) > 100:
            oldest = next(iter(cooldowns))
            cooldowns.pop(oldest, None)
        self._mark_store_dirty()

    def _mark_store_dirty(self) -> None:
        persistence = getattr(self._coordinator, "store_persistence", None)
        mark_dirty = getattr(persistence, "mark_dirty", None)
        if callable(mark_dirty):
            mark_dirty()

    async def _async_send_mobile_digest(
        self,
        digest: Any,
        settings: dict[str, Any],
    ) -> bool:
        service = str(settings.get("notify_service") or "").strip()
        domain, _, service_name = service.partition(".")
        services = getattr(self._coordinator.hass, "services", None)
        call = getattr(services, "async_call", None)
        has_service = getattr(services, "has_service", None)
        if (
            domain != "notify"
            or not service_name
            or not callable(call)
            or (callable(has_service) and not has_service(domain, service_name))
        ):
            _LOGGER.warning(
                "Weekly appliance digest notify service is unavailable: %r", service
            )
            return False
        counts = [
            (len(digest.biggest_changes), "meaningful changes"),
            (len(digest.top_energy_users), "top energy users"),
            (len(digest.observed_alerts), "observed alerts"),
            (len(digest.unresolved_items), "unresolved items"),
            (len(digest.nilm_review_items), "NILM review items"),
            (len(digest.load_shift_opportunities), "load-shifting opportunities"),
        ]
        message = "; ".join(
            f"{count} {label}" for count, label in counts if count
        )
        await call(
            domain,
            service_name,
            {
                "title": "Weekly Appliance Digest",
                "message": f"{message}." if message else "No digest items.",
            },
            blocking=True,
        )
        return True

    def _current_time(self, fallback: datetime | None = None) -> datetime:
        clock = getattr(self._coordinator, "current_time", None)
        if callable(clock):
            return clock()
        return fallback or datetime.now().astimezone()

    def _local_time(self, value: datetime) -> datetime:
        configured_zone = str(
            getattr(
                getattr(self._coordinator.hass, "config", None),
                "time_zone",
                "UTC",
            )
            or "UTC"
        )
        try:
            return value.astimezone(ZoneInfo(configured_zone))
        except (KeyError, ValueError):
            return value.astimezone(ZoneInfo("UTC"))


def _recommendation_ids(
    episode_key: tuple[tuple[str, ...], ...],
) -> set[str] | None:
    """Return recommendation IDs when the stored key is not compacted."""
    if episode_key and episode_key[0][:1] == ("version",):
        return None
    return {part[0] for part in episode_key if part}


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _queued_alert_key(item: dict[str, Any]) -> tuple[str, datetime | None]:
    occurred = mapping_datetime(item.get("alert_timestamp"))
    return (
        str(item.get("alert_id") or ""),
        occurred.astimezone(UTC) if occurred else None,
    )


def _items_with_weekly_queue(
    items: list[dict[str, Any]],
    queued_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Mark queued appliance findings in the completed-week digest inputs."""
    combined = [dict(item) for item in items]
    by_key = {
        str(item.get("appliance_key") or ""): item
        for item in combined
        if item.get("appliance_key")
    }
    for queued in queued_items:
        appliance_key = str(queued.get("appliance_key") or "").strip()
        if not appliance_key:
            continue
        category = str(queued.get("category") or "")
        status = "nilm_review_needed" if category.startswith("nilm") else "observed"
        item = by_key.get(appliance_key)
        if item is not None:
            if str(item.get("status") or "normal") == "normal":
                item["status"] = status
            continue
        item = {
            "appliance_key": appliance_key,
            "display_name": appliance_key.split(":", 1)[-1].replace("_", " ").title(),
            "energy_kwh": 0.0,
            "normal_energy_kwh": 0.0,
            "confidence": 1.0,
            "status": status,
            "comparable_energy": False,
        }
        combined.append(item)
        by_key[appliance_key] = item
    return combined
