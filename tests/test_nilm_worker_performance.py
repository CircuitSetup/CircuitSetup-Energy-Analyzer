"""Regression tests for live NILM worker snapshots and pairing invalidation."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from custom_components.circuitsetup_energy_analyzer.managers.nilm_controller import (
    NilmController,
)
from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitMode,
    SensorRole,
)
from custom_components.circuitsetup_energy_analyzer.nilm import NilmEdge
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)
from custom_components.circuitsetup_energy_analyzer.processors.base import (
    ProcessingContext,
)
from custom_components.circuitsetup_energy_analyzer.processors.nilm_sample import (
    NilmSampleProcessor,
    _nilm_collection_boundary,
    ensure_nilm_tracked_collection,
)
from custom_components.circuitsetup_energy_analyzer.state import AnalyzerState
from custom_components.circuitsetup_energy_analyzer.storage import FeatureStoreData
from custom_components.circuitsetup_energy_analyzer.unknown_loads import (
    _nilm_session_history_identity_component_closure,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)
CONFIG = CircuitConfig(
    "mains", "Mains", ApplianceProfile.MAINS_NILM, CircuitMode.MAINS_NILM
)


def _controller():
    store = FeatureStoreData()
    controller = NilmController(
        SimpleNamespace(store_data=store),
        label_interval_max_items=100,
        assignment_max_items=40,
    )
    controller._sample_processor = NilmSampleProcessor(
        nilm_enabled=lambda _: True,
        min_delta_w_for_circuit=lambda _: 50,
        detectors={},
        total_events_by_circuit=defaultdict(int),
        unmatched_edges_by_circuit=defaultdict(list),
        ignored_signatures=set(),
        known_load_events=lambda *_: (),
        observe_topology=lambda *_: [],
    )
    return controller


def _snapshot(controller, stamp):
    context = ProcessingContext(
        now=stamp,
        hass=None,
        state=AnalyzerState(),
        store_data=controller._coordinator.store_data,
        options={},
        entry_data={},
        known_load_circuit_ids=frozenset(),
        sensitivity="sensitive",
        time_zone="UTC",
    )
    return controller._worker_snapshot("mains", context, (), (), {}, 50)


def _step(controller, seconds, watts=150):
    stamp = NOW + timedelta(seconds=seconds)
    worker, context, _ = _snapshot(controller, stamp)
    sample = NormalizedCircuitSample(
        circuit_id="mains",
        timestamp=stamp,
        real_power=watts,
        source_updated_at_by_role=((SensorRole.REAL_POWER, stamp),),
    )
    with patch.object(
        worker, "refresh_session_history", wraps=worker.refresh_session_history
    ) as refresh:
        worker.process(sample, CONFIG, context, events=())
    controller._apply_worker_snapshot("mains", worker, context.store_data)
    return refresh.call_count


def test_steady_worker_preserves_inputs_and_detects_external_edits():
    controller = _controller()
    store = controller._coordinator.store_data
    store.nilm_signatures["mains"] = [
        {"signature_id": "on-test", "user_label": "Test", "meta": {"labels": ["A"]}}
    ]
    assert _step(controller, 0) == 1
    assert _step(controller, 10) == 0
    live = store.nilm_signatures["mains"][0]["meta"]["labels"]
    _, detached, _ = _snapshot(controller, NOW)
    detached.store_data.nilm_signatures["mains"][0]["meta"]["labels"].append("worker")
    assert live == ["A"]
    live.append("B")
    assert _step(controller, 20) == 1
    assert _step(controller, 30) == 0
    store.nilm_session_history_by_circuit["mains"] = []
    assert _step(controller, 40) == 1
    assert _step(controller, 50) == 0


def test_worker_keeps_trace_and_rechecks_shutoff_context():
    controller = _controller()
    processor = controller._sample_processor
    processor.unmatched_edges_by_circuit["mains"] = [
        NilmEdge(NOW - timedelta(minutes=2), 300),
        NilmEdge(NOW, -300, direction="off"),
    ]
    assert _step(controller, 0) == 1
    assert _step(controller, 30) == 1
    assert _step(controller, 31) == 0
    trace = processor._residual_power_trace_by_circuit["mains"]
    assert len(trace) == 3
    worker, _, _ = _snapshot(controller, NOW)
    worker._residual_power_trace_by_circuit["mains"].clear()
    worker.unmatched_edges_by_circuit["mains"].clear()
    assert len(trace) == 3
    assert len(processor.unmatched_edges_by_circuit["mains"]) == 2
    processor._residual_power_trace_max_items = 3
    assert _step(controller, 40) == 1


def test_equal_length_replacement_has_a_distinct_revision_even_after_rewrapping():
    stored = {"mains": [{"signature_id": "on-before"}]}
    ensure_nilm_tracked_collection(stored, "mains")
    before = _nilm_collection_boundary(stored["mains"])
    stored["mains"] = [{"signature_id": "on-after"}]
    ensure_nilm_tracked_collection(stored, "mains")
    after = _nilm_collection_boundary(stored["mains"])
    assert before != after
    assert _nilm_collection_boundary(stored["mains"].worker_copy()) == after


def test_new_transition_still_uses_previously_retained_readings():
    controller = _controller()
    processor = controller._sample_processor
    assert _step(controller, 0) == 1
    assert _step(controller, 10) == 0
    _step(controller, 20, 850)
    assert _step(controller, 30, 850) == 1
    assert processor.unmatched_edges_by_circuit["mains"][0].delta_w == 700
    assert [
        p.mains_power_w for p in processor._residual_power_trace_by_circuit["mains"]
    ] == [150, 150, 850, 850]


def test_disjoint_and_linked_history_ids_are_order_independent():
    first = ("session", "one")
    second = ("session", "two")
    start = ("on_edge", "start")

    def aliases(rows):
        return [
            component.aliases
            for component in _nilm_session_history_identity_component_closure(
                iter(rows)
            )
        ]

    assert aliases([[second], [], [first, start, first]]) == [(start, first), (second,)]
    assert aliases([[second], [first, start], [second, start]]) == [
        (start, first, second)
    ]
