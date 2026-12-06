import json

from custom_components.circuitsetup_energy_analyzer import pump_incidents as pump


def sample(state, minute, running, flow=None, wet=False, watts=None):
    return pump.observe(
        state,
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
    for minute in range(9, 22):
        assert sample(state, minute, False, False) is None
    assert sample(state, 23, False, False)[0] == "cleared"


def test_missing_or_replayed_watts_cannot_open_a_sustained_incident():
    state = {}
    for minute in range(50):
        assert (
            pump.observe(
                state,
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
