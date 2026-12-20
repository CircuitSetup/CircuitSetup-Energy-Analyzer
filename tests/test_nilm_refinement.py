"""Optional electrical evidence in the second stage of NILM matching."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer.config_parsing import (
    circuit_configs_from_entry_data,
)
from custom_components.circuitsetup_energy_analyzer.discovery import (
    discovered_sensor_roles,
)
from custom_components.circuitsetup_energy_analyzer.managers.source_samples import (
    SourceSampleBuilder,
)
from custom_components.circuitsetup_energy_analyzer.nilm import (
    NilmEdge,
    NilmEdgeDetector,
    _nilm_signature_edge_score,
    cluster_recurring_signatures,
    nilm_signature_fingerprint,
    pair_nilm_sessions_for_signatures,
    reconcile_nilm_edge,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)
from custom_components.circuitsetup_energy_analyzer.processors.nilm_sample import (
    _nilm_edge_to_storage,
    _nilm_edges_from_storage,
    _runtime_assignment_model,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize("startup", ["missing", "unavailable"])
def test_configured_mains_channels_survive_cold_start(monkeypatch, startup):
    """Resolve auxiliary roles before ESPHome publishes its first states."""
    from custom_components.circuitsetup_energy_analyzer import discovery
    from custom_components.circuitsetup_energy_analyzer.models import SensorRole

    registry = {}
    states = {}
    for leg in ("l1", "l2"):
        for field, unit in (("watts", "W"), ("harmonic", "W"), ("phase_angle", "deg")):
            entity = f"sensor.mains_{leg}_{field}"
            registry[entity] = SimpleNamespace(
                entity_id=entity,
                unit_of_measurement=unit,
                original_device_class="power" if unit == "W" else None,
            )
            if startup == "unavailable":
                states[entity] = SimpleNamespace(state="unavailable", attributes={})
    monkeypatch.setattr(discovery, "_get_entity_registry_entries", lambda _: registry)
    hass = SimpleNamespace(states=states)

    def configured():
        (config,) = circuit_configs_from_entry_data(
            {"mains_source_entities": list(registry)},
            mains_sensor_roles=discovered_sensor_roles(hass, registry),
        )
        return {(s.leg, s.role) for s in config.sensors}

    assert configured() == {
        (leg, role)
        for leg in ("a", "b")
        for role in (
            SensorRole.REAL_POWER,
            SensorRole.HARMONIC_ACTIVE_POWER,
            SensorRole.PHASE_ANGLE,
        )
    }
    # Current state metadata must override stale registry units. A name
    # without a compatible unit cannot establish a harmonic power channel.
    states["sensor.mains_l1_harmonic"] = SimpleNamespace(
        state="1", attributes={"unit_of_measurement": "%"}
    )
    registry["sensor.mains_l2_harmonic"].unit_of_measurement = None
    assert not any(role == SensorRole.HARMONIC_ACTIVE_POWER for _, role in configured())


@pytest.mark.parametrize("steady_leg_age", [0, 30])
def test_mains_preserves_per_leg_changes_without_counting_harmonics_as_watts(
    steady_leg_age,
):
    states = {}
    hass = SimpleNamespace(states=states)
    builder = SourceSampleBuilder(hass)
    for leg in ["l1", "l2"]:
        for name, unit, value in [
            ("watts", "W", 100),
            ("amps", "A", 1),
            ("peak_a", "A", 11),
            ("phase_angle", "°", 179),
            ("harmonic", "W", -3),
            ("total_harmonic_distortion", "%", 15),
        ]:
            key = f"sensor.mains_{leg}_{name}"
            states[key] = SimpleNamespace(
                entity_id=key,
                state=str(value),
                attributes={"unit_of_measurement": unit},
                last_updated=NOW,
            )
    states["sensor.mains_l1_watts"].last_updated -= timedelta(seconds=steady_leg_age)
    (config,) = circuit_configs_from_entry_data(
        {"mains_source_entities": list(states)},
        mains_sensor_roles=discovered_sensor_roles(hass, states),
    )
    detector = NilmEdgeDetector(confirmation_max_interval=timedelta(seconds=15))
    first = builder.sample_for_config(config, NOW)
    assert first.real_power == 200
    assert first.current == 2
    assert not detector.process(first)
    later = NOW + timedelta(seconds=10)
    for name, value in [
        ("watts", 400),
        ("amps", 3.5),
        ("phase_angle", -178),
        ("harmonic", -8),
    ]:
        state = states["sensor.mains_l2_" + name]
        state.state = str(value)
        state.last_updated = later
    states["sensor.mains_l1_harmonic"].state = "unavailable"
    second = builder.sample_for_config(config, later)
    (edge,) = detector.process(second)
    assert edge.delta_w == 300
    assert dict(edge.refinement_deltas) == {
        "b_current": 2.5,
        "b_harmonic_active_power": -5,
        "b_phase_angle": 3,
    }
    stored = _nilm_edge_to_storage(edge)
    (restored,) = _nilm_edges_from_storage([stored], max_items=1)
    assert restored.refinement_deltas == edge.refinement_deltas
    stored["refinement_deltas"] = {"a_current": "nan", "mystery": 4}
    (old,) = _nilm_edges_from_storage([stored], max_items=1)
    assert not old.refinement_deltas
    assert len({old, restored}) == 1


@pytest.mark.parametrize(
    "key, expected, other",
    [
        ("a_current", 4, 1),
        ("a_harmonic_active_power", -9, 9),
        ("b_phase_angle", 15, -15),
    ],
)
def test_refine_plausible_matches_and_keep_unreliable_evidence_neutral(
    key, expected, other
):
    start = NilmEdge(NOW, 450)
    stop = NilmEdge(NOW + timedelta(minutes=3), -450, direction="off")
    specs = [
        {
            "signature_fingerprint": name,
            "assignment_id": name,
            "median_delta_w": 450,
            "refinement_profile": {key: [value, 0.1]},
        }
        for name, value in [("first", other), ("second", expected)]
    ]

    def match(a, b):
        (result,) = pair_nilm_sessions_for_signatures(
            [a, b], mains_circuit_id="mains", signature_specs=specs
        )
        return result

    assert match(start, stop).ambiguous
    observed = replace(start, refinement_deltas=((key, expected),))
    end = replace(stop, refinement_deltas=((key, -expected),))
    assert match(observed, end).assignment_id == "second"
    assert _nilm_signature_edge_score(replace(observed, delta_w=1500), specs[1]) is None
    assert _nilm_signature_edge_score(end, specs[1]) == 1.0
    for spec in specs:
        spec["refinement_profile"] = {key: [other, 50]}
    assert _nilm_signature_edge_score(observed, specs[0]) == 1.0
    assert match(observed, end).ambiguous


def test_learning_is_robust_and_does_not_split_or_rename_a_cluster():
    original = [NilmEdge(NOW + timedelta(minutes=i), 500) for i in range(5)]
    (baseline,) = cluster_recurring_signatures(original)
    observed = [
        replace(e, refinement_deltas=(("current", v),))
        for e, v in zip(original, [4, 4.1, 3.9, 4, 21], strict=True)
    ]
    (learned,) = cluster_recurring_signatures(observed)
    assert nilm_signature_fingerprint(learned) == nilm_signature_fingerprint(baseline)
    assert learned.occurrence_count == 5
    assert learned.refinement_profile == (("current", 4.0, 0.1),)
    (sparse,) = cluster_recurring_signatures(observed[:2] + original[2:])
    assert not sparse.refinement_profile


@pytest.mark.parametrize("other_evidence", [None, 1.0, 0.9])
def test_running_assignment_refines_only_legal_matching_transitions(other_evidence):
    def model(name, harmonic):
        return _runtime_assignment_model(
            {"assignment_id": name, "signature_fingerprints": [name]},
            [
                {
                    "signature_fingerprint": name,
                    "median_delta_w": 500,
                    "occurrence_count": 10,
                    "confidence": 0.9,
                    "refinement_profile": {"harmonic_active_power": [harmonic, 0.2]},
                }
            ],
        )

    models = [model("machine", -7), model("pump", 5)]
    states = {"machine": 0, "pump": 0}
    edge = NilmEdge(NOW, 500)
    scores = {key: other_evidence for key in states}
    assert not reconcile_nilm_edge(edge, models, states, scores, {}, scores).accepted
    observed = replace(edge, refinement_deltas=(("harmonic_active_power", -7),))
    decision = reconcile_nilm_edge(observed, models, states, scores, {}, scores)
    assert decision.accepted
    assert decision.transitions[0].assignment_id == "machine"
    # A motor may coast down from a different stage. Start evidence alone
    # must not suppress its only valid shutoff.
    stop = replace(observed, direction="off", delta_w=-500)
    shutdown = reconcile_nilm_edge(
        stop, models, {"machine": 500, "pump": 0}, {}, {}, {}
    )
    assert shutdown.accepted_score == 1.0
    assert not reconcile_nilm_edge(
        observed, models, states, {}, {}, {}, helper_conflict=True
    ).accepted
    assert not reconcile_nilm_edge(
        observed, models, {"machine": 500, "pump": 500}, {}, {}, {}
    ).accepted


def test_refinement_cannot_change_adjacent_start_recovery():
    first = NilmEdge(NOW, 390, refinement_deltas=(("current", 4),))
    second = NilmEdge(NOW + timedelta(seconds=5), 600)
    aggregate = NilmEdge(NOW, 990)
    for profile in ({}, {"current": [1, 0.1]}):
        detector = NilmEdgeDetector()
        detector._adjacent_starts = (aggregate, first, second)
        edges = [
            aggregate,
            NilmEdge(NOW + timedelta(minutes=1), -390, direction="off"),
            NilmEdge(NOW + timedelta(minutes=2), -600, direction="off"),
        ]
        assert detector.separate_adjacent_starts(
            edges,
            (
                {"median_delta_w": 400, "refinement_profile": profile},
                {"median_delta_w": 600},
            ),
        )
        assert edges[:2] == [first, second]


@pytest.mark.parametrize("swap", [False, True])
def test_harmonic_deltas_require_matching_leg_and_source(swap):
    first = "sensor.mains_harmonic_a"
    second = "sensor.mains_harmonic_b"
    if swap:
        second = "sensor.backup_l1_harmonic"
        first = "sensor.mains_l1_harmonic"
    states = {
        key: SimpleNamespace(
            entity_id=key,
            state=value,
            last_updated=NOW,
            attributes={"unit_of_measurement": "W"},
        )
        for key, value in [
            ("sensor.mains_watts", "100"), (first, "4"),
            (second, "unavailable" if swap else "2"),
        ]
    }
    hass = SimpleNamespace(states=states)
    (config,) = circuit_configs_from_entry_data(
        {"mains_source_entities": list(states)},
        mains_sensor_roles=discovered_sensor_roles(hass, states),
    )
    builder = SourceSampleBuilder(hass)
    before = builder.sample_for_config(config, NOW)
    later = NOW + timedelta(seconds=10)
    for state in states.values():
        state.last_updated = later
    states["sensor.mains_watts"].state = "400"
    states[first].state = "unavailable" if swap else "-1"
    states[second].state = "8"
    after = builder.sample_for_config(config, later)
    (edge,) = NilmEdgeDetector().process_many([before, after])
    assert edge.delta_w == 300
    if swap:
        assert not edge.refinement_deltas
    else:
        assert dict(edge.refinement_deltas) == {
            "a_harmonic_active_power": -5, "b_harmonic_active_power": 6,
        }


def test_stale_or_incompatible_optional_channels_cannot_inflate_the_total():
    states = {}
    hass = SimpleNamespace(states=states)
    builder = SourceSampleBuilder(hass)
    for name, unit, value in [
        ("watts", "W", 100),
        ("phase_angle", "W", 120),
        ("amps", "A", 1),
        ("harmonic", "W", 2),
    ]:
        key = f"sensor.mains_{name}"
        states[key] = SimpleNamespace(
            entity_id=key,
            state=str(value),
            last_updated=NOW,
            attributes={"unit_of_measurement": unit},
        )
    (config,) = circuit_configs_from_entry_data(
        {"mains_source_entities": list(states)},
        mains_sensor_roles=discovered_sensor_roles(hass, states),
    )
    detector = NilmEdgeDetector()
    first = builder.sample_for_config(config, NOW)
    assert first.real_power == 100
    detector.process(first)
    later = NOW + timedelta(seconds=30)
    states["sensor.mains_watts"].state = "340"
    states["sensor.mains_watts"].last_updated = later
    states["sensor.mains_harmonic"].state = "-3"
    states["sensor.mains_harmonic"].last_updated = NOW + timedelta(seconds=1)
    states["sensor.mains_amps"].state = "3"
    states["sensor.mains_amps"].last_updated = later
    (edge,) = detector.process(builder.sample_for_config(config, later))
    assert edge.refinement_deltas == (("current", 2),)


def test_normalized_single_channel_samples_do_not_require_companion_sensors():
    before = NormalizedCircuitSample(
        timestamp=NOW, circuit_id="mixed", real_power=75, phase_angle=-179
    )
    after = replace(
        before, timestamp=NOW + timedelta(seconds=10), real_power=475, phase_angle=177
    )
    (edge,) = NilmEdgeDetector().process_many([before, after])
    assert edge.refinement_deltas == (("phase_angle", -4),)
    repeat = replace(
        after,
        timestamp=after.timestamp + timedelta(seconds=10),
        real_power=75,
        phase_angle=None,
    )
    (missing,) = NilmEdgeDetector().process_many([after, repeat])
    assert not missing.refinement_deltas
