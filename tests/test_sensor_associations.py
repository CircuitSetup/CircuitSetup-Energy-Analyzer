"""Behavior of automatic sensor discovery and the electrical evidence it learns."""

from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer import sensor_associations as sa
from custom_components.circuitsetup_energy_analyzer.const import DOMAIN


def state(entity, value, **attributes):
    return SimpleNamespace(entity_id=entity, state=value, attributes=attributes)


def test_discovery_limits_and_independence():
    entities = [
        state("light.lamp", "on"),
        state("switch.relay", "off"),
        state("sensor.amps", "3", unit_of_measurement="A"),
        state("sensor.cycle", "running", device_class="enum"),
        state("binary_sensor.door", "off"),
        state("binary_sensor.derived", "off"),
        state("switch.diag", "on"),
        state("binary_sensor.own", "on"),
        state("switch.group", "on", entity_id=["light.lamp"]),
    ]
    registry = {
        "switch.diag": SimpleNamespace(entity_category="diagnostic"),
        "binary_sensor.derived": SimpleNamespace(platform="template"),
        "binary_sensor.own": SimpleNamespace(platform=DOMAIN),
    }
    ids, skipped = sa.discover(
        entities, registry, {"switch.relay", "binary_sensor.door"}
    )
    assert set(ids) == {"light.lamp", "sensor.cycle"}
    assert skipped == 0
    ids, skipped = sa.discover(
        [state(f"light.l{i}", "off") for i in range(1050)], {}, set()
    )
    assert len(ids) == 1024 and skipped == 26


@pytest.mark.parametrize(
    ("entity", "before", "after", "expected"),
    [
        ("cover.garage", "closed", "opening", True),
        ("cover.garage", "open", "closing", True),
        ("cover.garage", "opening", "open", False),
        ("light.lamp", "off", "on", True),
        ("switch.relay", "unavailable", "on", None),
        ("fan.room", "on", "on", None),
        ("sensor.cycle", "idle", "washing", True),
        ("sensor.cycle", "drying", "complete", False),
        ("sensor.cycle", "washing", "drying", None),
    ],
)
def test_meaningful_changes(entity, before, after, expected):
    assert sa.transition(state(entity, before), state(entity, after)) is expected


def test_climate_uses_equipment_not_setpoint():
    idle = state("climate.room", "cool", hvac_action="idle")
    cool = state("climate.room", "cool", hvac_action="cooling")
    assert sa.transition(idle, cool) is True
    assert sa.transition(None, cool) is None
    assert (
        sa.transition(state("switch.x", "off", restored=True), state("switch.x", "on"))
        is None
    )


def run(engine, count=10, watts=12, delay=1, duration=12, inverse=False, start=0):
    for i in range(start, start + count):
        t = 1000 + i * 800
        engine.signal("light.lamp", t, not inverse)
        engine.step("branch", t + delay, 15, watts)
        engine.signal("light.lamp", t + duration, inverse)
        engine.step("branch", t + delay + duration, 15 + watts, -watts)
    return engine.results(t + delay + duration)


def test_review_then_assist_and_contradictions():
    engine = sa.Learner()
    assert not run(engine, 4)
    (row,) = run(engine, 1, start=4)
    assert not row["assist"] and row["matches"] == 5
    (row,) = run(engine, 5, start=5)
    assert row["assist"] and row["watts"] == 12
    assert row["duration"] == 12 and row["lag"] == 1
    assert row["relationship"] == "sustained"
    assert row["evidence"]["before"] == 15
    for i in range(15):
        engine.signal("light.lamp", 11000 + i * 50, True)
    assert not engine.results(12000)


@pytest.mark.parametrize(
    ("delay", "inverse", "relation"),
    [
        (80, False, "delayed"),
        (-2, False, "sustained"),
        (1, True, "inverse"),
    ],
)
def test_lag_and_direction(delay, inverse, relation):
    (row,) = run(sa.Learner(), delay=delay, inverse=inverse)
    assert row["lag"] == delay and row["relationship"] == relation


def test_opener_and_courtesy_light_do_not_share_runtime():
    engine = sa.Learner()
    for i in range(12):
        t = 1000 + i * 600
        engine.step("garage", t, 20, 450)
        engine.signal("cover.door", t + 1, True)
        engine.step("garage", t + 5, 470, 60)
        engine.step("garage", t + 12, 530, -450)
        engine.signal("cover.door", t + 13, False)
        engine.step("garage", t + 245, 80, -60)
    rows = engine.results(t + 300)
    motor, lamp = sorted(rows, key=lambda r: -r["watts"])
    assert motor["duration"] == 12 and motor["relationship"] == "momentary"
    assert lamp["relationship"] == "associated" and lamp["duration"] == 240


