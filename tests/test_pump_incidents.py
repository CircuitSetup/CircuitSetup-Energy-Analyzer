import json

from custom_components.circuitsetup_energy_analyzer import pump_incidents as pump
from custom_components.circuitsetup_energy_analyzer.baseline import build_baseline


def learned(run_minutes=30, cadence_minutes=40, cycles=20):
    return pump.learned_pattern(
        build_baseline("duration", [run_minutes * 60] * cycles),
        build_baseline("cadence", [cadence_minutes * 60] * (cycles - 1)),
        minimum_cycles=12,
    )


def sample(state, minute, running, flow=None, wet=False, watts=None, **kwargs):
    if "pattern" not in kwargs:
        kwargs["pattern"] = learned()
    kwargs.setdefault("transition_at", minute * 60)
    return pump.observe(
        state,
        **kwargs,
        now=minute * 60,
        power_at=minute * 60,
        watts=watts if watts is not None else (140 if running else 5),
        running=running,
        flow=flow,
        flow_readings={},
        contacts={
            "binary_sensor.basement": {"name": "Basement leak contact", "wet": wet}
        },
    )


def test_one_incident_survives_restart_and_water_evidence_changes():
    state = {}
    for minute in range(45):
        assert sample(state, minute, True) is None
    opened = sample(state, 45, True)
    assert opened[0] == "opened"
    assert "45 minutes" in opened[1] and "Water flow is unavailable." in opened[1]
    assert "Basement leak contact is dry." in opened[1]
    state = json.loads(json.dumps(state))
    assert sample(state, 46, True, True, wet=True) is None
    assert sample(state, 47, None, False) is None
    assert sample(state, 48, False, False) is None
    closed = sample(state, 53, False, False)
    assert closed[0] == "cleared"
    assert "wet" in closed[1].lower() and "flow" in closed[1].lower()
    assert sample(state, 54, False) is None
    incident = state["incident"]
    assert incident["status"] == "cleared"
    assert any(
        row["flow"] is True and row["contacts"]["binary_sensor.basement"]["wet"]
        for row in incident["timeline"]
    )


def test_confirmed_short_starts_have_a_separate_opening_and_quiet_clear():
    state = {}
    sample(state, 0, False)
    for minute in range(1, 8):
        assert sample(state, minute, bool(minute % 2), False) is None
    opened = sample(state, 8, False, False)
    assert opened[0] == "opened" and "4 short" in opened[1]
    assert state["incident"]["kind"] == "short_cycling"
    for minute in range(9, 28):
        assert sample(state, minute, False, False) is None
    assert sample(state, 28, False, False)[0] == "cleared"


def test_missing_or_replayed_watts_cannot_open_a_sustained_incident():
    state = {}
    for minute in range(50):
        assert (
            pump.observe(
                state,
                pattern=learned(),
                transition_at=None,
                now=minute * 60,
                power_at=0,
                watts=140,
                running=True,
                flow=True,
                flow_readings={},
                contacts={},
            )
            is None
        )
    assert sample(state, 51, True) is None
    assert "incident" not in state


def test_opening_distinguishes_a_flow_pulse_from_sustained_water_use():
    state = {}
    for minute in range(46):
        transition = sample(state, minute, True, flow=minute in {10, 11, 45})
    assert "Water flow is active." in transition[1]
    assert "2 of 45 measured draw minutes" in transition[1]


def test_compaction_preserves_wet_and_flow_evidence_within_the_run(monkeypatch):
    monkeypatch.setattr(pump, "MAX_ROWS", 5)
    state = {}
    for minute in range(52):
        result = sample(state, minute, minute < 46, flow=minute == 2, wet=minute == 2)
    assert result[0] == "cleared"
    assert "Wet during the incident: Basement leak contact." in result[1]
    assert "Water flow was observed" in result[1]
    assert len(state["incident"]["timeline"]) <= 5
    # Evidence from the first incident cannot carry over into a second dry run.
    for minute in range(52, 104):
        result = sample(state, minute, minute < 98, flow=False)
    assert result[0] == "cleared"
    assert "Wet during the incident" not in result[1]
    assert "Water flow was observed" not in result[1]


