from datetime import UTC, date, datetime, timedelta

import pytest

from custom_components.circuitsetup_energy_analyzer.usage import (
    DEFAULT_DAILY_USAGE_SPIKE_RATIO,
    DEFAULT_USAGE_WINDOW_DAYS,
    EnergyUsageSettings,
    derive_cumulative_energy_from_power,
    record_energy_usage,
)


def test_derived_counter_preserves_low_power_between_reports() -> None:
    history = {}
    start = datetime(2026, 6, 3, tzinfo=UTC)
    for second in range(61):
        energy = derive_cumulative_energy_from_power(
            history, timestamp=start + timedelta(seconds=second), power_w=1.0
        )
    assert energy == pytest.approx(1 / 60_000)


def test_daily_usage_retains_sub_wh_updates() -> None:
    history = {}
    for index in range(11):
        result = record_energy_usage(
            history,
            circuit_id="fridge",
            timestamp=datetime(2026, 6, 3, 12, index, tzinfo=UTC),
            energy_kwh=100 + index * 0.0004,
            settings=EnergyUsageSettings(),
        )
    assert result.daily_usage_kwh == 0.004


def test_record_energy_usage_flags_day_above_window_share() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-03T00:00:00+00:00",
        "days": [
            {
                "date": "2026-05-27",
                "usage_kwh": 6.0,
                "complete": True,
                "expected_context": True,
            },
            {"date": "2026-05-28", "usage_kwh": 7.0, "complete": True},
            {"date": "2026-05-29", "usage_kwh": 8.0, "complete": True},
            {"date": "2026-05-30", "usage_kwh": 7.0, "complete": True},
            {"date": "2026-05-31", "usage_kwh": 6.0, "complete": True},
            {"date": "2026-06-01", "usage_kwh": 8.0, "complete": True},
            {"date": "2026-06-02", "usage_kwh": 8.0, "complete": True},
        ],
    }

    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 3, 18, 0, tzinfo=UTC),
        energy_kwh=112.6,
        settings=EnergyUsageSettings(),
    )

    assert DEFAULT_USAGE_WINDOW_DAYS == 7
    assert DEFAULT_DAILY_USAGE_SPIKE_RATIO == 0.25
    assert result.daily_usage_kwh == 12.6
    assert result.baseline_total_kwh == 50.0
    assert result.spike is not None
    assert result.spike.threshold_kwh == 12.5
    assert result.spike.daily_usage_share == 0.252
    assert result.spike.features == {
        "daily_usage_kwh": 12.6,
        "baseline_total_kwh": 50.0,
        "baseline_window_days": 7.0,
        "baseline_day_count": 7.0,
        "threshold_kwh": 12.5,
        "threshold_ratio": 0.25,
        "daily_usage_share": 0.252,
    }
    assert history["days"][0]["expected_context"] is True


def test_record_energy_usage_waits_for_full_baseline_window() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-03T00:00:00+00:00",
        "days": [
            {"date": "2026-06-01", "usage_kwh": 8.0, "complete": True},
            {"date": "2026-06-02", "usage_kwh": 8.0, "complete": True},
        ],
    }

    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 3, 18, 0, tzinfo=UTC),
        energy_kwh=112.6,
        settings=EnergyUsageSettings(),
    )

    assert result.baseline_total_kwh == 16.0
    assert result.spike is None


def test_record_energy_usage_ignores_incomplete_baseline_days() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-03T00:00:00+00:00",
        "days": [
            {"date": "2026-05-31", "usage_kwh": 8.0, "complete": True},
            {"date": "2026-06-01", "usage_kwh": 0.1},
            {"date": "2026-06-02", "usage_kwh": 0.1, "complete": False},
        ],
    }

    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 3, 18, 0, tzinfo=UTC),
        energy_kwh=110.0,
        settings=EnergyUsageSettings(window_days=2),
    )

    assert result.daily_usage_kwh == 10.0
    assert result.baseline_total_kwh == 8.0
    assert result.baseline_day_count == 1
    assert result.tracking_status == "learning"
    assert result.spike is None


def test_record_energy_usage_excludes_maintenance_days_from_baselines() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-07-08T00:00:00+00:00",
        "days": [
            {
                "date": f"2026-07-{day:02d}",
                "usage_kwh": float(day),
                "complete": True,
            }
            for day in range(1, 8)
        ],
    }
    settings = EnergyUsageSettings()

    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 8, 12, 0, tzinfo=UTC),
        energy_kwh=109.0,
        settings=settings,
        baseline_eligible=False,
    )
    history["days"][-1]["complete"] = True
    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 9, 12, 0, tzinfo=UTC),
        energy_kwh=110.0,
        settings=settings,
    )

    assert history["days"][-2]["baseline_eligible"] is False
    assert result.baseline_day_count == 7
    assert result.baseline_total_kwh == 28.0
    assert result.average_kwh_per_day == 4.0


