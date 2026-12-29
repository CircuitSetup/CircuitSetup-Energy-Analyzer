from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_report_event

from ..models import CircuitConfig, SensorRole
from ..normalize import STALE_AFTER
from ..notifications import POWER_QUALITY_ALERT_FEATURES
from ..power_quality import (
    MAX_QUALITY_AGE_SECONDS,
    QUALITY_ALIGNMENT_SECONDS,
    QUALITY_SECONDARY_ROLES,
)
from ..profiles import supports_power_quality_analysis

LOOP_LAG_SAMPLE_SECONDS = 0.1


class SourceUpdateManager:
    """Manage source entity listener lifecycle and debounced updates."""

    def __init__(
        self,
        coordinator: Any,
        *,
        track_state_change_event: Callable[..., Any] | None,
        debounce_seconds: float,
        max_batch_seconds: float | None = None,
        analysis_interval_seconds: float = 0.0,
    ) -> None:
        self._coordinator = coordinator
        self._track_state_change_event = track_state_change_event
        self._debounce_seconds = debounce_seconds
        self._max_batch_seconds = max(
            debounce_seconds if max_batch_seconds is None else max_batch_seconds,
            debounce_seconds,
        )
        self._analysis_interval_seconds = max(float(analysis_interval_seconds), 0.0)
        self.source_entities: tuple[str, ...] = ()
        self.pending_source_update_entities: tuple[str, ...] = ()
        self.last_source_update_entities: tuple[str, ...] = ()
        self._pending_source_update_entities: set[str] = set()
        self._source_update_task: asyncio.Task[Any] | None = None
        self._analysis_update_task: asyncio.Task[Any] | None = None
        self._pending_analysis_entities: set[str] = set()
        self._batch_started_at: float | None = None
        self._latest_source_update_at: float | None = None
        self._unsub_state_change: Any = None
        self._unsub_quality_reports: Callable[[], None] | None = None
        self._quality_configs: list[CircuitConfig] = []
        self._quality_expiry_handle: asyncio.TimerHandle | None = None
        self._power_expiry_handle: asyncio.TimerHandle | None = None
        self._loop_lag_handle: asyncio.TimerHandle | None = None

    @property
    def source_update_task(self) -> asyncio.Task[Any] | None:
        return self._source_update_task

    @property
    def analysis_update_task(self) -> asyncio.Task[Any] | None:
        return self._analysis_update_task

    @property
    def pending_analysis_entities(self) -> tuple[str, ...]:
        return tuple(sorted(self._pending_analysis_entities))

    async def async_start(self, source_entities: Iterable[str]) -> None:
        """Start listening to configured source entity state changes."""
        self._stop_quality_reports()
        self.cancel_pending_source_update()
        self._coordinator.started = True
        self._schedule_loop_lag_sample()
        self.replace_state_listener(source_entities)
        if self._unsub_state_change is not None:
            self._start_quality_reports()

    def replace_state_listener(self, source_entities: Iterable[str]) -> None:
        """Rebind state changes without discarding queued samples or quality reports."""
        if self._unsub_state_change is not None:
            self._unsub_state_change()
            self._unsub_state_change = None

        self.source_entities = tuple(source_entities)

        if self._track_state_change_event is None or not self.source_entities:
            return

        try:
            self._unsub_state_change = self._track_state_change_event(
                self._coordinator.hass,
                list(self.source_entities),
                self.async_handle_source_state_change,
            )
        except AttributeError:
            self._unsub_state_change = None

    def _start_quality_reports(self) -> None:
        """Observe unchanged meter writes without counting coordinator refreshes."""
        owner = self._coordinator
        if not hasattr(getattr(owner.hass, "bus", None), "async_listen"):
            return
        watts: set[str] = set()
        sources: set[str] = set()
        for config in owner.circuit_configs:
            if not supports_power_quality_analysis(config) or not any(
                s.role in QUALITY_SECONDARY_ROLES for s in config.sensors
            ):
                continue
            self._quality_configs.append(config)
            for sensor in config.sensors:
                if sensor.role is SensorRole.REAL_POWER:
                    watts.add(sensor.entity_id)
                elif sensor.role in QUALITY_SECONDARY_ROLES:
                    sources.add(sensor.entity_id)
        watts.intersection_update(self.source_entities)
        if not watts:
            return
        reports = owner.source_samples.quality_reports

        @callback
        def reported(event):
            entity = event.data["entity_id"]
            stamp = getattr(event.data.get("new_state"), "last_reported", None)
            if not isinstance(stamp, datetime) or stamp.tzinfo is None:
                return
            if entity in reports and stamp <= reports[entity]:
                return
            reports[entity] = stamp
            if entity in watts:
                self._queue_source_update(entity)

        self._unsub_quality_reports = async_track_state_report_event(
            owner.hass,
            list(watts | sources.intersection(self.source_entities)),
            reported,
        )

    def _stop_quality_reports(self) -> None:
        self._quality_configs.clear()
        if self._unsub_quality_reports is not None:
            self._unsub_quality_reports()
            self._unsub_quality_reports = None
            self._coordinator.source_samples.quality_reports.clear()

    async def async_stop(self) -> None:
        """Stop listening to source entity state changes."""
        self._stop_quality_reports()
        if self._unsub_state_change is not None:
            self._unsub_state_change()
            self._unsub_state_change = None
        self._coordinator.started = False
        self._cancel_loop_lag_sample()
        for pending_task in (self._source_update_task, self._analysis_update_task):
            if (
                pending_task is not None
                and pending_task is not asyncio.current_task()
                and not pending_task.done()
            ):
                pending_task.cancel()
                with suppress(asyncio.CancelledError):
                    await pending_task
        self.cancel_pending_source_update()

    def schedule_quality_expiry(self) -> None:
        """Recheck active alerts once if their meter stops reporting."""
        if self._quality_expiry_handle is not None:
            self._quality_expiry_handle.cancel()
            self._quality_expiry_handle = None
        if not self._coordinator.started:
            return
        active = self._coordinator.state.active_alerts_by_circuit
        earliest = min(
            (
                (alert.timestamp, sensor.entity_id)
                for config in self._coordinator.circuit_configs
                for alert in active.get(config.circuit_id, ())
                if alert.feature in POWER_QUALITY_ALERT_FEATURES
                for sensor in config.sensors
                if sensor.role is SensorRole.REAL_POWER
            ),
            default=None,
        )
        if earliest:
            stamp, entity = earliest
            age = (self._coordinator.current_time() - stamp).total_seconds()
            self._quality_expiry_handle = asyncio.get_running_loop().call_later(
                max(0, MAX_QUALITY_AGE_SECONDS + 0.001 - age),
                self._queue_source_update,
                entity,
            )

    def schedule_power_expiry(self) -> None:
        """Refresh displayed watts when the oldest required source becomes stale."""
        if self._power_expiry_handle is not None:
            self._power_expiry_handle.cancel()
            self._power_expiry_handle = None
        if not self._coordinator.started:
            return
        observations = self._coordinator.state.latest_real_power_observation_by_circuit
        oldest = min(
            (
                item.source_updated_at
                for item in observations.values()
                if item.available and item.source_updated_at is not None
            ),
            default=None,
        )
        if oldest is not None:
            # Normalization accepts a source at exactly STALE_AFTER.
            expires_at = oldest + STALE_AFTER + timedelta(microseconds=1)
            delay = max(
                0.0, (expires_at - self._coordinator.current_time()).total_seconds()
            )
            self._power_expiry_handle = asyncio.get_running_loop().call_later(
                delay, self._coordinator.refresh_source_values
            )

    def _cancel_loop_lag_sample(self) -> None:
        if self._loop_lag_handle is not None:
            self._loop_lag_handle.cancel()
            self._loop_lag_handle = None

    def _schedule_loop_lag_sample(self) -> None:
        self._cancel_loop_lag_sample()
        loop = asyncio.get_running_loop()
        due_at = loop.time() + LOOP_LAG_SAMPLE_SECONDS
        self._loop_lag_handle = loop.call_at(due_at, self._record_loop_lag, due_at)

    def _record_loop_lag(self, due_at: float) -> None:
        self._loop_lag_handle = None
        if not self._coordinator.started:
            return
        self._coordinator._record_runtime_performance(
            "event_loop_lag", max(asyncio.get_running_loop().time() - due_at, 0.0)
        )
        self._schedule_loop_lag_sample()

    async def async_handle_source_state_change(self, event: Any) -> None:
        """Handle Home Assistant source state changes."""
        self._queue_source_update(_event_entity_id(event))

    def _queue_source_update(self, entity_id: str) -> None:
        now = asyncio.get_running_loop().time()
        if not self._pending_source_update_entities:
            self._batch_started_at = now
        self._latest_source_update_at = now
        if entity_id:
            self._pending_source_update_entities.add(entity_id)
        self.pending_source_update_entities = tuple(
            sorted(self._pending_source_update_entities)
        )
        if (
            self._source_update_task is not None
            and not self._source_update_task.done()
        ):
            return
        self._source_update_task = asyncio.create_task(
            self.async_process_debounced_source_update()
        )

    async def async_process_debounced_source_update(self) -> None:
        """Process one analyzer update for a burst of source state changes."""
        try:
            await self._async_wait_for_source_update_batch()
            changed_entities = tuple(sorted(self._pending_source_update_entities))
            self._pending_source_update_entities.clear()
            self.pending_source_update_entities = ()
            self._batch_started_at = None
            self.last_source_update_entities = changed_entities
            if not self._coordinator.started:
                return
            ingest = getattr(self._coordinator, "async_ingest_source_update", None)
            if ingest is not None:
                loop = asyncio.get_running_loop()
                started_at = loop.time()
                try:
                    await ingest(changed_entities=changed_entities)
                finally:
                    self._coordinator._record_runtime_performance(
                        "source_ingest",
                        loop.time() - started_at,
                    )
            self._pending_analysis_entities.update(changed_entities)
            if self._analysis_interval_seconds <= 0.0:
                await self.async_process_pending_analysis()
            elif (
                self._analysis_update_task is None
                or self._analysis_update_task.done()
            ):
                self._analysis_update_task = asyncio.create_task(
                    self.async_process_pending_analysis()
                )
        except asyncio.CancelledError:
            self._pending_source_update_entities.clear()
            self.pending_source_update_entities = ()
            self._source_update_task = None
            raise
        finally:
            if self._source_update_task is asyncio.current_task():
                self._source_update_task = None
                if self._coordinator.started and self._pending_source_update_entities:
                    self.pending_source_update_entities = tuple(
                        sorted(self._pending_source_update_entities)
                    )
                    self._source_update_task = asyncio.create_task(
                        self.async_process_debounced_source_update()
                    )

    async def async_process_pending_analysis(self) -> None:
        """Run one latest-state analysis pass without building an event backlog."""
        current_task = asyncio.current_task()
        try:
            if self._analysis_interval_seconds > 0.0:
                await asyncio.sleep(self._analysis_interval_seconds)
            alignment_delay = self._quality_alignment_delay()
            changed_entities = tuple(sorted(self._pending_analysis_entities))
            self._pending_analysis_entities.clear()
            # Leave writes during this bounded wait queued for the next pass.
            if alignment_delay:
                await asyncio.sleep(alignment_delay)
            if not self._coordinator.started or not changed_entities:
                return
            loop = asyncio.get_running_loop()
            started_at = loop.time()
            try:
                await self._coordinator.async_process_update(
                    changed_entities=changed_entities
                )
            finally:
                self._coordinator._record_runtime_performance(
                    "source_update",
                    loop.time() - started_at,
                )
        except asyncio.CancelledError:
            raise
        finally:
            if self._analysis_update_task is current_task:
                self._analysis_update_task = None
            if self._coordinator.started and self._pending_analysis_entities:
                self._analysis_update_task = asyncio.create_task(
                    self.async_process_pending_analysis()
                )

    def _quality_alignment_delay(self) -> float:
        if not self._quality_configs or not self._coordinator.started:
            return 0.0
        owner = self._coordinator
        now = owner.current_time()
        delay = 0.0
        for config in self._quality_configs:
            if not any(
                sensor.entity_id in self._pending_analysis_entities
                or sensor.entity_id in self._pending_source_update_entities
                for sensor in config.sensors
            ):
                continue
            states = owner.source_samples.source_states_for(config, now)
            watts = [
                states[sensor.entity_id].last_updated
                for sensor in config.sensors
                if sensor.role is SensorRole.REAL_POWER and sensor.entity_id in states
            ]
            if not watts or any(stamp.tzinfo is None for stamp in watts):
                continue
            latest = max(watts)
            age = (now - latest).total_seconds()
            if not 0 <= age < QUALITY_ALIGNMENT_SECONDS:
                continue
            oldest_aligned = latest - timedelta(seconds=QUALITY_ALIGNMENT_SECONDS)
            if any(
                sensor.entity_id not in states
                or states[sensor.entity_id].last_updated.tzinfo is None
                or states[sensor.entity_id].last_updated < oldest_aligned
                for sensor in config.sensors
                if sensor.role is SensorRole.REAL_POWER
                or sensor.role in QUALITY_SECONDARY_ROLES
            ):
                delay = max(delay, QUALITY_ALIGNMENT_SECONDS - age)
        return delay

    async def _async_wait_for_source_update_batch(self) -> None:
        while True:
            now = asyncio.get_running_loop().time()
            started_at = self._batch_started_at
            if started_at is None:
                started_at = now
            latest_at = self._latest_source_update_at
            if latest_at is None:
                latest_at = started_at
            quiet_remaining = self._debounce_seconds - (now - latest_at)
            max_remaining = self._max_batch_seconds - (now - started_at)
            if quiet_remaining <= 0 or max_remaining <= 0:
                return
            await asyncio.sleep(min(quiet_remaining, max_remaining))

    def cancel_pending_source_update(self) -> None:
        """Cancel queued source-state processing during restart/unload."""
        if self._quality_expiry_handle is not None:
            self._quality_expiry_handle.cancel()
            self._quality_expiry_handle = None
        if self._power_expiry_handle is not None:
            self._power_expiry_handle.cancel()
            self._power_expiry_handle = None
        if self._source_update_task is not None and not self._source_update_task.done():
            self._source_update_task.cancel()
        if (
            self._analysis_update_task is not None
            and not self._analysis_update_task.done()
        ):
            self._analysis_update_task.cancel()
        self._source_update_task = None
        self._analysis_update_task = None
        self._pending_source_update_entities.clear()
        self._pending_analysis_entities.clear()
        self.pending_source_update_entities = ()
        self._batch_started_at = None
        self._latest_source_update_at = None


def _event_entity_id(event: Any) -> str:
    data = getattr(event, "data", {})
    if not isinstance(data, Mapping):
        return ""
    return str(data.get("entity_id") or "").strip()