def test_background_and_duplicate_triggers_cannot_auto_identify():
    engine = sa.Learner()
    for i in range(12):
        t = 1000 + 600 * i
        engine.signal("switch.a", t, True)
        engine.signal("switch.b", t, True)
        engine.step("garage", t, 20, 450)
        engine.step("garage", t + 8, 470, -450)
    assert not any(r["assist"] for r in engine.results(t + 10))
    for i in range(30):
        engine.step("garage", t + 50 + 30 * i, 20, 450)
    assert not engine.results(t + 1000)


def test_retention_and_relearning():
    engine = sa.Learner()
    (row,) = run(engine)
    new = sa.Learner()
    new.restore(engine.snapshot(10000), {"branch"}, {"light.lamp"}, 10000)
    assert new.results(10000) == [row]
    assert not new.results(10000 + 31 * 86400)
    other = sa.Learner()
    other.restore(engine.snapshot(10000), set(), {"light.lamp"}, 10000)
    assert not other.results(10000)
    assert engine.snapshot(10000 + sa.RETENTION) == {
        "signals": {},
        "runs": {},
        "pairs": [],
    }


def test_staggered_schedules_prefer_matching_switch_and_circuit():
    engine = sa.Learner()
    for i in range(12):
        for index in range(4):
            t = 1000 + 60 * i + 7 * index
            engine.signal(f"switch.s{index}", t, True)
            engine.step(f"c{index}", t, 0, 100)
        for index in range(4):
            t = 1000 + 60 * i + 7 * index + 30
            engine.signal(f"switch.s{index}", t, False)
            engine.step(f"c{index}", t, 100, -100)
    rows = engine.results(t + 5)
    assert len(rows) == 4
    assert all(r["assist"] and r["lag"] == 0 for r in rows)


def test_no_double_suggestion_on_mains_and_branch():
    engine = sa.Learner()
    for i in range(10):
        t = 1000 + i * 900
        engine.signal("switch.garage", t, True)
        for key in ("mains", "branch"):
            engine.step(key, t, 15, 425)
            engine.step(key, t + 12, 440, -425)
        engine.signal("switch.garage", t + 12, False)
    rows = engine.results(t + 15, mains={"mains"})
    assert [r["circuit_id"] for r in rows] == ["branch"]


def test_repeated_lookalikes_without_matching_stops_cannot_be_status():
    engine = sa.Learner()
    for i in range(12):
        t = 1000 + i * 900
        engine.signal("binary_sensor.door", t, True)
        engine.step("light", t, 10, 40)
        engine.step("light", t + 240, 50, -40)
        engine.signal("binary_sensor.door", t + 8, False)
    (row,) = engine.results(t + 300)
    assert row["relationship"] == "associated"
    assert not row["assist"]


def test_expired_observations_cannot_reappear_as_fresh():
    engine = sa.Learner()
    run(engine, count=10)
    first = 10000 + 31 * 86400
    engine.signal("light.lamp", first, True)
    engine.step("branch", first + 1, 15, 12)
    assert not engine.results(first + 1)


def test_gap_prevents_stop_across_meter_outage():
    engine = sa.Learner()
    engine.step("mixed", 1, 12, 50)
    engine.gap("mixed")
    engine.step("mixed", 120, 62, -50)
    assert not engine.runs["mixed"][0].end


def test_cannot_reuse_sensor_start_for_extra_steps():
    engine = sa.Learner()
    for i in range(5):
        t = 1000 + 600 * i
        engine.signal("light.a", t, True)
        engine.step("mixed", t, 0, 50)
        engine.step("mixed", t + 2, 50, 50)
    assert not engine.results(t + 10)


def test_interleaved_cycles_do_not_match_a_shared_schedule_by_chance():
    engine = sa.Learner()
    for i in range(10):
        t = 1000 + 600 * i
        engine.signal("light.a", t, True)
        engine.step("mixed", t, 0, 50)
        engine.step("mixed", t + 45, 0, 50)
    assert not engine.results(t + 100)


def test_stop_must_follow_its_own_sensor_start():
    learner = sa.Learner()
    for i in range(10):
        t = 1000 + 120 * i
        learner.signal("switch.relay", t - 1, False)
        learner.signal("switch.relay", t, True)
        learner.step("garage", t, 0, 100)
        learner.step("garage", t + 3, 100, -100)
    (row,) = learner.results(t + 3)
    assert row["relationship"] != "sustained"
    assert not row["assist"]


def test_expired_pairs_free_capacity_before_new_events(monkeypatch):
    monkeypatch.setattr(sa, "MAX_PAIRS", 1)
    learner = sa.Learner()
    assert run(learner)
    for i in range(10):
        t = 10000 + sa.RETENTION + 900 * i
        learner.signal("light.new", t, True)
        learner.step("new", t, 10, 42)
        learner.signal("light.new", t + 15, False)
        learner.step("new", t + 15, 52, -42)
    (row,) = learner.results(t + 15)
    assert row["entity_id"] == "light.new" and row["matches"] == 10
    assert len(learner.pairs) == 1
