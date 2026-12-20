from datetime import UTC, datetime, timedelta

import pytest

from custom_components.circuitsetup_energy_analyzer.cost import (
    CostSettings,
    record_cost_sample,
)
from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitMode,
    SensorRole,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)
from custom_components.circuitsetup_energy_analyzer.processors.base import (
    ProcessingContext,
)
from custom_components.circuitsetup_energy_analyzer.processors.cost import (
    CostProcessor,
    cost_evidence_payload,
)
from custom_components.circuitsetup_energy_analyzer.state import AnalyzerState
from custom_components.circuitsetup_energy_analyzer.storage import (
    FeatureStoreData,
    feature_store_data_from_dict,
    feature_store_data_to_dict,
)


@pytest.mark.parametrize(
    ("peak_start", "delta_cost", "status"),
    [("01:15", 0.0, "unavailable"), ("17:00", 0.1, "actual")],
)
def test_repeated_local_hour_handles_peak_and_flat_intervals(
    peak_start: str, delta_cost: float, status: str
) -> None:
    result = record_cost_sample(
        {
            "cycle_start": "2026-11-01",
            "last_energy_kwh": 10.0,
            "last_sample_at": "2026-11-01T05:50:00+00:00",
        },
        circuit_id="fridge",
        timestamp=datetime(2026, 11, 1, 6, 50, tzinfo=UTC),
        energy_kwh=11.0,
        settings=CostSettings(
            default_rate_per_kwh=0.1,
            tou_rate_per_kwh=0.5,
            tou_start=peak_start,
            tou_end="01:30" if peak_start == "01:15" else "21:00",
        ),
        time_zone="America/New_York",
    )

    assert result is not None
    assert result.delta_cost == delta_cost
    assert result.cycle_cost_status == status


@pytest.mark.parametrize("split_meter", [False, True])
def test_cached_meter_observation_does_not_advance_tariff_anchor(
    split_meter: bool,
) -> None:
    processor = CostProcessor(
        settings_for_config=lambda *_: CostSettings(
            default_rate_per_kwh=0.1,
            tou_rate_per_kwh=0.5,
            tou_start="17:00",
            tou_end="21:00",
        )
    )
    config = CircuitConfig(
        circuit_id="fridge",
        name="Fridge",
        appliance_profile=ApplianceProfile.REFRIGERATOR,
        mode=CircuitMode.DUAL_PHASE if split_meter else CircuitMode.SINGLE_PHASE,
    )
    store = FeatureStoreData()
    state = AnalyzerState()
    first = datetime(2026, 6, 8, 16, 59, tzinfo=UTC)

    def process(now: datetime, observed: datetime, energy: float) -> dict:
        earliest = first if split_meter else observed
        result = processor.process(
            NormalizedCircuitSample(
                timestamp=now,
                circuit_id="fridge",
                energy=energy,
                source_updated_at_by_role=((SensorRole.ENERGY, earliest),),
                energy_source_timestamps=(earliest, observed) if split_meter else (),
            ),
            config,
            ProcessingContext(
                now=now,
                hass=None,
                state=state,
                store_data=store,
                options={},
                entry_data={},
                known_load_circuit_ids=frozenset(),
                sensitivity="normal",
            ),
        )
        return {update.path[0]: update.value for update in result.state_updates}

    process(first, first, 100.0)
    cached = process(first + timedelta(minutes=2), first, 100.0)
    assert cached["cost_current_rate_by_circuit"] == 0.5
    store = feature_store_data_from_dict(feature_store_data_to_dict(store))
    next_observation = first + timedelta(minutes=3)
    result = process(next_observation, next_observation, 101.0)
    evidence = result["cost_evidence_by_circuit"]
    assert evidence["delta_cost"] == 0.0
    assert evidence["cycle_cost"] is None
    assert evidence["projected_cycle_cost"] is None


def test_cost_estimates_use_base_rate_when_all_tou_days_are_disabled() -> None:
    processor = CostProcessor(
        settings_for_config=lambda *_: CostSettings(
            default_rate_per_kwh=0.1,
            tou_rate_per_kwh=0.5,
            tou_start="17:00",
            tou_end="21:00",
            tou_weekdays=(),
        )
    )
    config = CircuitConfig(
        circuit_id="fridge",
        name="Fridge",
        appliance_profile=ApplianceProfile.REFRIGERATOR,
        mode=CircuitMode.SINGLE_PHASE,
    )
    state = AnalyzerState(daily_energy_usage_by_circuit={"fridge": 2.0})

    updates = {
        update.path[0]: update.value
        for update in processor.estimate_state_updates((config,), state)
    }

    assert updates["effective_electricity_rate_by_circuit"] == 0.1
    assert updates["estimated_cost_today_by_circuit"] == 0.2


