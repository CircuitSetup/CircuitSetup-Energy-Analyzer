"""Deterministic replay-fixture checks; no machine-dependent timing gates."""

from scripts.benchmark_appliance_watch import cadence_case, daily_rows, monthly_controls


def test_replay_downsampling_keeps_ground_truth_but_loses_short_visits():
    fine = cadence_case(1200, 1)
    coarse = cadence_case(1200, 30)
    assert fine["input_samples"] == 1200
    assert coarse["input_samples"] == 40
    assert fine["sample_hold_energy_error_pct"] == 0
    assert fine["stage_visits"] > coarse["stage_visits"]
    assert fine["recognized_stage_seconds"] > coarse["recognized_stage_seconds"]


def test_monthly_controls_are_quiet_and_gradually_drifting():
    controls = monthly_controls(45)
    assert controls["quiet"]["status"] == "normal"
    assert controls["quiet"]["first_signal_day"] is None
    assert controls["gradual_drift"]["status"] == "watch"
    assert 21 < controls["gradual_drift"]["first_signal_day"] <= 45


def test_retained_fixture_days_have_independent_mutable_stage_rows():
    days = daily_rows(180, drift=False)
    days[0]["stages"]["1"]["w"] = -1
    assert days[1]["stages"]["1"]["w"] > 0
    assert len({day["date"] for day in days}) == 180
