"""Offline CPU gate. Run python -m scripts.benchmark_sensor_association."""

from __future__ import annotations

import asyncio
import gc
import json
import tracemalloc
from datetime import UTC, datetime, timedelta
from statistics import median, quantiles
from time import perf_counter_ns, process_time_ns
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.circuitsetup_energy_analyzer import (
    association_runtime as runtime,
)
from custom_components.circuitsetup_energy_analyzer.managers import processing_pipeline
from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitMode,
    SensorRole,
)
from custom_components.circuitsetup_energy_analyzer.nilm import (
    cluster_recurring_signatures,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)
from scripts.benchmark_nilm_performance import _candidate_edges

SCENARIOS = ("idle", "typical", "large", "storm", "unrelated", "noise", "nilm")
BASE = datetime(2026, 1, 1, tzinfo=UTC)


async def exercise(kind, *, enabled, seconds=600, memory=False):
    """Replay identical inputs through production subscriptions, callbacks and worker.

    Only the HA registry, event dispatcher, clock and storage are simulated. The
    CPU delta includes executor threads, excludes network and recorder traffic.
    """
    n, channels = (250, 24) if kind == "typical" else (1000, 48)
    now = BASE
    inventory_reads = writes = batches = 0
    listeners = {}
    entities = [
        SimpleNamespace(entity_id=f"switch.test_{i}", state="off", attributes={})
        for i in range(n)
    ]

    def inventory():
        nonlocal inventory_reads
        inventory_reads += 1
        return entities

    def listen(hass, ids, handler):
        listeners.update(dict.fromkeys(ids, handler))
        return listeners.clear

    async def load():
        return None

    async def save(data):
        nonlocal writes
        writes += 1

    configs = [
        CircuitConfig(str(i), str(i), ApplianceProfile.WASHER, CircuitMode.SINGLE_PHASE)
        for i in range(channels)
    ]
    scheduled = asyncio.get_running_loop().create_future()

    def schedule(coroutine):
        nonlocal batches
        batches += 1
        task = asyncio.create_task(coroutine)
        scheduled.set_result(task)
        return task

    owner = SimpleNamespace(
        options={"sensor_associations_enabled": enabled},
        circuit_configs=configs,
        current_time=lambda: now,
        store_data=SimpleNamespace(maintenance_by_circuit={}),
        hass=SimpleNamespace(
            states=SimpleNamespace(async_all=inventory),
            async_create_task=schedule,
        ),
    )
    owner.pipeline = processing_pipeline.ProcessingPipeline(owner)
    store = SimpleNamespace(async_load=load, async_save=save)
    callback_ms = []
    peak = 0
    edges = _candidate_edges(256) if kind == "nilm" else []
    if memory:
        tracemalloc.start()
    learner = runtime.AssociationRuntime(owner, store)
    with (
        patch.object(
            runtime.entity_registry,
            "async_get",
            return_value=SimpleNamespace(entities={}),
        ),
        patch.object(runtime, "async_track_state_change_event", listen),
    ):
        await learner.async_start()

    def publish(index, on):
        entity = f"switch.test_{index}"
        handler = listeners.get(entity)
        if handler:
            old = SimpleNamespace(
                entity_id=entity, state="off" if on else "on", attributes={}
            )
            new = SimpleNamespace(
                entity_id=entity,
                state="on" if on else "off",
                attributes={},
                last_updated=now,
            )
            event = SimpleNamespace(
                data={"entity_id": entity, "old_state": old, "new_state": new}
            )
            start = perf_counter_ns()
            handler(event)
            callback_ms.append((perf_counter_ns() - start) / 1e6)

    started = process_time_ns()
    burst_start = None
    recovery = 0
    if kind == "unrelated":
        for index in range(5000):
            publish(n + index, True)
    if kind in {"overflow", "storm"}:
        burst_start = perf_counter_ns()
        for i in range(100 if kind == "storm" else 2500):
            publish(i % n, (i // n) % 2 == 0)
        if kind == "storm":
            # Include simultaneous changes across the meter and the real debounce.
            for config in configs:
                for offset in (0, 1):
                    stamp = now + timedelta(seconds=offset)
                    learner.observe(
                        config,
                        NormalizedCircuitSample(
                            stamp,
                            config.circuit_id,
                            10 + 100 * offset,
                            source_updated_at_by_role=((SensorRole.REAL_POWER, stamp),),
                        ),
                    )
            peak = len(learner._pending)
            if enabled:
                async with asyncio.timeout(6):
                    await (await scheduled)
            recovery = (perf_counter_ns() - burst_start) / 1e6
    for second in range(seconds):
        now = BASE + timedelta(seconds=second)
        if edges and second % 120 == 0:
            await asyncio.to_thread(cluster_recurring_signatures, edges)
        if kind == "noise":
            if second % 5 == 0:
                publish(0, second % 10 == 0)
            for config in configs[:2]:
                learner.observe(
                    config,
                    NormalizedCircuitSample(
                        now,
                        config.circuit_id,
                        10 + (50 + second * 73 % 250 if second % 2 else 0),
                        source_updated_at_by_role=((SensorRole.REAL_POWER, now),),
                    ),
                )
        if kind in {"typical", "large", "nilm", "idle"}:
            for i, config in enumerate(configs):
                phase = (second - 2 - i * 7) % 60
                active = kind != "idle" and i < channels // 6
                if active and phase in (0, 12):
                    publish(i, phase == 0)
                watts = 10 + (i + 1) * 40 if active and phase < 12 else 10
                sample = NormalizedCircuitSample(
                    now,
                    config.circuit_id,
                    watts + second % 3 / 10,
                    source_updated_at_by_role=((SensorRole.REAL_POWER, now),),
                )
                learner.observe(config, sample)
        if learner._pending:
            peak = max(peak, len(learner._pending))
            batches += 1
            await learner.async_drain()
            if burst_start is not None:
                recovery = (perf_counter_ns() - burst_start) / 1e6
                burst_start = None

    cpu = (process_time_ns() - started) / 1e6
    retained = 0
    if memory:
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
    result = {
        **learner.diagnostics(),
        "cpu_ms": cpu,
        "peak_queue": peak,
        "inventory_reads": inventory_reads,
        "worker_batches": batches,
        "writes": writes,
        "callbacks": len(callback_ms),
        "callback_p95_ms": quantiles(callback_ms, n=100)[94]
        if len(callback_ms) > 1
        else 0,
        "recovery_ms": recovery,
        "retained_bytes": retained,
    }
    await learner.async_stop()
    return result


async def main():
    seconds = 600
    report = {}
    failures = []
    for kind in SCENARIOS:
        await exercise(kind, enabled=True, seconds=60)
        deltas = []
        trials = []
        for repeat in range(5):
            pair = {}
            for enabled in (False, True) if repeat % 2 else (True, False):
                pair[enabled] = await exercise(kind, enabled=enabled, seconds=seconds)
            deltas.append(pair[True]["cpu_ms"] - pair[False]["cpu_ms"])
            trials.append(pair[True])
        on = trials[-1]
        percent = max(0, median(deltas)) / (seconds * 10)
        callback = max(r["callback_p95_ms"] for r in trials)
        recovery = max(r["recovery_ms"] for r in trials)
        report[kind] = {
            **on,
            "incremental_core_pct": round(percent, 4),
            "paired_delta_ms": deltas,
            "callback_p95_ms": callback,
            "recovery_ms": recovery,
        }
        if (
            percent > (0.5 if kind == "typical" else 1)
            or callback > 1
            or recovery > 5000
            or any(r["dropped"] or r["queue_depth"] or r["writes"] for r in trials)
            or (kind in {"idle", "unrelated"} and on["worker_batches"])
            or (kind == "noise" and (not on["busy_skipped"] or on["candidates"]))
            or (kind in {"typical", "large", "nilm"} and not on["candidates"])
        ):
            failures.append(kind)
    memory = await exercise("large", enabled=True, seconds=seconds, memory=True)
    report["large"]["retained_bytes"] = memory["retained_bytes"]
    if memory["retained_bytes"] > 10_000_000:
        failures.append("memory")
    print(json.dumps({"results": report, "failures": failures}))  # noqa: T201
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
