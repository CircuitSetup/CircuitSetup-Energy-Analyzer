"""Operating stage and passive deterioration checks using recorded-like traces."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.circuitsetup_energy_analyzer.appliance_watch import (
    StageTracker,
    evaluate_watch,
)
from custom_components.circuitsetup_energy_analyzer.events import CircuitEventDetector
from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitMode,
    EventType,
    SensorRole,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
FRIDGE = CircuitConfig(
    "cold", "Fridge", ApplianceProfile.REFRIGERATOR, CircuitMode.SINGLE_PHASE
)


def reading(n, power=90, var=-16, va=155, current=1.26, pf=0.58, *, age=0, at=START):
    when = at + timedelta(seconds=n * 10)
    return NormalizedCircuitSample(
        timestamp=when,
        circuit_id="cold",
        real_power=power,
        reactive_power=var,
        apparent_power=va,
        power_factor=pf,
        current=current,
        voltage=123,
        peak_current=4.16,
        source_updated_at_by_role=tuple(
            (r, when if r == SensorRole.REAL_POWER else when - timedelta(seconds=age))
            for r in SensorRole
        ),
    )


def feed(tracker, sample, context=None):
    tracker.observe(sample, context or {}, "UTC", maintenance=False)


@pytest.mark.parametrize(
    "profile", [ApplianceProfile.DRYER, ApplianceProfile.EV_CHARGER]
)
def test_learned_status_resolves_only_ambiguous_watts_after_dwell(profile):
    tracker = StageTracker(replace(FRIDGE, appliance_profile=profile))
    for day in range(2):
        for n in range(12):
            feed(tracker, reading(day * 8640 + n), {"activity": 1})
        for n in range(12, 24):
            feed(tracker, reading(day * 8640 + n, 35, va=60), {"activity": 0})
    feed(tracker, reading(17280, 1))
    tracker.result = tracker.evaluate({})
    detector = CircuitEventDetector(
        appliance_profile=profile,
        on_threshold_w=120,
        off_threshold_w=15,
        on_dwell_seconds=10,
        off_dwell_seconds=10,
    )

    def process(n, power, va=155):
        sample = reading(17280 + n, power, va=va)
        return detector.process(
            replace(sample, operating_match=tracker.operating_match(sample))
        )

    assert not process(0, 1)
    assert not process(1, 90)
    assert process(2, 90)[0].event_type == EventType.START
    assert not process(3, 35, 60)
    assert process(4, 35, 60)[0].event_type == EventType.STOP
    # New conflicting evidence on a later day cancels the learned start.
    for n in range(1, 13):
        feed(tracker, reading(17280 + n), {"activity": 0})
    feed(tracker, reading(25920))
    tracker.result = tracker.evaluate({})
    assert tracker.operating_match(reading(25921)) is None


@pytest.mark.parametrize("constant_flow", [True, False])
def test_dishwasher_needs_more_flow_than_standby_and_bounds_low_power_wait(
    constant_flow,
):
    tracker = StageTracker(
        replace(FRIDGE, appliance_profile=ApplianceProfile.DISHWASHER)
    )
    for day in range(2):
        for n in range(366):
            feed(
                tracker, reading(day * 8640 + n, 1), {"flow_lpm": float(constant_flow)}
            )
        for n in range(366, 378):
            feed(tracker, reading(day * 8640 + n, 35, va=60), {"flow_lpm": 2})
    feed(tracker, reading(17280, 1))
    tracker.result = tracker.evaluate({})
    detector = CircuitEventDetector(
        appliance_profile=ApplianceProfile.DISHWASHER,
        on_threshold_w=15,
        off_threshold_w=10,
        on_dwell_seconds=10,
        off_dwell_seconds=10,
        merge_gap_seconds=60,
    )

    def process(n, power):
        sample = reading(17280 + n, power, va=60)
        return detector.process(
            replace(sample, operating_match=tracker.operating_match(sample))
        )

    assert not process(0, 1)
    assert not process(1, 6)
    assert not process(2, 6)
    assert not process(3, 35)
    assert process(4, 35)[0].event_type == EventType.START
    assert not process(5, 6)
    if constant_flow:
        assert process(6, 6)[0].event_type == EventType.STOP
        return
    for n in range(6, 11):
        assert not process(n, 6)
    assert process(11, 6)[0].event_type == EventType.STOP
    assert not process(12, 35)
    assert process(13, 35)[0].event_type == EventType.START
    assert not process(14, 1)
    assert process(15, 1)[0].event_type == EventType.STOP


def test_same_watts_different_signatures_recur_and_remain_separate():
    tracker = StageTracker(FRIDGE)
    for n in range(36):
        if 12 <= n < 24:
            feed(tracker, reading(n, 179.57, -0.27, 183.93, 1.497, 0.976))
        else:
            feed(tracker, reading(n, 179.69, 290.87, 349.40, 2.845, 0.514))
    stages = tracker.today["stages"]
    assert len(stages) == 2
    high, low = sorted(stages.values(), key=lambda row: -row["var"])
    assert high["var"] == pytest.approx(290.87)
    assert high["pf"] == pytest.approx(0.514)
    assert low["var"] == pytest.approx(-0.27)
    assert high["visits"] == 2
    assert abs(high["w"] - low["w"]) < 1
    assert high["seconds"] + low["seconds"] <= 350
    assert high["crest"] == pytest.approx(4.16 / 2.845, rel=0.01)


def test_cached_updates_and_gaps_cannot_manufacture_a_stage():
    tracker = StageTracker(FRIDGE)
    for n in [0, 1, 1, 1, 1, 1, 2, 200, 201, 202, 203, 204]:
        feed(tracker, reading(n))
    assert not tracker.today["stages"]
    feed(tracker, reading(205))
    row = next(iter(tracker.today["stages"].values()))
    assert row["seconds"] <= 50
    assert tracker.today["covered_s"] <= 70


def test_stale_secondary_data_is_neutral_and_pf_can_be_derived():
    tracker = StageTracker(FRIDGE)
    for n in range(6):
        feed(tracker, reading(n, age=35))
    row = next(iter(tracker.today["stages"].values()))
    assert "pf" not in row
    assert "var" not in row
    assert "crest" not in row
    tracker = StageTracker(FRIDGE)
    for n in range(6):
        feed(tracker, reading(n, pf=None))
    row = next(iter(tracker.today["stages"].values()))
    assert row["pf"] == pytest.approx(90 / 155, abs=0.001)
    assert row["derived_pf"] == 1


def test_unstable_or_inconsistent_samples_do_not_establish_baseline():
    tracker = StageTracker(FRIDGE)
    for n in range(30):
        feed(tracker, reading(n, power=90 if n % 2 else 420))
    assert not tracker.today["stages"]
    for n in range(30, 50):
        feed(tracker, reading(n, power=100, va=40))
    assert not tracker.today["stages"]


def day(n, w=90.0, var=-16.0, seconds=36000, **other):
    return {
        "date": (START + timedelta(days=n)).date().isoformat(),
        "covered_s": 86000,
        "span_s": 86400,
        "stages": {
            "1": {
                "seconds": seconds,
                "w": w,
                "var": var,
                "pf": 0.58,
                "visits": 5,
                **other,
            }
        },
    }


def test_watch_needs_comparable_history_and_persistent_departure():
    normal = [day(n) for n in range(14)]
    assert evaluate_watch(normal)["status"] == "learning"
    assert evaluate_watch(normal + [day(14), day(15), day(16)])["status"] == "normal"
    single = normal + [day(14), day(15), day(16, w=115)]
    assert evaluate_watch(single)["status"] == "normal"
    change = normal + [day(14), day(15, w=115), day(16, w=115)]
    result = evaluate_watch(change)
    assert result["status"] == "watch"
    assert result["metrics"][0]["metric"] == "w"
    assert result["power_delta_kwh"] == pytest.approx(0.25)
    assert result["time_delta_kwh"] == 0
    assert result["notifications_enabled"] is False
    assert evaluate_watch(change, result["reference"])["status"] == "watch"


def test_correlated_electrical_features_cannot_confirm_deterioration():
    rows = [day(n) for n in range(14)]
    changed = [day(n, w=115, var=-36) for n in range(14, 17)]
    assert evaluate_watch(rows + changed)["status"] == "watch"
    for item in changed:
        item["stages"]["1"]["seconds"] = 51000
    result = evaluate_watch(rows + changed)
    assert result["status"] == "possible_issue"
    assert result["notifications_enabled"] is False
    assert result["power_delta_kwh"] + result["time_delta_kwh"] == pytest.approx(
        115 * 51000 / 3600000 - 0.9, abs=0.002
    )


def test_poor_coverage_or_maintenance_cannot_be_evidence():
    rows = [day(n) for n in range(14)]
    rows += [day(n, w=150) for n in range(14, 17)]
    rows[-1]["excluded"] = True
    rows[-2]["covered_s"] = 1000
    assert evaluate_watch(rows)["status"] == "learning"


def test_gradual_drift_uses_frozen_reference_and_can_recover():
    rows = [day(n) for n in range(14)]
    reference = evaluate_watch(rows)["reference"]
    for n in range(14, 25):
        rows.append(day(n, w=90 + (n - 13) * 1.1))
    result = evaluate_watch(rows[-17:], reference)
    assert result["status"] == "watch"
    assert result["metrics"][0]["typical"] == 90
    assert result["metrics"][0]["trend"] == "gradual"
    assert (
        evaluate_watch(rows + [day(n) for n in range(25, 30)], reference)["status"]
        == "normal"
    )


def test_sustained_new_cadence_recovers_without_crediting_outage():
    tracker = StageTracker(FRIDGE)
    for n in range(12):
        feed(tracker, reading(n))
    for n in range(12):
        feed(tracker, reading(600 + n * 6))
    assert tracker._cadence == pytest.approx(60)
    assert 500 < tracker.today["covered_s"] < 800


def test_maintenance_on_first_observation_across_midnight_excludes_both_days():
    tracker = StageTracker(FRIDGE)
    tracker.observe(reading(0), {}, "UTC", maintenance=True)
    tracker.observe(reading(8640), {}, "UTC", maintenance=True)
    feed(tracker, reading(8641))
    assert json.loads(tracker.days["2026-11-01"])["excluded"]
    assert tracker.today["excluded"]
    assert tracker.today["samples"] == 1


def test_sparse_secondary_readings_do_not_become_daily_features():
    tracker = StageTracker(FRIDGE)
    for n in range(36):
        feed(tracker, reading(n, age=0 if n < 6 else 30))
    feed(tracker, reading(8640))
    row = json.loads(tracker.days["2026-11-01"])["stages"]["1"]
    assert row["w"] == 90
    assert "pf" not in row and "var" not in row


def test_independent_evidence_must_repeat_on_the_same_days():
    rows = [day(n) for n in range(14)]
    rows += [day(14, w=115), day(15, w=115, seconds=51000), day(16, seconds=51000)]
    assert evaluate_watch(rows)["status"] == "watch"


def test_timed_delivery_includes_energy_between_volume_counter_increments():
    tracker = StageTracker(
        replace(FRIDGE, appliance_profile=ApplianceProfile.WELL_PUMP)
    )
    for n in range(24):
        feed(tracker, reading(n), {"volume_l": float(n // 18)})
    row = tracker.today["stages"]["1"]
    # The first block has no starting counter, the following three span 180 s.
    assert row["wh_per_l"] == pytest.approx(90 * 180 / 3600)


def test_changed_voltage_or_door_usage_holds_comparison():
    normal = [day(n, v=120, door_open=0.02) for n in range(14)]
    for v, door in ((111, 0.02), (120, 0.15), (120, None)):
        recent = [day(n, w=115, v=v, door_open=door) for n in range(14, 17)]
        assert evaluate_watch(normal + recent)["status"] == "learning"


def test_missing_latest_day_does_not_republish_old_watch():
    rows = [day(n) for n in range(14)]
    rows.extend(day(n, w=115) for n in range(14, 17))
    assert evaluate_watch(rows)["status"] == "watch"
    incomplete = day(17)
    incomplete["covered_s"] = 540
    assert evaluate_watch([*rows, incomplete])["status"] == "learning"


def test_stage_learns_electrical_separation_after_watts_only_start():
    tracker = StageTracker(FRIDGE)
    for n in range(18):
        if n < 12:
            feed(
                tracker,
                reading(n, 179.69, 290.87, 349.4, 2.845, 0.514, age=30 if n < 6 else 0),
            )
        else:
            feed(tracker, reading(n, 179.57, -0.27, 183.93, 1.497, 0.976))
    assert len(tracker.today["stages"]) == 2


def test_local_day_lengths_follow_dst_and_history_is_bounded():
    from custom_components.circuitsetup_energy_analyzer.models import RetentionMode

    tracker = StageTracker(replace(FRIDGE, retention_mode=RetentionMode.LIGHTWEIGHT))
    for n in range(21):
        tracker.observe(reading(n * 8640), {}, "America/New_York", maintenance=False)
        if n == 0:
            assert tracker.today["span_s"] == 25 * 3600
    assert len(tracker.days) == 18
    assert tracker.today["covered_s"] == 0


def test_late_secondary_channel_needs_its_own_independent_reference():
    rows = [day(n) for n in range(18)]
    for row in rows[:4]:
        del row["stages"]["1"]["var"]
    reference = evaluate_watch(rows[:14])["reference"]
    assert "var" not in reference["1"]["stats"]
    rows.extend(day(n, var=-40) for n in range(18, 21))
    assert evaluate_watch(rows[:20], reference)["status"] == "normal"
    result = evaluate_watch(rows, reference)
    assert result["status"] == "watch"
    assert result["metrics"][0]["typical"] == -16
    assert "var" not in reference["1"]["stats"]


def replacement_day(n, w=150):
    row = day(n, w=w)
    row["stages"]["2"] = row["stages"].pop("1")
    return row


@pytest.mark.parametrize("ramp", [[], [100, 110, 120]])
def test_larger_stage_departure_remains_a_watch_across_retention(ramp):
    rows = [day(n) for n in range(14)]
    rows.extend(day(n + 14, w=w) for n, w in enumerate(ramp))
    reference = evaluate_watch(rows)["reference"]
    for n in range(25):
        rows.append(replacement_day(len(rows)))
        result = evaluate_watch(rows[-18:], reference)
        reference = result["reference"]
        if n < 2:
            assert result["status"] == "learning"
        else:
            assert result["status"] == "watch"
            assert result["stage_change"]["previous_stage"] == "1"
            assert result["stage_change"]["new_stage"] == "2"
            assert result["stage_change"]["typical_w"] == 90
            assert result["stage_change"]["recent_w"] == 150
            assert result["notifications_enabled"] is False
            assert "2" not in reference
    rows.extend(day(n) for n in range(len(rows), len(rows) + 3))
    assert evaluate_watch(rows[-18:], reference)["status"] == "normal"


def test_early_coverage_gaps_delay_stage_replacement_across_restarts():
    rows = [day(n) for n in range(14)]
    reference = evaluate_watch(rows)["reference"]
    for n in range(14, 40):
        latest = replacement_day(n)
        if n in (15, 17):
            latest["covered_s"] = 1000
        rows.append(latest)
        result = evaluate_watch(rows[-18:], reference)
        reference = json.loads(json.dumps(result["reference"]))
        assert result["status"] == ("learning" if n < 20 else "watch")
        assert "2" not in reference


def test_brief_recovery_does_not_train_on_days_already_under_watch():
    rows = [day(n) for n in range(14)]
    reference = evaluate_watch(rows)["reference"]
    for n in range(14, 40):
        rows.append(day(n) if n == 36 else replacement_day(n))
        result = evaluate_watch(rows[-18:], reference)
        reference = result["reference"]
        if n in (35, 39):
            assert result["status"] == "watch"
        if 36 <= n < 39:
            assert "stage_change" not in result
        assert "2" not in reference


def test_additional_stage_and_unreliable_days_are_not_replacements():
    rows = [day(n) for n in range(14)]
    new = [replacement_day(n) for n in range(14, 17)]
    for n, row in enumerate(new):
        row["stages"].update(day(n)["stages"])
    assert evaluate_watch(rows + new)["status"] == "normal"
    new = [replacement_day(n) for n in range(14, 17)]
    new[1]["excluded"] = True
    assert evaluate_watch(rows + new)["status"] == "learning"
    assert (
        evaluate_watch(rows + [replacement_day(n, 0) for n in range(14, 17)])["status"]
        == "learning"
    )