def test_record_cost_sample_tracks_flat_rate_cycle_cost_and_forecast() -> None:
    history = {
        "cycle_start": "2026-06-01",
        "cycle_end": "2026-07-01",
        "cycle_cost": 18.0,
        "last_energy_kwh": 190.0,
        "last_sample_at": "2026-06-10T00:00:00+00:00",
    }

    result = record_cost_sample(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 10, 18, 0, tzinfo=UTC),
        energy_kwh=200.0,
        settings=CostSettings(default_rate_per_kwh=0.20),
    )

    assert result.cycle_start == "2026-06-01"
    assert result.cycle_end == "2026-07-01"
    assert result.current_rate_per_kwh == 0.20
    assert result.active_rate_name == "Default"
    assert result.delta_kwh == 10.0
    assert result.delta_cost == 2.0
    assert result.cycle_cost == 20.0
    assert result.projected_cycle_cost == 60.0
    assert result.status == "tracking"


def test_record_cost_sample_applies_tou_peak_weekday_rate() -> None:
    history = {
        "cycle_start": "2026-06-01",
        "cycle_end": "2026-07-01",
        "cycle_cost": 5.0,
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-08T17:30:00+00:00",
    }

    result = record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 18, 0, tzinfo=UTC),
        energy_kwh=104.0,
        settings=CostSettings(
            default_rate_per_kwh=0.10,
            tou_rate_per_kwh=0.30,
            tou_start="17:00",
            tou_end="21:00",
            tou_weekdays=(0, 1, 2, 3, 4),
            tou_name="Peak",
        ),
    )

    assert result.active_rate_name == "Peak"
    assert result.current_rate_per_kwh == 0.30
    assert result.delta_cost == 1.2
    assert result.cycle_cost == 6.2
    assert result.status == "tou_peak"


def test_record_cost_sample_accepts_time_picker_seconds_for_tou() -> None:
    result = record_cost_sample(
        {"last_energy_kwh": 100.0, "last_sample_at": "2026-06-08T17:30:00+00:00"},
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 18, 0, tzinfo=UTC),
        energy_kwh=104.0,
        settings=CostSettings(
            default_rate_per_kwh=0.10,
            tou_rate_per_kwh=0.30,
            tou_start="17:00:00",
            tou_end="21:00:00",
            tou_weekdays=(0, 1, 2, 3, 4),
            tou_name="Peak",
        ),
    )

    assert result.active_rate_name == "Peak"
    assert result.current_rate_per_kwh == 0.30
    assert result.status == "tou_peak"


def test_record_cost_sample_handles_overnight_tou_period() -> None:
    result = record_cost_sample(
        {"last_energy_kwh": 10.0, "last_sample_at": "2026-06-08T22:30:00+00:00"},
        circuit_id="pool",
        timestamp=datetime(2026, 6, 8, 23, 30, tzinfo=UTC),
        energy_kwh=12.0,
        settings=CostSettings(
            default_rate_per_kwh=0.16,
            tou_rate_per_kwh=0.08,
            tou_start="22:00",
            tou_end="06:00",
            tou_name="Super Off Peak",
        ),
    )

    assert result.active_rate_name == "Super Off Peak"
    assert result.current_rate_per_kwh == 0.08
    assert result.status == "tou_peak"


def test_record_cost_sample_resets_on_new_cycle() -> None:
    history = {
        "cycle_start": "2026-05-15",
        "cycle_end": "2026-06-15",
        "cycle_cost": 31.0,
        "last_energy_kwh": 500.0,
        "last_sample_at": "2026-06-14T23:00:00+00:00",
    }

    result = record_cost_sample(
        history,
        circuit_id="dryer",
        timestamp=datetime(2026, 6, 15, 1, 0, tzinfo=UTC),
        energy_kwh=505.0,
        settings=CostSettings(cycle_start_day=15, default_rate_per_kwh=0.22),
    )

    assert result.cycle_start == "2026-06-15"
    assert result.cycle_end == "2026-07-15"
    assert result.cycle_cost == 0.0
    assert result.projected_cycle_cost == 0.0
    assert result.delta_kwh == 5.0
    assert result.cost_today_status == "unavailable"
    assert result.cycle_cost_status == "unavailable"
    assert history["last_energy_kwh"] == 505.0