def test_record_energy_usage_excludes_prior_maintenance_date_before_baseline() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-07-27T23:50:00+00:00",
        "coverage_date": "2026-07-27",
        "coverage_first_sample_at": "2026-07-27T00:05:00+00:00",
        "coverage_last_sample_at": "2026-07-27T23:50:00+00:00",
        "days": [{"date": "2026-07-27", "usage_kwh": 8.0}],
    }

    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 28, 0, 5, tzinfo=UTC),
        energy_kwh=101.0,
        settings=EnergyUsageSettings(),
        baseline_eligible=False,
        ineligible_dates={date(2026, 7, 27), date(2026, 7, 28)},
    )

    assert history["days"][0] == {
        "date": "2026-07-27",
        "usage_kwh": pytest.approx(8 + 2 / 3),
        "complete": True,
        "baseline_eligible": False,
    }
    assert result.baseline_day_count == 0
    assert result.baseline_total_kwh == 0.0


def test_energy_usage_average_uses_latest_seven_completed_days() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-07-21T23:55:00+00:00",
        "days": [
            {"date": f"2026-07-{day:02d}", "usage_kwh": float(day), "complete": True}
            for day in range(11, 21)
        ]
        + [{"date": "2026-07-21", "usage_kwh": 99.0}],
    }

    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 21, 23, 56, tzinfo=UTC),
        energy_kwh=100.0,
        settings=EnergyUsageSettings(),
    )

    assert result is not None
    assert result.average_kwh_per_day == 17.0


def test_record_energy_usage_marks_first_sample_waiting_for_delta() -> None:
    result = record_energy_usage(
        {},
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 5, 12, 0, tzinfo=UTC),
        energy_kwh=108.4,
        settings=EnergyUsageSettings(),
    )

    assert result is not None
    assert result.daily_usage_kwh == 0.0
    assert result.tracking_status == "waiting_for_delta"
    assert result.status_reason == "first_cumulative_sample"
    assert result.learning_complete is False


def test_record_energy_usage_uses_ha_local_date_for_daily_bucket() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-01T02:30:00+00:00",
        "days": [
            {"date": "2026-05-24", "usage_kwh": 6.0},
            {"date": "2026-05-25", "usage_kwh": 6.5},
            {"date": "2026-05-26", "usage_kwh": 7.0},
            {"date": "2026-05-27", "usage_kwh": 7.5},
            {"date": "2026-05-28", "usage_kwh": 8.0},
            {"date": "2026-05-29", "usage_kwh": 8.5},
            {"date": "2026-05-30", "usage_kwh": 9.0},
        ],
    }

    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 1, 3, 30, tzinfo=UTC),
        energy_kwh=104.25,
        settings=EnergyUsageSettings(),
        time_zone="America/New_York",
    )

    assert result is not None
    assert result.date == "2026-05-31"
    assert result.daily_usage_kwh == 4.25
    assert history["days"][-1] == {"date": "2026-05-31", "usage_kwh": 4.25}


def test_record_energy_usage_keeps_waiting_until_positive_delta() -> None:
    history = {}

    record_energy_usage(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 5, 12, 0, tzinfo=UTC),
        energy_kwh=108.4,
        settings=EnergyUsageSettings(),
    )
    result = record_energy_usage(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 5, 18, 0, tzinfo=UTC),
        energy_kwh=108.4,
        settings=EnergyUsageSettings(),
    )

    assert result is not None
    assert result.daily_usage_kwh == 0.0
    assert result.tracking_status == "waiting_for_delta"
    assert result.status_reason == "no_positive_delta_observed"
    assert result.learning_complete is False
    assert history["days"] == []


def test_record_energy_usage_distinguishes_true_zero_after_tracking() -> None:
    history = {
        "last_energy_kwh": 108.4,
        "last_sample_at": "2026-06-05T08:00:00+00:00",
        "days": [
            {"date": "2026-05-29", "usage_kwh": 7.1, "complete": True},
            {"date": "2026-05-30", "usage_kwh": 6.9, "complete": True},
            {"date": "2026-05-31", "usage_kwh": 7.4, "complete": True},
            {"date": "2026-06-01", "usage_kwh": 8.0, "complete": True},
            {"date": "2026-06-02", "usage_kwh": 7.8, "complete": True},
            {"date": "2026-06-03", "usage_kwh": 8.3, "complete": True},
            {"date": "2026-06-04", "usage_kwh": 7.5, "complete": True},
        ],
    }

    result = record_energy_usage(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 5, 12, 0, tzinfo=UTC),
        energy_kwh=108.4,
        settings=EnergyUsageSettings(),
    )

    assert result is not None
    assert result.daily_usage_kwh == 0.0
    assert result.baseline_day_count == 7
    assert result.tracking_status == "tracking"
    assert result.status_reason == "no_delta_today"