def test_short_starts_then_sustained_draw_stay_in_one_incident():
    state = {}
    transitions = []
    for minute in range(66):
        running = bool(minute % 2) if minute < 9 else minute < 60
        result = sample(state, minute, running, True)
        if result:
            transitions.append(result)
    assert [phase for phase, _ in transitions] == ["opened", "cleared"]
    assert "sustained draw" in transitions[-1][1]
    timeline = state["incident"]["timeline"]
    assert [r.get("pattern") for r in timeline if "pattern" in r] == ["sustained_draw"]


def test_feature_store_preserves_incident_for_next_analysis():
    from custom_components.circuitsetup_energy_analyzer.storage import (
        FeatureStoreData,
        feature_store_data_from_dict,
        feature_store_data_to_dict,
    )

    store = FeatureStoreData()
    state = store.pump_incidents_by_circuit.setdefault("pump", {})
    for minute in range(46):
        sample(state, minute, True, True)
    restored = feature_store_data_from_dict(feature_store_data_to_dict(store))
    assert restored.pump_incidents_by_circuit == store.pump_incidents_by_circuit
    assert sample(restored.pump_incidents_by_circuit["pump"], 46, True) is None


def test_identical_runtime_alerts_only_on_the_pump_for_which_it_is_unusual():
    for pattern, expected in [
        (learned(4, 12), ["opened"]),
        (learned(180, 360), []),
        (learned(4, 12, cycles=11), []),
    ]:
        state = {}
        phases = [
            transition[0]
            for minute in range(121)
            if (transition := sample(state, minute, True, pattern=pattern))
        ]
        assert phases == expected
        if phases:
            incident = state["incident"]
            assert "typically runs for 4 min" in incident["message"]
            assert incident["baseline"]["run_samples"] == 20


def test_rapid_starts_are_relative_to_the_individual_pumps_normal_cadence():
    for pattern, expected in [(learned(1, 2), []), (learned(8, 30), ["opened"])]:
        state = {}
        phases = [
            transition[0]
            for minute in range(15)
            if (transition := sample(state, minute, bool(minute % 2), pattern=pattern))
        ]
        assert phases == expected
        if phases:
            assert "typically starts every 30 min" in state["incident"]["message"]


def test_open_incident_can_recover_after_baseline_reset_or_upgrade():
    for legacy in (False, True):
        state = {}
        for minute in range(46):
            sample(state, minute, True)
        if legacy:
            del state["incident"]["baseline"]
        transitions = [
            result[0]
            for minute in range(46, 55)
            if (result := sample(state, minute, False, pattern=None))
        ]
        assert transitions == ["cleared"]


def test_short_runs_use_the_same_transition_times_as_the_training_events():
    state = {}
    # Stops are confirmed 30 s after power falls. Actual runs last only 30 s.
    pattern = learned(0.5, 8)
    sample(state, 0, False, pattern=pattern)
    for start in (1, 3, 5, 7):
        assert (
            sample(state, start + 0.1, True, pattern=pattern, transition_at=start * 60)
            is None
        )
        result = sample(
            state, start + 1, False, pattern=pattern, transition_at=(start + 0.5) * 60
        )
    assert result and "4 short starts" in result[1]


def test_pending_off_cannot_open_and_pending_on_cannot_clear_an_incident():
    state = {}
    for minute in range(46):
        assert sample(state, minute, True, settled=minute != 45) is None
    assert sample(state, 46, True)[0] == "opened"
    for minute in range(47, 53):
        assert sample(state, minute, False, settled=minute != 52) is None
    assert sample(state, 53, False)[0] == "cleared"