def test_record_cost_sample_initializes_partial_periods_as_unavailable() -> None:
    result = record_cost_sample(
        {},
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 15, 12, 0, tzinfo=UTC),
        energy_kwh=505.0,
        settings=CostSettings(default_rate_per_kwh=0.22),
    )

    assert result.cost_today is None
    assert result.cost_today_status == "unavailable"
    assert result.cycle_cost_status == "unavailable"


def test_record_cost_sample_ignores_meter_reset_delta() -> None:
    history = {
        "cycle_start": "2026-06-01",
        "cycle_end": "2026-07-01",
        "cycle_cost": 12.0,
        "last_energy_kwh": 1000.0,
        "last_sample_at": "2026-06-10T12:00:00+00:00",
    }

    result = record_cost_sample(
        history,
        circuit_id="oven",
        timestamp=datetime(2026, 6, 10, 18, 0, tzinfo=UTC),
        energy_kwh=5.0,
        settings=CostSettings(default_rate_per_kwh=0.20),
    )

    assert result.delta_kwh == 0.0
    assert result.cycle_cost == 12.0
    assert history["last_energy_kwh"] == 5.0


def test_record_cost_sample_accumulates_daily_cost_at_actual_tou_rates() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-08T16:00:00+00:00",
    }
    settings = CostSettings(
        default_rate_per_kwh=0.10,
        tou_rate_per_kwh=0.30,
        tou_start="17:00",
        tou_end="21:00",
    )

    off_peak = record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 16, 30, tzinfo=UTC),
        energy_kwh=102.0,
        settings=settings,
        time_zone="UTC",
    )
    record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 17, 0, tzinfo=UTC),
        energy_kwh=102.0,
        settings=settings,
        time_zone="UTC",
    )
    peak = record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 17, 30, tzinfo=UTC),
        energy_kwh=103.0,
        settings=settings,
        time_zone="UTC",
    )

    assert off_peak.cost_today == 0.20
    assert peak.cost_today == 0.50
    assert peak.cost_today_status == "actual"
    evidence = cost_evidence_payload(peak)
    assert evidence["cost_today"] == 0.50
    assert evidence["cost_today_status"] == "actual"


def test_record_cost_sample_accumulates_subcent_intervals() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-08T12:00:00+00:00",
    }
    start = datetime(2026, 6, 8, 12, 0, tzinfo=UTC)

    for minute in range(1, 101):
        result = record_cost_sample(
            history,
            circuit_id="fridge",
            timestamp=start + timedelta(minutes=minute),
            energy_kwh=100.0 + minute * 0.01,
            settings=CostSettings(default_rate_per_kwh=0.22),
            time_zone="UTC",
        )

    assert result.cost_today == 0.22
    assert result.cycle_cost == 0.22
    assert history["cost_today"] == 0.22
    assert history["cycle_cost"] == 0.22


def test_record_cost_sample_resets_daily_cost_on_ha_local_day() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-09T03:40:00+00:00",
    }
    settings = CostSettings(default_rate_per_kwh=0.10)

    before_midnight = record_cost_sample(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 9, 3, 50, tzinfo=UTC),
        energy_kwh=102.0,
        settings=settings,
        time_zone="America/New_York",
    )
    at_midnight = record_cost_sample(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 9, 4, 0, tzinfo=UTC),
        energy_kwh=102.0,
        settings=settings,
        time_zone="America/New_York",
    )
    after_midnight = record_cost_sample(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 6, 9, 4, 10, tzinfo=UTC),
        energy_kwh=103.0,
        settings=settings,
        time_zone="America/New_York",
    )

    assert before_midnight.cost_today == 0.20
    assert at_midnight.cost_today == 0.0
    assert after_midnight.cost_today == 0.10


def test_record_cost_sample_marks_tariff_boundary_gap_unavailable() -> None:
    history = {
        "last_energy_kwh": 100.0,
        "last_sample_at": "2026-06-08T16:00:00+00:00",
    }
    settings = CostSettings(
        default_rate_per_kwh=0.10,
        tou_rate_per_kwh=0.30,
        tou_start="17:00",
        tou_end="21:00",
    )
    record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 16, 30, tzinfo=UTC),
        energy_kwh=102.0,
        settings=settings,
        time_zone="UTC",
    )

    result = record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 17, 30, tzinfo=UTC),
        energy_kwh=103.0,
        settings=settings,
        time_zone="UTC",
    )

    assert result.delta_kwh == 1.0
    assert result.delta_cost == 0.0
    assert result.cost_today is None
    assert result.cost_today_status == "unavailable"