def test_record_energy_usage_ignores_meter_reset_delta() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-03T12:00:00+00:00",
        "days": [{"date": "2026-06-02", "usage_kwh": 8.0}],
    }

    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 3, 18, 0, tzinfo=UTC),
        energy_kwh=2.0,
        settings=EnergyUsageSettings(),
    )

    assert result.daily_usage_kwh == 0.0
    assert history["last_energy_kwh"] == 2.0
    assert history["days"] == [{"date": "2026-06-02", "usage_kwh": 8.0}]


def test_record_energy_usage_marks_only_bracketed_local_day_complete() -> None:
    history: dict[str, object] = {}
    settings = EnergyUsageSettings()
    energy = 100.0
    start = datetime(2026, 7, 7, 0, 5, tzinfo=UTC)
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=start,
        energy_kwh=energy,
        settings=settings,
        time_zone="UTC",
    )
    energy += 8.0
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=start.replace(hour=23, minute=55),
        energy_kwh=energy,
        settings=settings,
        time_zone="UTC",
    )
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=start + timedelta(days=1),
        energy_kwh=energy,
        settings=settings,
        time_zone="UTC",
    )

    assert history["days"] == [
        {"date": "2026-07-07", "usage_kwh": 8.0, "complete": True}
    ]


def test_cross_midnight_meter_delta_is_split_by_elapsed_time() -> None:
    history: dict[str, object] = {}
    settings = EnergyUsageSettings()
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 15, 3, 30, tzinfo=UTC),
        energy_kwh=100.0,
        settings=settings,
        time_zone="America/New_York",
    )
    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 15, 4, 30, tzinfo=UTC),
        energy_kwh=101.0,
        settings=settings,
        time_zone="America/New_York",
    )

    assert result.daily_usage_kwh == 0.5
    assert history["days"] == [
        {"date": "2026-07-14", "usage_kwh": 0.5},
        {"date": "2026-07-15", "usage_kwh": 0.5},
    ]


def test_bracketed_midnight_includes_split_delta_in_completed_baseline() -> None:
    history: dict[str, object] = {}
    settings = EnergyUsageSettings(window_days=1)
    for timestamp, energy in (
        (datetime(2026, 7, 7, 0, 0, tzinfo=UTC), 100.0),
        (datetime(2026, 7, 7, 23, 55, tzinfo=UTC), 123.916667),
        (datetime(2026, 7, 8, 0, 5, tzinfo=UTC), 124.083334),
    ):
        result = record_energy_usage(
            history,
            circuit_id="fridge",
            timestamp=timestamp,
            energy_kwh=energy,
            settings=settings,
            time_zone="UTC",
        )

    assert result.baseline_total_kwh == 24.0
    assert history["days"][0] == {
        "date": "2026-07-07",
        "usage_kwh": pytest.approx(24.0000005, abs=1e-10),
        "complete": True,
    }


def test_cross_midnight_split_uses_actual_duration_through_dst_fallback() -> None:
    history: dict[str, object] = {}
    settings = EnergyUsageSettings()
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 11, 1, 3, 30, tzinfo=UTC),
        energy_kwh=100.0,
        settings=settings,
        time_zone="America/New_York",
    )
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 11, 1, 8, 30, tzinfo=UTC),
        energy_kwh=105.0,
        settings=settings,
        time_zone="America/New_York",
    )

    assert [(day["date"], day["usage_kwh"]) for day in history["days"]] == [
        ("2026-10-31", 0.5),
        ("2026-11-01", 4.5),
    ]
    assert all(day["complete"] is False for day in history["days"])


def test_cross_midnight_meter_reset_adds_no_usage() -> None:
    history = {}
    settings = EnergyUsageSettings()
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 14, 23, 30, tzinfo=UTC),
        energy_kwh=100.0,
        settings=settings,
        time_zone="UTC",
    )
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 15, 0, 30, tzinfo=UTC),
        energy_kwh=1.0,
        settings=settings,
        time_zone="UTC",
    )

    assert history["days"] == []


