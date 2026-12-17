"""Entry-scoped, passive appliance Watch and independent bounded checkpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from math import isfinite
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_report_event

from .appliance_watch import (
    MAX_STAGES,
    StageTracker,
    supports_watch,
)
from .const import (
    CONF_ADVANCED_SETTINGS,
    CONF_EXPECTS_WATER_FLOW,
    CONF_LINKED_FLOW_SENSOR_ENTITIES,
    CONF_LINKED_THERMOSTAT_ENTITIES,
    CONF_WATER_FLOW_CORRELATION_ENABLED,
    DEFAULT_WATER_FLOW_CORRELATION_ENABLED,
)
from .context_sources import (
    flow_entities_for_settings,
    thermostat_mappings_for_settings,
)
from .local_time import local_date
from .managers.source_samples import SourceSampleBuilder
from .models import ApplianceProfile, CircuitConfig, SensorRole
from .normalize import NormalizedCircuitSample
from .profiles import HVAC_THERMOSTAT_PROFILES, WATER_PUMP_PROFILES, is_shared_furnace
from .storage import RETENTION_WINDOWS
from .watch_context import (
    WATCH_STATE_FIELDS,
    activity_context,
    read_watch_context,
    read_watch_electrical,
    watch_context_entities,
)

_LOGGER = logging.getLogger(__name__)
_CHECKPOINT = timedelta(hours=1)


def _identity(config: CircuitConfig, settings: Mapping, zone: str | None) -> str:
    # A new measurement path needs a clean reference, even with the same name.
    sensors = sorted(
        (s.entity_id, s.role.value, s.leg or "", s.unit or "") for s in config.sensors
    )
    values = (
        config.appliance_profile.value,
        config.mode.value,
        sensors,
        watch_context_entities(settings),
        zone,
    )
    # Moving the same entity between status and watts changes the label semantics.
    if settings.get("watch_charging_power_entity"):
        values += (settings["watch_charging_power_entity"],)
    if any(settings.get(key) for key in WATCH_STATE_FIELDS):
        values += tuple(tuple(settings.get(key, ())) for key in WATCH_STATE_FIELDS)
    if not settings.get("watch_learning_enabled", True):
        values += (False,)
    return hashlib.sha256(repr(values).encode()).hexdigest()


def _checkpoint(tracker: StageTracker, identity: str) -> dict:
    # Closed day records and learned references are immutable after publication.
    return {
        "identity": identity,
        "anchors": deepcopy(tracker.anchors),
        "days": tracker.days.copy(),
        "today": deepcopy(tracker.today),
        "reference": tracker.result["reference"],
        "last": tracker.last.isoformat() if tracker.last else None,
        "weights": deepcopy(tracker._weights),
    }


def _finite(value: Any) -> bool:
    return type(value) in (float, int) and isfinite(value)


def _check_rows(rows: dict, required: tuple[str, ...]) -> None:
    if not isinstance(rows, dict) or len(rows) > MAX_STAGES:
        raise ValueError("invalid stage count")
    for row in rows.values():
        if (
            not isinstance(row, dict)
            or not all(k in row for k in required)
            or not all(_finite(v) for v in row.values())
        ):
            raise ValueError("invalid stage summary")


def _restore(tracker: StageTracker, raw: dict, now: datetime, zone: str | None) -> None:
    today = local_date(now, zone)
    cutoff = today - RETENTION_WINDOWS[tracker.config.retention_mode]
    anchors = raw["anchors"]
    _check_rows(anchors, ("w",))
    if set(anchors) != {str(i + 1) for i in range(len(anchors))}:
        raise ValueError("invalid stage key")
    tracker.anchors = anchors
    days = []
    for key, encoded in raw["days"].items():
        if date.fromisoformat(key) < cutoff:
            continue
        day = json.loads(encoded)
        if key != day["date"] or key >= today.isoformat():
            raise ValueError("invalid closed date")
        days.append(day)
    if raw["today"]:
        days.append(raw["today"])
    for day in days:
        stamp = date.fromisoformat(day["date"])
        if stamp > today:
            raise ValueError("future watch date")
        if stamp < cutoff:
            continue
        _check_rows(day["stages"], ("w", "seconds", "visits"))
        if not day["stages"].keys() <= anchors.keys():
            raise ValueError("unknown stage")
        if not all(
            _finite(day.get(k)) for k in ("covered_s", "unknown_s", "span_s", "samples")
        ):
            raise ValueError("invalid coverage")
        if (
            day["span_s"] <= 0
            or day["samples"] < 0
            or not 0 <= day["covered_s"] <= day["span_s"] + 1
            or day["unknown_s"] < 0
        ):
            raise ValueError("implausible coverage")
        if not isinstance(day.get("transitions", {}), dict) or not all(
            _finite(v) for v in day.get("transitions", {}).values()
        ):
            raise ValueError("invalid transitions")
        if stamp == today:
            _check_rows(raw["weights"], ())
            tracker.today = day
            tracker._weights = raw["weights"]
            if raw["last"]:
                last = datetime.fromisoformat(raw["last"])
                if last.tzinfo is None or last > now:
                    raise ValueError("invalid source timestamp")
                tracker.last = last
        else:
            tracker.retain(day, raw["weights"] if day is raw["today"] else None)
    reference = raw["reference"]
    if not isinstance(reference, dict) or not reference.keys() <= anchors.keys():
        raise ValueError("invalid reference")
    for learned in reference.values():
        if "replaced_by" in learned and learned["replaced_by"] not in anchors:
            raise ValueError("unknown replacement stage")
        if date.fromisoformat(learned["through"]) >= today:
            raise ValueError("invalid reference date")
        stats = learned["stats"]
        cutoffs = learned["cutoffs"]
        if stats.keys() != cutoffs.keys() or any(
            date.fromisoformat(value) >= today for value in cutoffs.values()
        ):
            raise ValueError("invalid metric reference date")
        if not {"w", "seconds"} <= stats.keys() or not all(
            isinstance(row, list) and len(row) == 4 and all(_finite(x) for x in row)
            for row in stats.values()
        ):
            raise ValueError("invalid baseline")
    tracker.result = tracker.evaluate(reference)


class WatchRuntime:
    """Collect on ingestion and score only completed days, off the HA loop."""

    def __init__(self, coordinator: Any, store: Any) -> None:
        self.owner = coordinator
        self.store = store
        self.zone = coordinator.context_builder.time_zone()
        self.trackers = {
            c.circuit_id: StageTracker(c)
            for c in coordinator.circuit_configs
            if supports_watch(c) or is_shared_furnace(c, self._advanced(c.circuit_id))
        }
        self._identities = {
            key: _identity(tracker.config, self._settings(key), self.zone)
            for key, tracker in self.trackers.items()
        }
        self._dirty = False
        self._save_allowed = True
        self._save_lock = asyncio.Lock()
        self._last_save: datetime | None = None
        self._unsub_reports = None
        self._reports: dict[str, datetime] = {}
        self._report_samples = SourceSampleBuilder(
            coordinator.hass, confirmed_watt_reports=self._reports
        )
        self._report_timer: asyncio.TimerHandle | None = None
        self._pending_reports: set[str] = set()

    def start_reports(self, debounce_s: float) -> None:
        """Listen only for actual, unchanged meter writes outside state_changed."""
        self.stop_reports()
        hass = self.owner.hass
        circuits: dict[str, set[str]] = {}
        for key, tracker in self.trackers.items():
            for sensor in tracker.config.sensors:
                if sensor.role is SensorRole.REAL_POWER:
                    circuits.setdefault(sensor.entity_id, set()).add(key)
        if not circuits or not hasattr(getattr(hass, "bus", None), "async_listen"):
            return

        @callback
        def reported(event):
            entity = event.data["entity_id"]
            report = getattr(event.data.get("new_state"), "last_reported", None)
            if not isinstance(report, datetime) or report.tzinfo is None:
                return
            if entity in self._reports and report <= self._reports[entity]:
                return
            self._reports[entity] = report
            self._pending_reports.update(circuits[entity])
            if self._report_timer is None:
                self._report_timer = asyncio.get_running_loop().call_later(
                    debounce_s, self._ingest_reports
                )

        self._unsub_reports = async_track_state_report_event(
            hass, list(circuits), reported
        )

    def stop_reports(self) -> None:
        if self._unsub_reports is not None:
            self._unsub_reports()
            self._unsub_reports = None
        if self._report_timer is not None:
            self._report_timer.cancel()
            self._report_timer = None
        self._pending_reports.clear()
        self._reports.clear()

    def _ingest_reports(self) -> None:
        """Coalesce split legs and leave regular analytics and alerts untouched."""
        self._report_timer = None
        now = self.owner.current_time()
        rollover = False
        for key in self._pending_reports:
            if tracker := self.trackers.get(key):
                config = tracker.config
                self.observe(
                    config, self._report_samples.sample_for_config(config, now)
                )
                rollover |= tracker.pending
        self._pending_reports.clear()
        if (
            rollover or self._last_save is None or now - self._last_save >= _CHECKPOINT
        ) and not self._save_lock.locked():
            self.owner.hass.async_create_task(self.async_flush(now))

    def _advanced(self, key: str) -> Mapping:
        raw = self.owner.options.get(
            CONF_ADVANCED_SETTINGS, self.owner.entry_data.get(CONF_ADVANCED_SETTINGS)
        )
        settings = raw.get(key) if isinstance(raw, Mapping) else None
        return settings if isinstance(settings, Mapping) else {}

    def _settings(self, key: str) -> Mapping:
        settings = self._advanced(key)
        profile = self.trackers[key].config.appliance_profile
        if profile in HVAC_THERMOSTAT_PROFILES:
            thermostats = thermostat_mappings_for_settings(
                self.owner.entry_data, self.owner.options, settings
            )
            return {**settings, CONF_LINKED_THERMOSTAT_ENTITIES: tuple(thermostats)}
        if profile in {ApplianceProfile.DISHWASHER, ApplianceProfile.WASHER}:
            enabled = settings.get("watch_learning_enabled", True) and settings.get(
                CONF_WATER_FLOW_CORRELATION_ENABLED,
                DEFAULT_WATER_FLOW_CORRELATION_ENABLED,
            )
            flow = (
                flow_entities_for_settings(
                    self.owner.entry_data, self.owner.options, settings
                )
                if enabled and settings.get(CONF_EXPECTS_WATER_FLOW, True)
                else ()
            )
            return {**settings, CONF_LINKED_FLOW_SENSOR_ENTITIES: flow}
        return settings

    def context_entities(self) -> tuple[str, ...]:
        return tuple(
            entity
            for key in self.trackers
            for entity in watch_context_entities(self._settings(key))
        )

    def _paused(self, key: str) -> bool:
        raw = self.owner.store_data.maintenance_by_circuit.get(key)
        return isinstance(raw, Mapping) and raw.get("active") is True

    def exclude_date(self, key: str, now: datetime) -> None:
        tracker = self.trackers.get(key)
        if tracker:
            tracker.exclude_date(now, self.zone)
            self._dirty = True

    def settings_changed(self, key: str) -> None:
        tracker = self.trackers.get(key)
        if tracker is None or not supports_watch(tracker.config):
            config = next(
                (c for c in self.owner.circuit_configs if c.circuit_id == key), None
            )
            if not config or not is_shared_furnace(config, self._advanced(key)):
                self.discard(key)
                return
            if tracker is None:
                self.trackers[key] = StageTracker(config)
                self._identities[key] = _identity(
                    config, self._settings(key), self.zone
                )
                self._dirty = True
                return
        identity = _identity(tracker.config, self._settings(key), self.zone)
        if self._identities[key] != identity:
            self._identities[key] = identity
            self.reset(key)

    def discard(self, key: str) -> None:
        if self.trackers.pop(key, None):
            self._identities.pop(key, None)
            self._dirty = True

    def observe(self, config: CircuitConfig, sample: NormalizedCircuitSample) -> None:
        key = config.circuit_id
        tracker = self.trackers.get(key)
        if tracker is None:
            return
        stamp = dict(sample.source_updated_at_by_role).get(SensorRole.REAL_POWER)
        if self._paused(key):
            self.exclude_date(key, sample.timestamp)
            return
        if stamp is not None and tracker.last and stamp <= tracker.last:
            return
        if stamp is None and tracker.last is not None and self._reports:
            # A cached read can expire in the ordinary pipeline while idle
            # writes are still arriving. An unavailable source still breaks a block.
            confirmed = self._report_samples.sample_for_config(config, sample.timestamp)
            if (
                confirmed.real_power is not None
                and dict(confirmed.source_updated_at_by_role).get(SensorRole.REAL_POWER)
                == tracker.last
                and sample.timestamp - tracker.last <= timedelta(minutes=1)
            ):
                return
        settings = self._settings(key)
        hass = self.owner.hass
        auxiliary = read_watch_electrical(hass, settings, stamp) if stamp else {}
        context = read_watch_context(hass, settings, sample.timestamp)
        context.update(activity_context(hass, settings, sample.timestamp, config))
        self._dirty |= tracker.observe(
            sample, context, self.zone, maintenance=False, auxiliary=auxiliary
        )

    def operating_match(self, key: str, sample: NormalizedCircuitSample) -> str | None:
        tracker = self.trackers.get(key)
        if (
            tracker is None
            or self._paused(key)
            or not self._advanced(key).get("watch_learning_enabled", True)
        ):
            return None
        return tracker.operating_match(sample)

    def detail(self, key: str) -> dict | None:
        tracker = self.trackers.get(key)
        if tracker is None or not supports_watch(tracker.config):
            return None
        detail = tracker.payload()
        detail["paused"] = self._paused(key)
        detail["storage_available"] = self._save_allowed
        now = self.owner.current_time()
        detail["stale"] = bool(
            tracker.last
            and (not tracker.last_metrics or now - tracker.last > timedelta(minutes=2))
        )
        yesterday = local_date(now, self.zone) - timedelta(days=1)
        if (
            detail["stale"]
            or detail["paused"]
            or detail.get("last_day", yesterday.isoformat()) != yesterday.isoformat()
        ):
            detail.update(status="learning", metrics=[], comparisons=[])
            detail.pop("stage_change", None)
        # Electrical evidence on a pump CT can include lighting and other loads.
        if tracker.config.appliance_profile in WATER_PUMP_PROFILES:
            detail["scope"] = "circuit"
            if detail["status"] == "possible_issue" and not (
                {"pressure_kpa", "wh_per_l"} & set(detail.get("corroboration", []))
            ):
                detail["status"] = "watch"
        return detail

    def coverage(self) -> list[dict]:
        return [
            {
                "circuit_id": key,
                "name": t.config.name,
                "configured": sorted({s.role.value for s in t.config.sensors}),
                "metrics_available": list(t.last_metrics),
                "observed_at": t.last.isoformat() if t.last else None,
                "cadence_s": round(t._cadence, 2) if t._cadence else None,
                "samples_today": t.today.get("samples", 0),
                "covered_s": round(t.today.get("covered_s", 0)),
            }
            for key, t in self.trackers.items()
            if supports_watch(t.config)
        ]

    def reset(self, key: str) -> None:
        if key in self.trackers:
            self._pending_reports.discard(key)
            self.trackers[key] = StageTracker(self.trackers[key].config)
            self._dirty = True

    async def async_load(self, now: datetime) -> None:
        if self.store is None:
            return
        try:
            data = await self.store.async_load()
            if data is None:
                return
            if not isinstance(data, dict):
                raise ValueError("invalid root")
            for key, tracker in self.trackers.items():
                if key not in data:
                    continue
                raw = data[key]
                if raw["identity"] != self._identities[key]:
                    self._dirty = True
                    continue
                await asyncio.to_thread(_restore, tracker, raw, now, self.zone)
            self._dirty |= bool(data.keys() - self.trackers.keys())
        except Exception:
            self._save_allowed = False
            for key in self.trackers:
                self.reset(key)
            _LOGGER.exception(
                "Cannot restore appliance Watch. Preserving its checkpoint"
            )

    async def async_flush(self, now: datetime, *, force: bool = False) -> None:
        async with self._save_lock:
            for tracker in tuple(self.trackers.values()):
                if tracker.pending:
                    tracker.pending = False
                    if tracker.days:
                        tracker.result = await asyncio.to_thread(
                            tracker.evaluate, tracker.result["reference"]
                        )
                        self._dirty = True
            if not self._dirty or self.store is None or not self._save_allowed:
                return
            now = now.astimezone(UTC)
            if not force and self._last_save and now - self._last_save < _CHECKPOINT:
                return
            snapshot = {
                key: _checkpoint(tracker, self._identities[key])
                for key, tracker in self.trackers.items()
            }
            self._dirty = False
            self._last_save = now
            try:
                await self.store.async_save(snapshot)
            except Exception:
                self._dirty = True
                _LOGGER.exception("Failed to checkpoint appliance Watch")
