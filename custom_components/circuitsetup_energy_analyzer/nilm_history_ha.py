"""Admin-initiated, bounded Recorder replay. Never writes Recorder rows."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from math import isfinite
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from .managers.source_samples import SourceSampleBuilder
from .models import CircuitConfig, CircuitMode, SensorRole
from .nilm import cluster_recurring_signatures
from .nilm_history import (
    Power,
    detect,
    evaluate,
    rebuild_edges,
    recommend,
    scale_periods,
    stable_steps,
)
from .normalize import NormalizedCircuitSample
from .processors.nilm_sample import _nilm_edges_from_storage
from .services import _manual_power_unit
from .ux import NILM_DETECTION_MIN_DELTA_W_BY_SENSITIVITY

_MAX_ROWS = 1_000_000
_HOURS = 48


def _watt_ids(config: CircuitConfig) -> list[str]:
    return [s.entity_id for s in config.sensors if s.role is SensorRole.REAL_POWER]


def reference_configs(
    source: CircuitConfig, configs: Iterable[CircuitConfig]
) -> list[CircuitConfig]:
    """Never score a meter against itself or double-count shared sensors."""
    seen = set(_watt_ids(source))
    refs = []
    for config in configs:
        ids = _watt_ids(config)
        if (
            config.mode not in (CircuitMode.SINGLE_PHASE, CircuitMode.DUAL_PHASE)
            or not ids
            or seen.intersection(ids)
            or len(ids) != len(set(ids))
        ):
            continue
        seen.update(ids)
        refs.append(config)
        if len(refs) == 16:
            break
    return refs


def _groups(rows: Mapping[str, list[Any]], ids: list[str], seconds: int):
    """Coalesce a meter update, ending it if any sensor reports again."""
    ordered = sorted(
        ((s.last_updated, k, s) for k in ids for s in rows.get(k, ())),
        key=lambda row: row[0],
    )
    states = {}
    updated = set()
    for i, (stamp, key, state) in enumerate(ordered):
        states[key] = state
        updated.add(key)
        if (
            i + 1 < len(ordered)
            and ordered[i + 1][1] not in updated
            and (ordered[i + 1][0] - stamp).total_seconds() < seconds
        ):
            continue
        yield stamp, states
        updated.clear()


def _fresh(states, ids, stamp):
    return all(
        k in states and (stamp - states[k].last_updated).total_seconds() <= 15
        for k in ids
    )


def branch_power(rows: Mapping[str, list[Any]], ids: list[str]) -> list[Power]:
    readings = []
    for stamp, states in _groups(rows, ids, 2):
        if not _fresh(states, ids, stamp):
            continue
        watts = 0.0
        for state in states.values():
            unit = _manual_power_unit(state.attributes.get("unit_of_measurement"))
            if not unit:
                break
            try:
                watts += float(state.state) * unit[1]
            except (ValueError, TypeError):
                break
        else:
            if isfinite(watts):
                readings.append((stamp, watts))
    return readings


def _read_chunk(hass, configs, start, stop, budget):
    # Recorder may return lazy State objects. Materialize their values on its
    # executor, never on HA's event loop, and discard unrelated attributes.
    from homeassistant.components.recorder.history import get_significant_states

    ids = list(
        dict.fromkeys(
            [s.entity_id for s in configs[0].sensors]
            + [entity for config in configs[1:] for entity in _watt_ids(config)]
        )
    )
    data = get_significant_states(
        hass,
        start,
        end_time=stop,
        entity_ids=ids,
        minimal_response=False,
        no_attributes=False,
        include_start_time_state=False,
    )
    if sum(len(v) for v in data.values()) > budget:
        raise ValueError("Recorder sample limit exceeded")
    return {
        key: [
            SimpleNamespace(
                last_updated=s.last_updated,
                state=s.state,
                attributes={
                    "unit_of_measurement": s.attributes.get("unit_of_measurement")
                },
            )
            for s in values
            if start <= s.last_updated < stop
        ]
        for key, values in data.items()
    }


def _samples(rows, config: CircuitConfig) -> list[NormalizedCircuitSample]:
    ids = list(dict.fromkeys(s.entity_id for s in config.sensors))
    view = SimpleNamespace(states={})
    builder = SourceSampleBuilder(view)
    watts = _watt_ids(config)
    result = []
    for stamp, states in _groups(rows, ids, 1):
        if watts and _fresh(states, watts, stamp):
            view.states = states
            result.append(builder.sample_for_config(config, stamp))
    return result


def _consume_chunk(rows, configs, samples, branches, start, end):
    """Keep normalized samples, not the full set of Recorder State objects."""
    samples.extend(s for s in _samples(rows, configs[0]) if start <= s.timestamp < end)
    for branch in configs[1:]:
        readings = branch_power(rows, _watt_ids(branch))
        branches[branch.circuit_id].extend(r for r in readings if start <= r[0] < end)


def _analyse(samples, branches, refs, current, start, stop):
    # Every preset is scored against the same independently metered starts.
    minimum = min(NILM_DETECTION_MIN_DELTA_W_BY_SENSITIVITY.values())

    def references(until):
        return sorted(
            (t, key, w)
            for key, values in branches.items()
            for t, w in stable_steps(
                [row for row in values if row[0] < until], minimum_w=minimum
            )
        )

    steps = references(stop)
    if not steps or len(samples) < 4:
        return {"status": "insufficient_history"}, []
    powers = [(s.timestamp, s.real_power) for s in samples if s.real_power is not None]
    periods = scale_periods(steps, stable_steps(powers))
    # Full-window ratios are diagnostic only. Fit the correction before
    # the holdout, including the stable reading after each reference step.
    test_start = start + (stop - start) / 2
    training = scale_periods(
        references(test_start), stable_steps([r for r in powers if r[0] < test_start])
    )
    gain_changed = [p.ratio for p in training] != [p.ratio for p in periods]
    scores = {}
    for name, floor in NILM_DETECTION_MIN_DELTA_W_BY_SENSITIVITY.items():
        events = detect(samples, training, floor)
        if len(events) > 5000:
            raise ValueError("Too many transitions to replay")
        scores[name] = dict(evaluate(events, steps, test_start), floor_w=floor)
    result = {
        "status": "ready",
        "current": current,
        "results": scores,
        "recommended": None if gain_changed else recommend(scores, current),
        "hours": (stop - start).total_seconds() / 3600,
        "test_start": test_start.isoformat(),
        "end": stop.isoformat(),
        "circuits": {c.circuit_id: c.name for c in refs},
        "calibration": [
            {
                "ratio": p.ratio,
                "median": round(p.observed, 3),
                "count": p.count,
                "first": p.first.isoformat(),
                "last": p.last.isoformat(),
            }
            for p in periods
        ],
    }
    return result, periods


def _preview(stored, samples, periods):
    existing = _nilm_edges_from_storage(stored, max_items=512)
    if not existing or len(existing) != len(stored):
        return None
    proposal = rebuild_edges(existing, samples, periods)
    if proposal:
        rebuilt, excluded = proposal
        signatures = cluster_recurring_signatures(rebuilt)
        if signatures:
            return (stored, rebuilt, signatures), {
                "excluded": excluded,
                "events": len(rebuilt),
                "profiles": len(signatures),
            }
    return None


async def _run(hass, coordinator, source, job):
    from homeassistant.components.recorder import get_instance

    try:
        refs = reference_configs(source, coordinator.circuit_configs)
        if not refs:
            job["result"] = {"status": "no_references"}
            return
        configs = [source, *refs]
        stop = datetime.now(UTC)
        start = stop - timedelta(hours=_HOURS)
        cursor = start
        samples = []
        branches = {c.circuit_id: [] for c in refs}
        budget = _MAX_ROWS
        recorder = get_instance(hass)
        while cursor < stop:
            end = min(stop, cursor + timedelta(hours=2))
            # Overlap the reads so paired legs at a chunk boundary remain together.
            batch = await recorder.async_add_executor_job(
                _read_chunk,
                hass,
                configs,
                max(start, cursor - timedelta(seconds=20)),
                min(stop, end + timedelta(seconds=2)),
                budget,
            )
            budget -= sum(len(values) for values in batch.values())
            await hass.async_add_executor_job(
                _consume_chunk, batch, configs, samples, branches, cursor, end
            )
            del batch
            cursor = end
        key = source.circuit_id
        current = (
            coordinator.settings_controller.nilm_detection_sensitivity_for_circuit(key)
        )
        result, periods = await hass.async_add_executor_job(
            _analyse, samples, branches, refs, current, start, stop
        )
        preview = None
        if len(periods) == 2 and coordinator.nilm_controller.can_rebuild_history(key):
            # Take the live snapshot after the long replay. Confirm it again
            # under the review transaction lock when applying the preview.
            stored = deepcopy(
                coordinator.store_data.nilm_unmatched_edges_by_circuit.get(key, [])
            )
            prepared = await hass.async_add_executor_job(
                _preview, stored, samples, periods
            )
            if prepared:
                preview, result["preview"] = prepared
        job.update(result=result, proposal=preview, finished=datetime.now(UTC))
    except Exception:
        job["result"] = {"status": "error"}
        raise


async def async_stop_history(coordinator) -> None:
    """Invalidate the preview and wait for the replay task to stop."""
    coordinator._nilm_history_stopped = True
    job = getattr(coordinator, "_nilm_history_job", None)
    coordinator._nilm_history_job = None
    if job and (task := job.get("task")) and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def history_action(
    hass, coordinator, source, action: str, token: str
) -> dict[str, Any]:
    """Run one bounded task per meter. The browser cannot supply edges or entities."""
    if getattr(coordinator, "_nilm_history_stopped", False):
        return {"status": "expired"}
    job = getattr(coordinator, "_nilm_history_job", None)
    if action == "start":
        if job and job["result"]["status"] == "running":
            if job["source"] != source:
                return {"status": "busy"}
        else:
            job = {
                "source": source,
                "token": uuid4().hex,
                "result": {"status": "running"},
            }
            coordinator._nilm_history_job = job
            task = hass.async_create_task(_run(hass, coordinator, source, job))
            job["task"] = task
            # Keep the preview without retaining a failed replay's traceback.
            task.add_done_callback(lambda _: job.pop("task", None))
    elif not job or job["source"] != source or token != job["token"]:
        return {"status": "expired"}
    elif action == "apply":
        proposal = job.pop("proposal", None)
        if not proposal or datetime.now(UTC) - job["finished"] > timedelta(minutes=10):
            return {"status": "expired"}
        applied = await coordinator.nilm_controller.async_rebuild_history(
            source.circuit_id, *proposal
        )
        job["result"] = {"status": "applied" if applied else "expired"}
    elif action != "status":
        return {"status": "invalid"}
    return {**job["result"], "token": job["token"]}