def test_wide_cross_midnight_gap_is_not_complete() -> None:
    history: dict[str, object] = {}
    settings = EnergyUsageSettings()
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 14, 23, tzinfo=UTC),
        energy_kwh=100.0,
        settings=settings,
        time_zone="UTC",
    )
    record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 15, 3, tzinfo=UTC),
        energy_kwh=104.0,
        settings=settings,
        time_zone="UTC",
    )

    assert [(day["usage_kwh"], day["complete"]) for day in history["days"]] == [
        (1.0, False),
        (3.0, False),
    ]


def test_derived_upgrade_relearns_without_changing_retained_daily_totals() -> None:
    history = {
        "energy_source": "derived_from_power",
        "last_energy_kwh": 10.0,
        "last_sample_at": "2026-06-03T11:00:00+00:00",
        "days": [
            {"date": "2026-06-02", "usage_kwh": 0.5, "complete": True},
            {"date": "2026-06-03", "usage_kwh": 1.0},
        ],
    }
    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 3, 12, tzinfo=UTC),
        energy_kwh=11.0,
        settings=EnergyUsageSettings(window_days=1),
    )
    assert result.daily_usage_kwh == 2.0
    assert result.baseline_day_count == 0
    assert result.spike is None
    assert history["days"][0] == {
        "date": "2026-06-02",
        "usage_kwh": 0.5,
        "complete": True,
    }
    # A persisted restart must retain the original boundary and learn new days.
    import json

    history = json.loads(json.dumps(history))
    history["days"].append({"date": "2026-06-04", "usage_kwh": 2.5, "complete": True})
    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 5, 12, tzinfo=UTC),
        energy_kwh=11.0,
        settings=EnergyUsageSettings(window_days=1),
    )
    assert result.baseline_day_count == 1
    assert result.baseline_total_kwh == 2.5
    assert result.average_kwh_per_day == 2.5


def test_energy_source_change_starts_new_comparable_period() -> None:
    history = {
        "energy_source": "native",
        "energy_measurement_version": "derived_from_power:2",
        "last_energy_kwh": 10.0,
        "last_sample_at": "2026-06-03T11:00:00+00:00",
        "days": [{"date": "2026-06-02", "usage_kwh": 0.5, "complete": True}],
    }
    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 3, 12, tzinfo=UTC),
        energy_kwh=10.1,
        settings=EnergyUsageSettings(window_days=1),
    )
    assert result.baseline_day_count == 0


def test_energy_comparability_reset_preserves_observed_learning_maturity() -> None:
    history = {
        "energy_source": "derived_from_power",
        "last_energy_kwh": 10.0,
        "last_sample_at": "2026-06-11T11:00:00+00:00",
        "days": [
            {"date": f"2026-06-{day:02d}", "usage_kwh": 0.5, "complete": True}
            for day in range(4, 11)
        ],
    }
    result = record_energy_usage(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 11, 12, tzinfo=UTC),
        energy_kwh=10.0,
        settings=EnergyUsageSettings(),
    )
    assert result.baseline_day_count == 0
    assert result.spike is None
    assert result.learning_complete is True

def test_bracketed_zero_usage_day_counts_in_baseline_after_positive_delta() -> None:
    history = {}
    start = datetime(2026, 7, 7, 0, 5, tzinfo=UTC)
    for offset, energy in (
        (timedelta(), 100.0),
        (timedelta(hours=23, minutes=50), 104.0),
        (timedelta(days=1), 104.0),
        (timedelta(days=1, hours=23, minutes=50), 104.0),
        (timedelta(days=2), 104.0),
    ):
        result = record_energy_usage(
            history,
            circuit_id="fridge",
            timestamp=start + offset,
            energy_kwh=energy,
            settings=EnergyUsageSettings(),
        )

    assert result.baseline_day_count == 2
    assert result.average_kwh_per_day == 2.0


def test_bracketed_day_with_meter_reset_is_not_a_zero_usage_baseline() -> None:
    history = {}
    start = datetime(2026, 7, 7, 0, 5, tzinfo=UTC)
    for offset, energy in (
        (timedelta(), 100.0),
        (timedelta(hours=23, minutes=50), 104.0),
        (timedelta(days=1), 104.0),
        (timedelta(days=1, hours=12), 2.0),
        (timedelta(days=1, hours=23, minutes=50), 2.0),
        (timedelta(days=2), 2.0),
    ):
        result = record_energy_usage(
            history,
            circuit_id="fridge",
            timestamp=start + offset,
            energy_kwh=energy,
            settings=EnergyUsageSettings(),
        )

    assert result.baseline_day_count == 1
    assert result.average_kwh_per_day == 4.0