@pytest.mark.parametrize(
    "previous_reading",
    ["2026-06-08T16:00:00+00:00", "2026-06-07T23:59:00+00:00"],
    ids=["same-day", "previous-day"],
)
def test_record_cost_sample_detects_hidden_tariff_period_in_gap(
    previous_reading: str,
) -> None:
    result = record_cost_sample(
        {
            "last_energy_kwh": 100.0,
            "last_sample_at": previous_reading,
        },
        circuit_id="hvac",
        timestamp=datetime(2026, 6, 8, 22, 0, tzinfo=UTC),
        energy_kwh=104.0,
        settings=CostSettings(
            default_rate_per_kwh=0.10,
            tou_rate_per_kwh=0.30,
            tou_start="17:00",
            tou_end="21:00",
        ),
        time_zone="UTC",
    )

    assert result.delta_cost == 0.0
    assert result.cost_today_status == "unavailable"


@pytest.mark.parametrize(
    ("last_sample_at", "gap_sample_at", "later_sample_at", "time_zone", "cycle_status"),
    [
        (
            "2026-06-09T03:50:00+00:00",
            datetime(2026, 6, 9, 4, 10, tzinfo=UTC),
            datetime(2026, 6, 9, 4, 20, tzinfo=UTC),
            "America/New_York",
            "actual",
        ),
        (
            "2026-06-08T16:50:00+00:00",
            datetime(2026, 6, 8, 17, 10, tzinfo=UTC),
            datetime(2026, 6, 8, 17, 20, tzinfo=UTC),
            "UTC",
            "unavailable",
        ),
    ],
    ids=("local-midnight", "tariff-boundary"),
)
def test_boundary_gap_tracks_daily_and_cycle_cost_independently(
    last_sample_at: str,
    gap_sample_at: datetime,
    later_sample_at: datetime,
    time_zone: str,
    cycle_status: str,
) -> None:
    history = {"last_energy_kwh": 100.0, "last_sample_at": last_sample_at}
    settings = CostSettings(
        default_rate_per_kwh=0.10,
        tou_rate_per_kwh=0.30,
        tou_start="17:00",
        tou_end="21:00",
    )
    record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=gap_sample_at,
        energy_kwh=101.0,
        settings=settings,
        time_zone=time_zone,
    )

    result = record_cost_sample(
        history,
        circuit_id="hvac",
        timestamp=later_sample_at,
        energy_kwh=102.0,
        settings=settings,
        time_zone=time_zone,
    )
    evidence = cost_evidence_payload(result)

    assert (
        result.cost_today_status,
        result.cost_today,
        evidence.get("cycle_cost_status"),
    ) == ("unavailable", None, cycle_status)
    if cycle_status == "actual":
        assert result.cycle_cost == 0.20


def test_record_cost_sample_retains_only_cleanly_bracketed_complete_day() -> None:
    history: dict[str, object] = {}
    settings = CostSettings(default_rate_per_kwh=0.20)
    energy = 100.0

    for timestamp, sample_energy in (
        (datetime(2026, 7, 7, 0, 5, tzinfo=UTC), energy),
        (datetime(2026, 7, 7, 23, 55, tzinfo=UTC), energy + 1.0),
        (datetime(2026, 7, 8, 0, 5, tzinfo=UTC), energy + 1.0),
        (datetime(2026, 7, 8, 12, 0, tzinfo=UTC), energy + 11.0),
        (datetime(2026, 7, 8, 23, 55, tzinfo=UTC), energy + 11.0),
        (datetime(2026, 7, 9, 0, 5, tzinfo=UTC), energy + 11.0),
    ):
        record_cost_sample(
            history,
            circuit_id="fridge",
            timestamp=timestamp,
            energy_kwh=sample_energy,
            settings=settings,
            time_zone="UTC",
        )

    assert history["days"] == [
        {"date": "2026-07-08", "cost": 2.0, "complete": True}
    ]


def test_unconfigured_rate_stays_unavailable_across_local_midnight() -> None:
    history: dict[str, object] = {}
    settings = CostSettings(default_rate_per_kwh=None)
    record_cost_sample(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 7, 23, 55, tzinfo=UTC),
        energy_kwh=100.0,
        settings=settings,
        time_zone="UTC",
    )
    result = record_cost_sample(
        history,
        circuit_id="fridge",
        timestamp=datetime(2026, 7, 8, 0, 5, tzinfo=UTC),
        energy_kwh=101.0,
        settings=settings,
        time_zone="UTC",
    )

    assert result.status == "unconfigured"
    assert result.cost_today is None
    assert result.cost_today_status == "unavailable"
    assert result.cycle_cost_status == "unavailable"
