"""Reference-state interval extraction behavior."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.circuitsetup_energy_analyzer.nilm_interval_evidence import (
    NilmPowerSample,
    NilmReferenceExtractionSettings,
    ReferenceActivityState,
    calculate_reference_power_metrics,
    extract_reference_intervals,
    normalize_reference_samples,
)

BASE = datetime(2026, 1, 1, tzinfo=UTC)
SETTINGS = NilmReferenceExtractionSettings(
    on_threshold=10,
    off_threshold=5,
    on_dwell_seconds=20,
    off_dwell_seconds=20,
    minimum_interval_seconds=10,
    merge_gap_seconds=15,
    maximum_unknown_gap_seconds=15,
    maximum_power_gap_seconds=None,
)


def rows(*values: tuple[int, object]):
    return [(BASE + timedelta(seconds=second), value) for second, value in values]


def test_normalization_is_deterministic_and_malformed_values_are_unknown() -> None:
    samples = normalize_reference_samples(
        rows((20, "on"), (0, "bad"), (20, "off"), (10, float("nan")))
    )
    assert [(sample.timestamp, sample.state) for sample in samples] == [
        (BASE, ReferenceActivityState.UNKNOWN),
        (BASE + timedelta(seconds=10), ReferenceActivityState.UNKNOWN),
        (BASE + timedelta(seconds=20), ReferenceActivityState.INACTIVE),
    ]


def test_numeric_hysteresis_and_elapsed_dwell_backdate_start_and_stop() -> None:
    result = extract_reference_intervals(
        rows((0, 0), (10, 11), (20, 8), (30, 11), (50, 11), (60, 8), (70, 4), (90, 4)),
        start=BASE,
        end=BASE + timedelta(seconds=100),
        settings=SETTINGS,
    )
    assert len(result.intervals) == 1
    interval = result.intervals[0]
    assert interval.start == BASE + timedelta(seconds=26.666667)
    assert interval.end == BASE + timedelta(seconds=67.5)


def test_numeric_crossings_interpolate_and_report_bounded_uncertainty() -> None:
    settings = replace(SETTINGS, on_dwell_seconds=0, off_dwell_seconds=0)
    result = extract_reference_intervals(
        rows((0, 0), (10, 20), (15, 20), (25, 0), (35, 0)),
        start=BASE,
        end=BASE + timedelta(seconds=40),
        settings=settings,
    )
    interval = result.intervals[0]
    assert interval.start == BASE + timedelta(seconds=5)
    assert interval.end == BASE + timedelta(seconds=22.5)
    assert interval.start_boundary_uncertainty_seconds == 5
    assert interval.end_boundary_uncertainty_seconds == 5


def test_unknown_gap_bridges_only_when_bounded_and_reduces_confidence() -> None:
    bridged = extract_reference_intervals(
        rows(
            (0, "on"), (20, "on"), (30, "unknown"), (40, "on"), (60, "off"), (80, "off")
        ),
        start=BASE,
        end=BASE + timedelta(seconds=90),
        settings=replace(SETTINGS, merge_gap_seconds=30),
    )
    split = extract_reference_intervals(
        rows(
            (0, "on"),
            (20, "on"),
            (30, "unknown"),
            (60, "on"),
            (80, "on"),
            (90, "off"),
            (110, "off"),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=120),
        settings=SETTINGS,
    )
    assert len(bridged.intervals) == 1
    assert bridged.intervals[0].unknown_duration_seconds == 10
    assert bridged.intervals[0].evidence_confidence < 1
    assert len(split.intervals) == 2


def test_request_edges_are_censored_and_short_inactive_gap_merges() -> None:
    result = extract_reference_intervals(
        rows(
            (0, "on"),
            (20, "on"),
            (30, "off"),
            (50, "off"),
            (60, "on"),
            (80, "on"),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=90),
        settings=replace(SETTINGS, merge_gap_seconds=30),
    )
    assert len(result.intervals) == 1
    interval = result.intervals[0]
    assert interval.left_censored is True
    assert interval.right_censored is True
    assert interval.merged_gap_count == 1


def test_long_inactive_and_short_duration_are_not_silently_kept() -> None:
    result = extract_reference_intervals(
        rows((0, "on"), (20, "on"), (30, "off"), (60, "off"), (80, "on"), (100, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=110),
        settings=SETTINGS,
    )
    assert len(result.intervals) == 2
    assert result.diagnostics.discarded_minimum_duration == 0


def test_binary_dwell_unknown_start_and_minimum_duration_diagnostics() -> None:
    binary = extract_reference_intervals(
        rows(
            (0, "off"),
            (10, "on"),
            (20, "off"),
            (30, "on"),
            (50, "on"),
            (60, "off"),
            (80, "off"),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=90),
        settings=SETTINGS,
    )
    unknown = extract_reference_intervals(
        rows((0, "unknown"), (20, "unknown")),
        start=BASE,
        end=BASE + timedelta(seconds=30),
        settings=SETTINGS,
    )
    discarded = extract_reference_intervals(
        rows((0, "on"), (20, "on"), (30, "off"), (50, "off")),
        start=BASE,
        end=BASE + timedelta(seconds=60),
        settings=replace(SETTINGS, minimum_interval_seconds=40),
    )
    assert [(item.start, item.end) for item in binary.intervals] == [
        (BASE + timedelta(seconds=30), BASE + timedelta(seconds=60))
    ]
    assert unknown.intervals == ()
    assert discarded.intervals == ()
    assert discarded.diagnostics.discarded_minimum_duration == 1


@pytest.mark.parametrize(
    "changes",
    (
        {"on_threshold": -1, "off_threshold": -1},
        {"off_threshold": -1},
        {"on_dwell_seconds": 86_401},
        {"maximum_unknown_gap_seconds": 86_401},
    ),
)
def test_settings_reject_negative_thresholds_and_unbounded_durations(changes) -> None:
    with pytest.raises(ValueError):
        replace(SETTINGS, **changes)


def test_diagnostics_report_candidate_imported_and_low_coverage_counts() -> None:
    result = extract_reference_intervals(
        rows(
            (0, "on"),
            (20, "on"),
            (30, "unknown"),
            (40, "on"),
            (60, "off"),
            (80, "off"),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=90),
        settings=SETTINGS,
    )
    assert result.diagnostics.candidate_interval_count == 1
    assert result.diagnostics.imported_interval_count == 1
    assert result.diagnostics.discarded_short_interval_count == 0
    assert result.diagnostics.bridged_unknown_gap_count == 1
    assert result.diagnostics.merged_short_gap_count == 0
    assert result.diagnostics.low_coverage_interval_count == 1


def test_binary_state_persists_between_rows_and_prestart_is_censored() -> None:
    persisted = extract_reference_intervals(
        rows((10, "on"), (40, "off")),
        start=BASE,
        end=BASE + timedelta(seconds=50),
        settings=SETTINGS,
    )
    prestart = extract_reference_intervals(
        rows((-10, "on"), (30, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=40),
        settings=SETTINGS,
    )
    assert [(item.start, item.end) for item in persisted.intervals] == [
        (BASE + timedelta(seconds=10), BASE + timedelta(seconds=50))
    ]
    assert prestart.intervals[0].left_censored is True


@pytest.mark.parametrize("dwell_seconds", (0, 60))
def test_alternating_binary_history_keeps_each_active_run(dwell_seconds: int) -> None:
    result = extract_reference_intervals(
        rows(
            (0, "off"),
            (600, "on"),
            (900, "off"),
            (1500, "on"),
            (1800, "off"),
            (2400, "on"),
            (2700, "off"),
        ),
        start=BASE,
        end=BASE + timedelta(hours=1),
        settings=NilmReferenceExtractionSettings(
            on_threshold=None,
            off_threshold=None,
            on_dwell_seconds=dwell_seconds,
            off_dwell_seconds=dwell_seconds,
        ),
    )

    assert [(item.start, item.end) for item in result.intervals] == [
        (BASE + timedelta(minutes=10), BASE + timedelta(minutes=15)),
        (BASE + timedelta(minutes=25), BASE + timedelta(minutes=30)),
        (BASE + timedelta(minutes=40), BASE + timedelta(minutes=45)),
    ]
    assert result.diagnostics.candidate_interval_count == 3
    assert result.diagnostics.imported_interval_count == 3
    assert result.diagnostics.merged_inactive_gap_count == 0


def test_on_at_request_end_does_not_create_an_empty_interval() -> None:
    result = extract_reference_intervals(
        rows((0, "off"), (10, "on"), (20, "off"), (30, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=30),
        settings=NilmReferenceExtractionSettings(on_threshold=None, off_threshold=None),
    )

    assert [(item.start, item.end) for item in result.intervals] == [
        (BASE + timedelta(seconds=10), BASE + timedelta(seconds=20))
    ]
    assert result.diagnostics.candidate_interval_count == 1
    assert result.diagnostics.imported_interval_count == 1


def power_sample(
    seconds: int, value: float | None, unit: str = "W", quality: str = "valid"
) -> NilmPowerSample:
    return NilmPowerSample(
        BASE + timedelta(seconds=seconds), value, "sensor.reference", quality, unit
    )


@pytest.mark.parametrize("horizon", (45, 100))
def test_trailing_unknown_has_no_observed_right_boundary(horizon: int) -> None:
    result = extract_reference_intervals(
        rows((0, "off"), (10, "on"), (35, "on"), (40, "unavailable")),
        start=BASE,
        end=BASE + timedelta(seconds=horizon),
        settings=SETTINGS,
    )
    (interval,) = result.intervals
    assert interval.end == BASE + timedelta(seconds=40)
    assert interval.right_censored
    assert result.diagnostics.bridged_unknown_gap_count == 0


def test_persistent_pre_window_binary_state_covers_an_unchanged_window() -> None:
    result = extract_reference_intervals(
        rows((-90, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=60),
        settings=SETTINGS,
    )
    (interval,) = result.intervals
    assert (interval.start, interval.end) == (BASE, BASE + timedelta(seconds=60))
    assert interval.left_censored and interval.right_censored


def test_reference_crossing_cannot_backdate_before_requested_window() -> None:
    result = extract_reference_intervals(
        rows((-30, 0), (10, 20), (40, 20)),
        start=BASE,
        end=BASE + timedelta(seconds=50),
        settings=SETTINGS,
    )
    (interval,) = result.intervals
    assert interval.start == BASE
    assert interval.left_censored


def test_unknown_split_keeps_each_runs_coverage_and_flags_independent() -> None:
    result = extract_reference_intervals(
        rows(
            (0, "on"),
            (10, "unknown"),
            (15, "on"),
            (30, "unknown"),
            (65, "on"),
            (90, "off"),
            (120, "off"),
            (150, "on"),
            (180, "off"),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=210),
        settings=SETTINGS,
    )
    first, resumed, later = result.intervals
    assert first.unknown_duration_seconds == 5
    assert first.right_censored
    assert resumed.unknown_duration_seconds == 0
    assert resumed.left_censored
    assert later.state_coverage == later.evidence_confidence == 1
    assert later.quality_flags == ()


def test_newly_confirmed_on_keeps_hysteresis_deadband_active() -> None:
    result = extract_reference_intervals(
        rows((0, 0), (10, 12), (40, 7), (80, 7), (120, 0)),
        start=BASE,
        end=BASE + timedelta(seconds=160),
        settings=SETTINGS,
    )
    (interval,) = result.intervals
    assert interval.end == BASE + timedelta(seconds=91.428571)


def test_default_zero_watt_threshold_excludes_idle_history() -> None:
    result = extract_reference_intervals(
        rows((0, 0), (300, 0), (600, 90), (900, 0)),
        start=BASE,
        end=BASE + timedelta(seconds=1200),
        settings=NilmReferenceExtractionSettings(on_threshold=0, off_threshold=0),
    )
    assert [(i.start, i.end) for i in result.intervals] == [
        (BASE + timedelta(seconds=600), BASE + timedelta(seconds=900))
    ]


def test_reference_power_metrics_normalize_compatible_units() -> None:
    metrics = calculate_reference_power_metrics(
        (
            power_sample(0, 1, "kW"),
            power_sample(30, 1_000_000, "mW"),
            power_sample(60, 0.001, "MW"),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=60),
    )

    assert metrics.average_power_w == 1000
    assert metrics.median_power_w == 1000
    assert metrics.measured_energy_kwh == pytest.approx(1 / 60)
    assert metrics.energy_complete is True


def test_reference_power_integrates_only_the_requested_part_of_a_ramp() -> None:
    samples = (power_sample(0, 0), power_sample(20, 200))
    metrics = calculate_reference_power_metrics(
        samples,
        start=BASE + timedelta(seconds=4),
        end=BASE + timedelta(seconds=10),
        maximum_power_gap_seconds=20,
    )
    assert metrics.average_power_w == 70
    assert metrics.covered_duration_seconds == 6
    assert metrics.measured_energy_kwh == pytest.approx(420 / 3_600_000)
    sparse = calculate_reference_power_metrics(
        samples,
        start=BASE + timedelta(seconds=4),
        end=BASE + timedelta(seconds=10),
        maximum_power_gap_seconds=10,
    )
    assert sparse.partial_energy_kwh is None


def test_reference_power_metrics_preserve_missing_and_invalid_samples() -> None:
    metrics = calculate_reference_power_metrics(
        (
            power_sample(0, 100),
            power_sample(10, None, quality="unavailable"),
            power_sample(20, 100, "V"),
            power_sample(30, float("nan")),
            power_sample(60, 100),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=60),
    )

    assert metrics.valid_sample_count == 2
    assert metrics.invalid_sample_count == 3
    assert metrics.partial_energy_kwh is None
    assert metrics.measured_energy_kwh is None
    assert "invalid_power_samples" in metrics.quality_flags


def test_reference_power_metrics_does_not_integrate_long_gaps() -> None:
    metrics = calculate_reference_power_metrics(
        (
            power_sample(0, 100),
            power_sample(10, 100),
            power_sample(120, 100),
            power_sample(130, 100),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=130),
        maximum_power_gap_seconds=30,
    )

    assert metrics.covered_duration_seconds == 20
    assert metrics.power_coverage == pytest.approx(20 / 130)
    assert metrics.longest_power_gap_seconds == 110
    assert metrics.partial_energy_kwh == pytest.approx(2000 / 3_600_000)
    assert metrics.measured_energy_kwh is None


def test_reference_power_confidence_penalizes_the_longest_uncovered_gap() -> None:
    fragmented = calculate_reference_power_metrics(
        (
            power_sample(0, 100),
            power_sample(25, 100),
            power_sample(55, 100),
            power_sample(80, 100),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=100),
        maximum_power_gap_seconds=25,
    )
    trailing_gap = calculate_reference_power_metrics(
        (power_sample(0, 100), power_sample(25, 100), power_sample(50, 100)),
        start=BASE,
        end=BASE + timedelta(seconds=100),
        maximum_power_gap_seconds=25,
    )

    assert fragmented.power_coverage == trailing_gap.power_coverage == 0.5
    assert fragmented.longest_power_gap_seconds == 30
    assert trailing_gap.longest_power_gap_seconds == 50
    assert fragmented.power_confidence > trailing_gap.power_confidence


def test_reference_power_metrics_distinguish_partial_from_complete_energy() -> None:
    complete = calculate_reference_power_metrics(
        (power_sample(0, 100), power_sample(50, 100), power_sample(100, 100)),
        start=BASE,
        end=BASE + timedelta(seconds=100),
    )
    partial = calculate_reference_power_metrics(
        (
            power_sample(0, 100),
            power_sample(25, 100),
            power_sample(50, None, quality="unknown"),
            power_sample(75, 100),
            power_sample(100, 100),
        ),
        start=BASE,
        end=BASE + timedelta(seconds=100),
    )

    assert complete.partial_energy_kwh == pytest.approx(10_000 / 3_600_000)
    assert complete.measured_energy_kwh == complete.partial_energy_kwh
    assert partial.partial_energy_kwh == pytest.approx(5000 / 3_600_000)
    assert partial.measured_energy_kwh is None
    assert partial.energy_complete is False


def test_reference_power_metrics_use_time_weighted_statistics_for_irregular_samples(
) -> None:
    metrics = calculate_reference_power_metrics(
        (power_sample(0, 0), power_sample(10, 100), power_sample(100, 100)),
        start=BASE,
        end=BASE + timedelta(seconds=100),
    )

    assert metrics.average_power_w == 95
    assert metrics.median_power_w == 100


def test_reference_power_metrics_account_for_negative_power_quality() -> None:
    clipped = calculate_reference_power_metrics(
        (power_sample(0, -1), power_sample(10, 10)),
        start=BASE,
        end=BASE + timedelta(seconds=10),
    )
    material = calculate_reference_power_metrics(
        (power_sample(0, -5), power_sample(10, 10)),
        start=BASE,
        end=BASE + timedelta(seconds=10),
    )

    assert clipped.clipped_negative_sample_count == 1
    assert "negative_power_clipped" in clipped.quality_flags
    assert material.energy_complete is False
    assert "material_negative_power" in material.quality_flags


def test_unknown_resets_pending_dwell_and_unknown_splits_never_merge() -> None:
    pending = extract_reference_intervals(
        rows((0, "off"), (10, "on"), (20, "unknown"), (30, "on"), (40, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=49),
        settings=SETTINGS,
    )
    split = extract_reference_intervals(
        rows(
            (0, "on"), (20, "on"), (30, "unknown"), (60, "on"), (80, "on"), (100, "off")
        ),
        start=BASE,
        end=BASE + timedelta(seconds=110),
        settings=replace(SETTINGS, merge_gap_seconds=100),
    )
    assert pending.intervals == ()
    assert len(split.intervals) == 2


def test_request_end_confirms_persisted_binary_on_and_off_candidates() -> None:
    on_pending = extract_reference_intervals(
        rows((0, "off"), (10, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=50),
        settings=SETTINGS,
    )
    off_pending = extract_reference_intervals(
        rows((0, "on"), (20, "on"), (30, "off")),
        start=BASE,
        end=BASE + timedelta(seconds=60),
        settings=SETTINGS,
    )
    assert [
        (item.start, item.end, item.right_censored) for item in on_pending.intervals
    ] == [(BASE + timedelta(seconds=10), BASE + timedelta(seconds=50), True)]
    assert [
        (item.start, item.end, item.right_censored) for item in off_pending.intervals
    ] == [(BASE, BASE + timedelta(seconds=30), False)]


def test_on_confirmation_hands_current_off_to_its_own_dwell() -> None:
    short = extract_reference_intervals(
        rows((10, "on"), (40, "off")),
        start=BASE,
        end=BASE + timedelta(seconds=50),
        settings=SETTINGS,
    )
    held = extract_reference_intervals(
        rows((10, "on"), (40, "off")),
        start=BASE,
        end=BASE + timedelta(seconds=60),
        settings=SETTINGS,
    )
    assert short.intervals[0].right_censored is True
    assert held.intervals[0].end == BASE + timedelta(seconds=40)
    assert held.intervals[0].right_censored is False


@pytest.mark.parametrize("end_seconds", (80, 90))
def test_off_confirmation_hands_current_on_to_its_own_dwell(end_seconds: int) -> None:
    result = extract_reference_intervals(
        rows((10, "on"), (40, "off"), (70, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=end_seconds),
        settings=SETTINGS,
    )
    expected = [(BASE + timedelta(seconds=10), BASE + timedelta(seconds=40), False)]
    if end_seconds == 90:
        expected.append(
            (BASE + timedelta(seconds=70), BASE + timedelta(seconds=90), True)
        )
    assert [
        (item.start, item.end, item.right_censored) for item in result.intervals
    ] == expected


def test_off_confirmation_resolves_numeric_hysteresis_as_inactive() -> None:
    result = extract_reference_intervals(
        rows((0, 20), (30, 0), (60, 7), (90, 7)),
        start=BASE,
        end=BASE + timedelta(seconds=120),
        settings=SETTINGS,
    )

    assert [(item.start, item.end) for item in result.intervals] == [
        (BASE, BASE + timedelta(seconds=22.5))
    ]


def test_resume_after_long_unknown_is_left_uncertain() -> None:
    result = extract_reference_intervals(
        rows((0, "on"), (20, "on"), (30, "unknown"), (60, "on"), (80, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=100),
        settings=SETTINGS,
    )
    resumed = result.intervals[-1]
    assert resumed.left_censored is True
    assert "left_uncertain_after_unknown_gap" in resumed.quality_flags
    assert resumed.evidence_confidence < 0.85


def test_horizon_confirmed_resume_after_long_unknown_is_left_uncertain() -> None:
    result = extract_reference_intervals(
        rows((0, "on"), (20, "on"), (30, "unknown"), (60, "on")),
        start=BASE,
        end=BASE + timedelta(seconds=80),
        settings=SETTINGS,
    )
    resumed = result.intervals[-1]
    assert resumed.left_censored is True
    assert "left_uncertain_after_unknown_gap" in resumed.quality_flags
    assert resumed.evidence_confidence < 0.85
