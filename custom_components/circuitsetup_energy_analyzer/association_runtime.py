"""Entry-owned listeners and checkpoints for sensor-assisted identification."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import timedelta
from math import isfinite
from statistics import median
from typing import Any

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, callback
from homeassistant.helpers import entity_registry
from homeassistant.helpers.event import async_track_state_change_event

from .const import CONF_ADVANCED_SETTINGS
from .models import NilmSourceKind, PowerFlowMode, SensorRole
from .normalize import STALE_AFTER
from .profiles import nilm_detection_enabled, nilm_source_kind
from .sensor_associations import (
    RETENTION,
    Learner,
    activity,
    compatible,
    discover,
    transition,
)
from .watch_context import WATCH_STATUS_PROFILES, watch_domains

_LOGGER = logging.getLogger(__name__)
QUEUE_LIMIT = 2048


class AssociationRuntime:
    """Only state transitions and significant power changes schedule work."""

    def __init__(self, owner, store):
        self.owner = owner
        self.store = store
        self.enabled = owner.options.get("sensor_associations_enabled") is True
        self.configs = {
            c.circuit_id: c
            for c in owner.circuit_configs
            if self.enabled
            and c.power_flow != PowerFlowMode.GENERATION
            and (not nilm_source_kind(c) or nilm_detection_enabled(c))
        }
        self._mains = {
            k
            for k, c in self.configs.items()
            if nilm_source_kind(c) == NilmSourceKind.MAINS
        }
        self.identity = {
            key: [
                c.mode.value,
                c.appliance_profile.value,
                sorted([s.entity_id, s.role.value, s.leg or ""] for s in c.sensors),
            ]
            for key, c in self.configs.items()
        }
        self.subscribed = frozenset()
        self.skipped = self.dropped = self.revision = 0
        self._previous = {}
        self._after = {}
        self._noise = {}
        self._pending = deque(maxlen=QUEUE_LIMIT)
        self._model = Learner()
        self._rows = []
        self._decisions = {}
        self._lock = asyncio.Lock()
        self._timer = self._task = self._unsub = None
        self._startup = None
        self._stopped = False
        self._dirty = False
        self._last_save = owner.current_time() if self.enabled else None

    async def async_start(self):
        if not self.configs or self._unsub or self._startup:
            return
        self._stopped = False
        hass = self.owner.hass
        if getattr(hass, "state", None) is CoreState.starting:
            self._startup = hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, self._after_start
            )
            return
        excluded = set(self.owner.options.get("sensor_associations_exclude", []))
        for config in self.owner.circuit_configs:
            excluded.update(s.entity_id for s in config.sensors)
        registry = entity_registry.async_get(hass)
        ids, self.skipped = discover(
            hass.states.async_all(), registry.entities, excluded
        )
        self.subscribed = frozenset(ids)
        if self.store:
            try:
                data = await self.store.async_load()
                if data:
                    valid = {
                        key
                        for key, identity in self.identity.items()
                        if data["identity"].get(key) == identity
                    }
                    now = self.owner.current_time().timestamp()
                    self._after.update(dict.fromkeys(valid, now))
                    await self.owner.pipeline.async_run(
                        self._model.restore,
                        data,
                        valid,
                        self.subscribed,
                        now,
                        operation="association_restore",
                    )
                    self._rows = await self.owner.pipeline.async_run(
                        self._model.candidates,
                        now,
                        operation="association_restore",
                    )
                    for token, choice in data["decisions"].items():
                        key, _, _, watts = token.rsplit("|", 3)
                        if (
                            key in valid
                            and int(watts) > 0
                            and choice in {"confirm", "ignore"}
                            and len(self._decisions) < 512
                        ):
                            self._decisions[token] = choice
            except Exception:
                # Future or invalid optional checkpoints must remain recoverable.
                _LOGGER.warning("Could not load sensor associations", exc_info=True)
                self.store = None
                self._model = Learner()
                self._rows = []
                self._decisions.clear()
        if self._stopped or not ids:
            return
        self._unsub = async_track_state_change_event(hass, list(ids), self.handle)

    async def _after_start(self, _event):
        self._startup = None
        if not self._stopped:
            await self.async_start()

    @callback
    def handle(self, event):
        data = event.data
        entity = data["entity_id"]
        if entity not in self.subscribed:
            return
        new = data.get("new_state")
        active = transition(data.get("old_state"), new)
        if active is None:
            return
        stamp = new.last_updated
        if abs(self.owner.current_time() - stamp) <= timedelta(seconds=30):
            self._enqueue("signal", entity, stamp.timestamp(), active)

    def maintenance_boundary(self, key, now):
        """Keep transitions on this circuit on their own side of a pause."""
        if key in self.configs:
            self._previous.pop(key, None)
            self._after[key] = now.timestamp()
            if self.subscribed:
                self._enqueue("gap", key, self._after[key])

    def observe(self, config, sample):
        key = config.circuit_id
        if not self.subscribed or key not in self.configs:
            return
        stamp = dict(sample.source_updated_at_by_role).get(SensorRole.REAL_POWER)
        watts = sample.real_power
        previous = self._previous.get(key)
        if (
            stamp is None
            or watts is None
            or not isfinite(watts)
            or self.owner.store_data.maintenance_by_circuit.get(key, {}).get("active")
            or not timedelta(0) <= sample.timestamp - stamp <= STALE_AFTER
        ):
            if self._previous.pop(key, None):
                self._enqueue("gap", key)
            return
        when = stamp.timestamp()
        since = self._after.get(key, 0)
        if when < since or (previous and previous[0] >= when):
            return
        self._previous[key] = (when, watts, sample.reactive_power)
        if not previous:
            return
        last, before, previous_var = previous
        cadence = when - last
        if cadence > STALE_AFTER.total_seconds():
            self._enqueue("gap", key)
            return
        delta = watts - before
        if key not in self._noise:
            self._noise[key] = deque(maxlen=24)
        noise = self._noise[key]
        # A change-only meter may report nothing but alternating on/off steps.
        # Repeated steps of equal size must not raise their own detection floor.
        floor = 4
        if len(noise) >= 6:
            center = median(noise)
            floor = max(floor, 3 * median(abs(n - center) for n in noise))
        if abs(delta) < 40:
            noise.append(abs(delta))
        if abs(delta) >= floor:
            var = None
            if previous_var is not None and sample.reactive_power is not None:
                var = sample.reactive_power - previous_var
            self._enqueue(
                "step", key, when, before, delta, min(30, max(10, cadence)), var, since
            )

    def _enqueue(self, *event):
        if len(self._pending) == QUEUE_LIMIT:
            self.dropped += 1
        self._pending.append(event)
        if self._timer is None and self._task is None:
            self._timer = asyncio.get_running_loop().call_later(0.5, self._schedule)

    def _schedule(self):
        self._timer = None
        self._task = self.owner.hass.async_create_task(self.async_drain())

    def _process(self, events, now):
        for method, *args in events:
            getattr(self._model, method)(*args)
        return self._model.candidates(now)

    async def async_drain(self):
        """Run one serialized batch on the existing measured executor."""
        if self._timer:
            self._timer.cancel()
            self._timer = None
        try:
            async with self._lock:
                if not self._pending:
                    return
                events = tuple(self._pending)
                self._pending.clear()
                now = self.owner.current_time()
                rows = await self.owner.pipeline.async_run(
                    self._process,
                    events,
                    now.timestamp(),
                    operation="sensor_associations",
                )
                if rows != self._rows:
                    self._rows = rows
                    self.revision += 1
                self._dirty = True
                if now - self._last_save >= timedelta(hours=1):
                    await self._save()
        finally:
            self._task = None
            if self._pending and self._unsub and not self._timer:
                self._timer = asyncio.get_running_loop().call_later(0.5, self._schedule)

    async def _save(self):
        if self.store and self._dirty:
            data = await self.owner.pipeline.async_run(
                self._model.snapshot,
                self.owner.current_time().timestamp(),
                operation="association_checkpoint",
            )
            data.update(identity=self.identity, decisions=dict(self._decisions))
            try:
                await self.store.async_save(data)
            except Exception:
                self._last_save = self.owner.current_time()
                _LOGGER.exception("Failed to checkpoint sensor associations")
                return False
            self._last_save = self.owner.current_time()
            self._dirty = False
        return True

    async def async_stop(self):
        self._stopped = True
        if self._startup:
            self._startup()
            self._startup = None
        if self._unsub:
            self._unsub()
            self._unsub = None
        self.subscribed = frozenset()
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._task:
            await self._task
        await self.async_drain()
        await self._save()
        self._previous.clear()

    async def reset(self, key):
        if key not in self.configs:
            return
        async with self._lock:
            self._previous.pop(key, None)
            self._noise.pop(key, None)
            self._pending = deque(
                (e for e in self._pending if e[1] != key), maxlen=QUEUE_LIMIT
            )
            self._model.forget(key)
            self._rows = [r for r in self._rows if r["circuit_id"] != key]
            self._decisions = {
                k: v for k, v in self._decisions.items() if not k.startswith(key + "|")
            }
            self._dirty = True
            self.revision += 1
            await self._save()

    def _decision_token(self, key, row):
        prefix = f"{key}|{row['entity_id']}|{row['relationship']}|"
        for token in self._decisions:
            if token.startswith(prefix) and compatible(
                float(token[len(prefix) :]), row["watts"]
            ):
                return token
        return prefix + str(round(row["watts"]))

    def _candidate_rows(self, key):
        config = self.configs.get(key)
        if not config:
            return []
        now = self.owner.current_time().timestamp()
        eligible, ignored = [], []
        for row in self._rows:
            circuit = row["circuit_id"]
            if circuit != key and key not in self._mains:
                continue
            if now - row["evidence"]["start"] > RETENTION:
                continue
            entity = row["entity_id"]
            state = self.owner.hass.states.get(entity)
            if activity(state) is None or entity not in self.subscribed:
                continue
            token = self._decision_token(circuit, row)
            decision = self._decisions.get(token)
            item = {**row, "id": token, "decision": decision}
            if decision == "ignore":
                ignored.append({**item, "assist": False})
            else:
                eligible.append(item)
        result = []
        settings = self.owner.watch._advanced(key)
        for row in self._model.rank(eligible, self._mains) + ignored:
            if row["circuit_id"] != key:
                continue
            entity = row["entity_id"]
            state = self.owner.hass.states.get(entity)
            domain = entity.partition(".")[0]
            status = row["relationship"] == "sustained" and (
                domain != "binary_sensor"
                or state.attributes.get("device_class") in {None, "running"}
            )
            result.append(
                {
                    **row,
                    "entry_id": self.owner.entry_id,
                    "name": state.attributes.get("friendly_name") or entity,
                    "can_map_status": status
                    and not nilm_source_kind(config)
                    and not settings.get("watch_status_entity")
                    and settings.get("watch_learning_enabled", True)
                    and config.appliance_profile in WATCH_STATUS_PROFILES
                    and domain in watch_domains("watch_status_entity"),
                    "can_reference": status
                    and domain in {"switch", "binary_sensor", "input_boolean"},
                }
            )
        return result[:16]

    def rows(self, key):
        candidates = self._candidate_rows(key)
        if key not in self.configs:
            return candidates
        visible_ids = {row["id"] for row in candidates}
        for token, decision in self._decisions.items():
            circuit_id, entity_id, relationship, watts = token.rsplit("|", 3)
            if circuit_id != key or token in visible_ids:
                continue
            candidates.append(
                {
                    "id": token,
                    "entry_id": self.owner.entry_id,
                    "circuit_id": circuit_id,
                    "entity_id": entity_id,
                    "name": entity_id,
                    "relationship": relationship,
                    "watts": int(watts),
                    "decision": decision,
                    "can_map_status": False,
                    "can_reference": False,
                    "saved_only": True,
                }
            )
        return candidates

    async def review(self, key, token, action):
        """Allow restoring saved decisions and editing current candidates."""
        async with self._lock:
            if (
                not isinstance(key, str)
                or key not in self.configs
                or not isinstance(token, str)
                or action not in ("ignore", "restore", "confirm", "map_status")
            ):
                raise ValueError("Invalid sensor association")
            if action == "restore":
                if token not in self._decisions or token.rsplit("|", 3)[0] != key:
                    raise ValueError("Invalid sensor association")
            else:
                row = next(
                    (r for r in self._candidate_rows(key) if r["id"] == token), None
                )
                if row is None:
                    raise ValueError("Invalid sensor association")
            if self.store is None:
                raise ValueError("Sensor association storage unavailable")
            if (
                action != "restore"
                and token not in self._decisions
                and len(self._decisions) >= 512
            ):
                raise ValueError("Restore an old decision before saving another")
            if action == "map_status":
                settings = dict(self.owner.watch._advanced(key))
                if (
                    not row["can_map_status"]
                    or settings.get("watch_status_entity")
                    or not settings.get("watch_learning_enabled", True)
                ):
                    raise ValueError("Cannot change this operating status")
                settings["watch_status_entity"] = row["entity_id"]
            previous = self._decisions.copy()
            if action == "restore":
                self._decisions.pop(token, None)
            else:
                self._decisions[token] = "confirm" if action == "map_status" else action
            self._dirty = True
            self.revision += 1
            if not await self._save():
                self._decisions = previous
                raise ValueError("Could not save association")
            if action == "map_status":
                await self.owner.async_replace_advanced_settings(key, settings)
                await self.owner.config_entry_controller.async_update_options(
                    {CONF_ADVANCED_SETTINGS: self.owner.options[CONF_ADVANCED_SETTINGS]}
                )
        if action == "map_status":
            await self.owner.config_entry_controller.async_reload()

    def diagnostics(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "subscribed": len(self.subscribed),
            "skipped": self.skipped,
            "queue_depth": len(self._pending),
            "dropped": self.dropped,
            "candidates": len(self._model.rank(self._rows, self._mains)),
            "evaluations": self._model.evaluations,
            "busy_skipped": self._model.busy_skipped,
        }
