"""NILM learning and independently metered history replay contracts."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from custom_components.circuitsetup_energy_analyzer import nilm, ux

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_adaptive_preset_is_specific_to_nilm_and_respects_noise():
    assert ux.nilm_detection_min_delta_w("adaptive") == 25
    assert ux.nilm_detection_min_delta_w("sensitive") == 50
    assert ux.normalize_sensitivity("adaptive") == "balanced"
    detector = nilm.NilmEdgeDetector(min_delta_w=25)
    detector._stable_changes_w.extend([-12, 12] * 8)
    assert detector.effective_min_delta_w == 36


def test_established_patterns_expire_without_displacing_recent_learning():
    old = {
        "signature_id": "on-1",
        "median_delta_w": 2600,
        "occurrence_count": 4,
        "feedback_fingerprint": "original",
        "last_observed_at": NOW.isoformat(),
    }
    recent = dict(old, feedback_fingerprint="new", median_delta_w=700)
    retained = nilm.retain_established_patterns(
        [old], [recent], NOW + timedelta(days=1)
    )
    assert len(retained) == 1
    assert retained[0]["feedback_fingerprint"] == "original"
    assert retained[0]["signature_id"] != "on-1"
    assert not nilm.retain_established_patterns(retained, [], NOW + timedelta(days=8))
    assert not nilm.retain_established_patterns(
        [old], [dict(recent, median_delta_w=2550)], NOW
    )
    assert not nilm.retain_established_patterns([dict(old, ignored=True)], [], NOW)
    assert nilm.retain_established_patterns(
        [dict(old, median_delta_w=35)], [dict(recent, median_delta_w=70)], NOW
    )
    assert nilm.retain_established_patterns(
        [dict(old, median_delta_var=500)],
        [dict(recent, median_delta_w=2550, median_delta_var=10)],
        NOW,
    )


def test_agreement_only_ranks_eligible_matches():
    start = nilm.NilmEdge(
        NOW, 1090, refinement_deltas=(("a_current", 7), ("a_phase_angle", 30))
    )
    spec = {
        "signature_fingerprint": "motor",
        "median_delta_w": 1000,
        "refinement_profile": {"a_current": [7, 0.1], "a_phase_angle": [30, 1]},
    }

    def match(cutoff, specs):
        return nilm.pair_nilm_sessions_for_signatures(
            [start],
            mains_circuit_id="mains",
            signature_specs=specs,
            min_confidence=cutoff,
            ambiguity_margin=0.01,
        )

    # A 90 W residual scores 0.64 before considering optional evidence.
    assert not match(0.66, [spec])
    other = dict(spec, signature_fingerprint="other", refinement_profile={})
    (winner,) = match(0.6, [other, spec])
    assert not winner.ambiguous
    assert winner.signature_fingerprint == "motor"


def test_electrical_agreement_requires_independent_reliable_measurements():
    profile = (("a_current", 7, 0.1), ("b_current", 7, 0.1), ("b_phase_angle", 30, 1))
    currents = (("a_current", 7), ("b_current", 7))
    assert nilm.refine_nilm_score(0.8, profile, currents) == 0.8
    assert (
        0.8
        < nilm.refine_nilm_score(0.8, profile, (*currents, ("b_phase_angle", 30)))
        <= 0.85 + 1e-8
    )
    assert (
        nilm.refine_nilm_score(0.8, profile, (*currents, ("b_phase_angle", -50))) < 0.8
    )
    assert nilm.refine_nilm_score(1, profile, (*currents, ("b_phase_angle", 30))) == 1


def test_scale_requires_repeated_isolated_changes_and_brackets_transition():
    from custom_components.circuitsetup_energy_analyzer import nilm_history as history

    events = [(NOW + timedelta(minutes=i), "heater", 1500) for i in range(16)]
    meters = [(t, 3000 if i < 8 else 1500) for i, (t, _, _) in enumerate(events)]
    assert not history.scale_periods(events[:3], meters)
    assert not history.scale_periods(sorted(events * 2), meters)
    periods = history.scale_periods(events, meters)
    assert [p.ratio for p in periods] == [2, 1]
    assert periods[0].last == events[7][0]
    assert periods[1].first == events[8][0]
    assert history.scale_at(events[7][0] + timedelta(seconds=30), periods) is None
    assert history.scale_at(events[6][0], periods) == 2
    assert history.scale_at(events[12][0], periods) == 1


def test_history_scales_only_affected_fields():
    from custom_components.circuitsetup_energy_analyzer import nilm_history as history
    from custom_components.circuitsetup_energy_analyzer.normalize import (
        NormalizedCircuitSample,
    )

    raw = NormalizedCircuitSample(
        circuit_id="m",
        timestamp=NOW,
        real_power=1000,
        current=8,
        reactive_power=60,
        apparent_power=1100,
        power_factor=0.9,
        leg_a_real_power=800,
        leg_b_real_power=200,
        refinement_readings=(
            ("a_current", "a", 6, NOW),
            ("b_phase_angle", "p", 22, NOW),
            ("b_harmonic_active_power", "h", 5, NOW),
        ),
    )
    sample = history.correct_sample(raw, 2)
    assert (
        sample.real_power,
        sample.current,
        sample.reactive_power,
        sample.apparent_power,
    ) == (500, 4, 30, 550)
    assert sample.power_factor == 0.9
    assert (sample.leg_a_real_power, sample.leg_b_real_power) == (400, 100)
    assert [row[2] for row in sample.refinement_readings] == [3, 22, 5]
    assert raw.real_power == 1000


def test_history_scores_unidentified_and_unseen_labels_without_lookahead():
    from custom_components.circuitsetup_energy_analyzer import nilm_history as history

    edges = [nilm.NilmEdge(NOW + timedelta(minutes=i * 3), 1200) for i in range(10)]
    refs = [(e.timestamp, "dryer", 1200) for e in edges]
    refs[-1] = (edges[-1].timestamp, "heater", 1200)
    refs.append((NOW + timedelta(minutes=33), "pump", 300))
    result = history.evaluate(edges, refs, edges[6].timestamp)
    assert result["references"] == 5
    assert result["correct"] == 3
    assert result["wrong"] == 1
    assert result["unidentified"] == 1
    assert result["by_circuit"]["pump"]["unmatched"] == 1
    assert result["by_circuit"]["heater"]["wrong"] == 1
    no_training = history.evaluate(edges, refs, NOW)
    assert no_training["correct"] == 0
    assert no_training["precision_pct"] is None


def test_backfill_only_corrects_confirmed_transitions_and_never_twice():
    from custom_components.circuitsetup_energy_analyzer import nilm_history as h
    from custom_components.circuitsetup_energy_analyzer.normalize import (
        NormalizedCircuitSample,
    )

    base = NOW + timedelta(seconds=20)
    periods = [
        h.ScalePeriod(NOW, base, 2, 1.98, 8),
        h.ScalePeriod(
            base + timedelta(minutes=2), base + timedelta(minutes=10), 1, 0.99, 8
        ),
    ]
    rows = [
        NormalizedCircuitSample(
            circuit_id="m",
            timestamp=NOW + timedelta(seconds=i * 10),
            real_power=w,
            leg_a_real_power=w * 0.6,
            leg_b_real_power=w * 0.4,
        )
        for i, w in enumerate((10, 100, 3100))
    ]
    a = nilm.NilmEdge(base, 3000, leg_a_delta_w=1800, leg_b_delta_w=1200)
    b = nilm.NilmEdge(base + timedelta(minutes=1), -1800, direction="off")
    c = nilm.NilmEdge(base + timedelta(minutes=4), 400)
    rebuilt, dropped = h.rebuild_edges([a, b, c], rows, periods)
    assert dropped == 1
    assert [e.delta_w for e in rebuilt] == [1500, 400]
    assert a.delta_w == 3000
    assert h.rebuild_edges(rebuilt, rows, periods) is None
    earlier = replace(a, timestamp=NOW - timedelta(seconds=1))
    assert h.rebuild_edges([earlier, a, b, c], rows, periods) is None
    assert h.rebuild_edges([a, b, c], rows, periods[:1]) is None


def test_history_recommendation_requires_support_and_limits_wrong_calls():
    from custom_components.circuitsetup_energy_analyzer import nilm_history as h

    def score(good, bad):
        return {"correct": good, "wrong": bad, "references": 90}

    assert (
        h.recommend({"sensitive": score(12, 2), "adaptive": score(15, 1)}, "sensitive")
        == "adaptive"
    )
    assert (
        h.recommend({"sensitive": score(12, 2), "adaptive": score(15, 4)}, "sensitive")
        is None
    )
    assert (
        h.recommend({"sensitive": score(0, 0), "adaptive": score(1, 0)}, "sensitive")
        is None
    )


def test_recorder_replay_limits_to_configured_independent_watt_sources():
    from types import SimpleNamespace

    from custom_components.circuitsetup_energy_analyzer import nilm_history_ha as ha
    from custom_components.circuitsetup_energy_analyzer.models import (
        CircuitMode,
        SensorRef,
        SensorRole,
    )

    def cfg(name, entity, mode=CircuitMode.SINGLE_PHASE):
        return SimpleNamespace(
            circuit_id=name,
            mode=mode,
            sensors=(SensorRef(entity, SensorRole.REAL_POWER),),
        )

    mains = cfg("mains", "sensor.grid", CircuitMode.MAINS_NILM)
    branch = cfg("water", "sensor.heater")
    configs = [
        mains,
        cfg("dup", "sensor.grid"),
        branch,
        cfg("copy", "sensor.heater"),
        cfg("other", "sensor.other", CircuitMode.MAINS_NILM),
    ]
    assert ha.reference_configs(mains, configs) == [branch]


def test_recorder_history_handles_unit_changes_and_missing_state():
    from types import SimpleNamespace

    from custom_components.circuitsetup_energy_analyzer import nilm_history_ha as ha

    rows = [
        SimpleNamespace(
            last_updated=NOW + timedelta(seconds=10 * i),
            state=v,
            attributes={"unit_of_measurement": unit},
        )
        for i, (v, unit) in enumerate(
            [("1", "kW"), ("1000", "W"), ("bad", "W"), ("3", "VA")]
        )
    ]
    assert ha.branch_power({"sensor.x": rows}, ["sensor.x"]) == [
        (NOW, 1000),
        (NOW + timedelta(seconds=10), 1000),
    ]


async def test_history_rebuild_is_scoped_to_unreviewed_unchanged_events():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.circuitsetup_energy_analyzer.managers import nilm_controller
    from custom_components.circuitsetup_energy_analyzer.processors.nilm_sample import (
        _nilm_edge_to_storage,
    )

    raw = nilm.NilmEdge(NOW, 2000)
    fixed = nilm.NilmEdge(NOW, 1000)
    stored = [_nilm_edge_to_storage(raw)]
    data = SimpleNamespace(
        nilm_signatures={"m": []},
        nilm_unmatched_edges_by_circuit={"m": stored},
        nilm_appliance_assignments_by_circuit={"m": [{"assignment_id": "keep"}]},
        nilm_label_intervals_by_circuit={},
    )
    meter = SimpleNamespace(
        store_data=data,
        current_time=lambda: NOW,
        store_persistence=SimpleNamespace(
            mark_dirty=lambda: None, async_save_if_dirty=AsyncMock()
        ),
    )
    ctrl = nilm_controller.NilmController(
        meter, label_interval_max_items=10, assignment_max_items=10
    )
    assert not ctrl.can_rebuild_history("m")
    data.nilm_appliance_assignments_by_circuit.clear()
    assert ctrl.can_rebuild_history("m")
    assert not await ctrl.async_rebuild_history("m", [], [fixed], [])
    assert data.nilm_unmatched_edges_by_circuit["m"] == stored

    from unittest.mock import Mock

    import pytest

    processor = SimpleNamespace(
        unmatched_edges_by_circuit={"m": [raw]},
        _evaluated_signature_circuits={"m"},
        detectors={"m": object()},
    )
    ctrl._sample_processor = processor
    ctrl.signature_payloads = Mock(return_value=[{"median_delta_w": 1000}])
    store = meter.store_persistence.async_save_if_dirty
    store.side_effect = OSError("write error")
    with pytest.raises(OSError):
        await ctrl.async_rebuild_history("m", stored, [fixed], [object()])
    assert processor.unmatched_edges_by_circuit["m"] == [raw]
    assert data.nilm_unmatched_edges_by_circuit["m"] == stored
    assert "m" in processor.detectors
    store.side_effect = None
    assert await ctrl.async_rebuild_history("m", stored, [fixed], [object()])
    assert processor.unmatched_edges_by_circuit["m"] == [fixed]
    assert data.nilm_unmatched_edges_by_circuit["m"][0]["delta_w"] == 1000
    assert "m" not in processor.detectors
    assert not await ctrl.async_rebuild_history("m", stored, [fixed], [object()])


async def test_workspace_evaluation_rejects_arbitrary_entities(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.circuitsetup_energy_analyzer import panel

    monkeypatch.setattr(
        panel.web, "json_response", lambda data, status=200: (status, data)
    )

    class Request(SimpleNamespace):
        def __getitem__(self, key):
            return getattr(self, key)

    request = Request(
        hass_user=SimpleNamespace(is_admin=True),
        app={panel.KEY_HASS: SimpleNamespace(data={})},
        json=AsyncMock(
            return_value={
                "entry_id": "unknown",
                "circuit_id": "sensor.other",
                "action": "start",
            }
        ),
    )
    code, _ = await panel.NilmWorkspaceHistoryView().post(request)
    assert code == 404
    import pytest
    from homeassistant.exceptions import Unauthorized

    request.hass_user.is_admin = False
    with pytest.raises(Unauthorized):
        await panel.NilmWorkspaceHistoryView().post(request)


def test_branch_groups_do_not_swallow_one_second_reporting():
    from types import SimpleNamespace

    from custom_components.circuitsetup_energy_analyzer import nilm_history_ha as ha

    data = {
        key: [
            SimpleNamespace(
                last_updated=NOW + timedelta(seconds=i),
                state=i,
                attributes={"unit_of_measurement": "W"},
            )
            for i in range(5)
        ]
        for key in ["a", "b"]
    }
    assert [w for _, w in ha.branch_power(data, ["a", "b"])] == [0, 2, 4, 6, 8]


def test_history_analysis_runs_all_presets_without_mixing_circuits(monkeypatch):
    from types import SimpleNamespace

    from custom_components.circuitsetup_energy_analyzer import nilm_history_ha as ha
    from custom_components.circuitsetup_energy_analyzer.models import (
        ApplianceProfile,
        CircuitConfig,
        CircuitMode,
        SensorRef,
        SensorRole,
    )

    def config(name, mode):
        return CircuitConfig(
            name,
            name,
            next(iter(ApplianceProfile)),
            mode,
            sensors=(SensorRef("sensor." + name, SensorRole.REAL_POWER),),
        )

    mains = config("main", CircuitMode.MAINS_NILM)
    reference = config("branch", CircuitMode.SINGLE_PHASE)
    rows = {
        "sensor." + name: [
            SimpleNamespace(
                last_updated=NOW + timedelta(seconds=10 * i),
                state=str(
                    (200 if name == "main" else 0) + (1200 if i % 12 >= 6 else 0)
                ),
                attributes={"unit_of_measurement": "W"},
            )
            for i in range(240)
        ]
        for name in ("main", "branch")
    }
    samples = ha._samples(rows, mains)
    powers = ha.branch_power(rows, ["sensor.branch"])
    report, _ = ha._analyse(
        samples,
        {"branch": powers},
        [reference],
        "sensitive",
        NOW,
        NOW + timedelta(seconds=2400),
    )
    assert report["calibration"][0]["ratio"] == 1
    for preset in ["quiet", "balanced", "sensitive", "adaptive"]:
        assert report["results"][preset]["references"] == 10
        assert report["results"][preset]["correct"] == 10
    assert report["recommended"] is None

    small, _ = ha._analyse(
        [
            replace(s, real_power=200 + (35 if w else 0))
            for s, (_, w) in zip(samples, powers, strict=True)
        ],
        {"branch": [(t, 35 if w else 0) for t, w in powers]},
        [reference],
        "sensitive",
        NOW,
        NOW + timedelta(seconds=2400),
    )
    assert all(row["references"] == 10 for row in small["results"].values())
    assert small["results"]["adaptive"]["correct"] > 0

    # Calibration visible only in the holdout may warn, never tune the replay.
    seen = []

    def record(samples, periods, floor):
        seen.append(periods)
        return []

    monkeypatch.setattr(ha, "detect", record)
    late, _ = ha._analyse(
        samples,
        {"branch": [(t, w / 2) for t, w in powers[120:]]},
        [reference],
        "sensitive",
        NOW,
        NOW + timedelta(seconds=2400),
    )
    assert late["calibration"][0]["ratio"] == 2
    assert seen == [[], [], [], []]
    assert late["recommended"] is None


def test_common_gain_jump_does_not_learn_a_shutoff():
    from dataclasses import replace

    from custom_components.circuitsetup_energy_analyzer.normalize import (
        NormalizedCircuitSample,
    )

    base = NormalizedCircuitSample(
        circuit_id="m",
        timestamp=NOW,
        real_power=3900,
        leg_a_real_power=1500,
        leg_b_real_power=2400,
        leg_a_current=14.5,
        leg_b_current=22.5,
        reactive_power=-680,
        apparent_power=4500,
        power_factor=0.86,
    )
    corrected = replace(
        base,
        timestamp=NOW + timedelta(seconds=10),
        real_power=1940,
        leg_a_real_power=748,
        leg_b_real_power=1192,
        leg_a_current=7.2,
        leg_b_current=11.2,
        reactive_power=-344,
        apparent_power=2245,
    )
    detector = nilm.NilmEdgeDetector()
    detector.process(base)
    assert not detector.process(corrected)
    assert detector.last_gain_change_at == corrected.timestamp

    def normalized(sm):
        return replace(
            sm,
            leg_a_current=None,
            leg_b_current=None,
            refinement_readings=(
                ("a_current", "left", sm.leg_a_current, sm.timestamp),
                ("b_current", "right", sm.leg_b_current, sm.timestamp),
            ),
        )

    assert nilm.common_gain_change(normalized(base), normalized(corrected)) == 0.5
    normal = replace(
        corrected,
        timestamp=NOW + timedelta(seconds=20),
        real_power=2300,
        leg_a_real_power=1108,
    )
    assert detector.process(normal)[0].delta_w == 360
    for genuine in (
        replace(corrected, leg_a_current=10),
        replace(corrected, reactive_power=-660),
        replace(corrected, leg_b_real_power=900),
    ):
        test = nilm.NilmEdgeDetector()
        test.process(base)
        assert test.process(genuine)


async def test_history_job_is_bound_to_the_meter_source_and_preview():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.circuitsetup_energy_analyzer import nilm_history_ha as ha

    controller = SimpleNamespace(async_rebuild_history=AsyncMock(return_value=True))
    source = SimpleNamespace(circuit_id="main")
    job = {
        "source": source,
        "token": "current",
        "result": {"status": "ready"},
        "proposal": (["old"], ["new"], ["signatures"]),
        "finished": datetime.now(UTC),
    }
    meter = SimpleNamespace(nilm_controller=controller, _nilm_history_job=job)
    for cfg, token in [
        (source, "wrong"),
        (SimpleNamespace(circuit_id="other"), "current"),
    ]:
        reply = await ha.history_action(None, meter, cfg, "apply", token)
        assert reply["status"] == "expired"
    controller.async_rebuild_history.assert_not_awaited()
    reply = await ha.history_action(None, meter, source, "apply", "current")
    assert reply["status"] == "applied"
    controller.async_rebuild_history.assert_awaited_once_with(
        "main", ["old"], ["new"], ["signatures"]
    )
    assert (await ha.history_action(None, meter, source, "apply", "current"))[
        "status"
    ] == "expired"


def test_inferred_scale_median_includes_every_supported_run():
    from custom_components.circuitsetup_energy_analyzer import nilm_history as h

    refs = [(NOW + timedelta(minutes=i), "branch", 1000) for i in range(13)]
    mains = [
        (t, w)
        for (t, _, _), w in zip(refs, [1920] * 6 + [1000] + [2080] * 6, strict=True)
    ]
    (period,) = h.scale_periods(refs, mains)
    assert period.count == 12
    assert period.observed == 2
