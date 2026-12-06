from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer.nilm_virtual import (
    _latest_session_payload,
    nilm_virtual_appliance_states,
)
from custom_components.circuitsetup_energy_analyzer.state import AnalyzerState
from custom_components.circuitsetup_energy_analyzer.storage import FeatureStoreData


def coordinator_for_runtime(now, runtime, time_zone="UTC"):
    state = AnalyzerState()
    state.nilm_component_runtime_by_circuit["mains"] = {"pump": runtime}
    state.nilm_reconciliation_by_circuit["mains"] = {"consistent": True}
    return SimpleNamespace(
        data=state,
        current_time=lambda: now,
        circuit_configs=(),
        hass=SimpleNamespace(config=SimpleNamespace(time_zone=time_zone)),
        store_data=FeatureStoreData(
            nilm_appliance_assignments_by_circuit={"mains": [{"assignment_id": "pump"}]}
        ),
    )


@pytest.mark.parametrize(
    "time_zone,start,now,expected",
    [
        ("UTC", "2026-06-06T23:00:00+00:00", "2026-06-07T01:00:00+00:00", 0.5),
        (
            "America/New_York",
            "2026-11-01T03:00:00+00:00",
            "2026-11-01T07:00:00+00:00",
            0.75,
        ),
    ],
)
def test_legacy_active_energy_is_clipped_to_local_today(
    time_zone, start, now, expected
):
    coordinator = coordinator_for_runtime(
        datetime.fromisoformat(now),
        {
            "status": "on",
            "consistent": True,
            "estimated_power_w": 500.0,
            "session_start": start,
            "session_id": "active",
            "energy_kwh": 1.0,
        },
        time_zone,
    )
    result = nilm_virtual_appliance_states(coordinator)[0]
    assert result.estimated_energy_kwh_today == expected


@pytest.mark.parametrize(
    ("bucket_zone", "expected"), [("UTC", 0.2), ("Europe/Paris", 0.5)]
)
def test_virtual_uses_current_day_energy_bucket_for_variable_power(
    bucket_zone, expected
):
    now = datetime(2026, 6, 7, 1, tzinfo=UTC)
    coordinator = coordinator_for_runtime(
        now,
        {
            "status": "on",
            "consistent": True,
            "estimated_power_w": 500.0,
            "session_start": "2026-06-06T23:00:00+00:00",
            "session_id": "active",
            "energy_kwh": 1.0,
            "energy_today_kwh": 0.2,
            "energy_local_day": "2026-06-07",
            "energy_time_zone": bucket_zone,
            "energy_today_session_id": "active",
        },
    )
    assert (
        nilm_virtual_appliance_states(coordinator)[0].estimated_energy_kwh_today
        == expected
    )


def test_last_seen_accepts_legacy_naive_timestamps_as_utc():
    sessions = [
        {"start": "2026-06-07T01:00:00"},
        {"start": "2026-06-07T02:00:00+00:00"},
    ]
    assert _latest_session_payload(sessions) is sessions[1]


def test_processor_day_bucket_splits_interval_at_local_midnight():
    from custom_components.circuitsetup_energy_analyzer.processors.nilm_sample import (
        reconcile_component_runtime,
    )

    before = datetime(2026, 11, 1, 3, 30, tzinfo=UTC)
    after = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    runtime = {
        "pump": {
            "status": "on",
            "state_power_w": 100.0,
            "estimated_power_w": 100.0,
            "session_id": "active",
            "session_start": before.isoformat(),
            "consistent": True,
            "last_observed": before.isoformat(),
            "energy_kwh": 0.0,
        }
    }
    result, _, _, _ = reconcile_component_runtime(
        source_power_w=100.0,
        timestamp=after,
        assignments=(),
        runtime=runtime,
        edges=(),
        standby_w=0.0,
        noise_spread_w=0.0,
        previous_reconciliation={
            "source_power_w": 100.0,
            "standby_w": 0.0,
            "tolerance_w": 25.0,
            "last_observed": before.isoformat(),
            "consistent": True,
            "energy_allocation_allowed": True,
        },
        time_zone="America/New_York",
    )
    assert result["pump"]["energy_kwh"] == pytest.approx(0.3)
    # Local midnight is 04:00 UTC; the repeated fall-back hour is real elapsed time.
    assert result["pump"]["energy_today_kwh"] == pytest.approx(0.25)
    assert result["pump"]["energy_local_day"] == "2026-11-01"


def test_stopped_runtime_does_not_duplicate_completed_session_energy():
    now = datetime(2026, 6, 7, 1, tzinfo=UTC)
    coordinator = coordinator_for_runtime(
        now,
        {
            "status": "off",
            "consistent": True,
            "estimated_power_w": 0.0,
            "session_start": None,
            "session_id": None,
            "energy_kwh": 0.0,
            "energy_today_kwh": 0.2,
            "energy_local_day": "2026-06-07",
        },
    )
    assert (
        nilm_virtual_appliance_states(coordinator)[0].estimated_energy_kwh_today == 0.0
    )


def test_stale_bucket_does_not_invent_energy_after_last_observation():
    now = datetime(2026, 6, 7, 1, tzinfo=UTC)
    coordinator = coordinator_for_runtime(
        now,
        {
            "status": "on",
            "consistent": True,
            "estimated_power_w": 500.0,
            "session_start": "2026-06-06T22:00:00+00:00",
            "session_id": "active",
            "last_observed": "2026-06-06T23:00:00+00:00",
            "energy_kwh": 1.0,
            "energy_today_kwh": 1.0,
            "energy_local_day": "2026-06-06",
            "energy_today_session_id": "active",
        },
    )
    assert (
        nilm_virtual_appliance_states(coordinator)[0].estimated_energy_kwh_today == 0.0
    )


@pytest.mark.parametrize(
    ("bucket_zone", "expected"), [("UTC", 0.25), ("Europe/Paris", 1 / 3 + 0.05)]
)
def test_completed_variable_power_run_retains_exact_local_day_bucket(
    bucket_zone, expected
):
    from custom_components.circuitsetup_energy_analyzer.nilm import (
        summarize_nilm_assignment_sessions,
    )
    from custom_components.circuitsetup_energy_analyzer.processors.nilm_sample import (
        reconcile_component_runtime,
    )
    from custom_components.circuitsetup_energy_analyzer.unknown_loads import (
        _canonical_nilm_session_history_row,
    )

    previous_time = datetime(2026, 6, 7, 0, 30, tzinfo=UTC)
    now = datetime(2026, 6, 7, 1, tzinfo=UTC)
    assignment = {
        "assignment_id": "pump",
        "helper_links": [
            {
                "helper_circuit_id": "direct",
                "status": "confirmed",
                "relationship": "direct_component",
            }
        ],
    }
    runtime = {
        "pump": {
            "status": "on",
            "state_power_w": 100.0,
            "estimated_power_w": 100.0,
            "session_id": "active",
            "session_start": "2026-06-06T23:00:00+00:00",
            "consistent": True,
            "last_observed": previous_time.isoformat(),
            "energy_kwh": 1.0,
            "energy_today_kwh": 0.2,
            "energy_local_day": "2026-06-07",
            "energy_today_session_id": "active",
            "energy_time_zone": bucket_zone,
        }
    }
    _, _, completed, _ = reconcile_component_runtime(
        source_power_w=0.0,
        timestamp=now,
        assignments=[assignment],
        runtime=runtime,
        edges=(),
        standby_w=0.0,
        noise_spread_w=0.0,
        direct_helper_powers={"direct": 0.0},
        previous_reconciliation={
            "source_power_w": 100.0,
            "standby_w": 0.0,
            "tolerance_w": 25.0,
            "last_observed": previous_time.isoformat(),
            "consistent": True,
            "energy_allocation_allowed": True,
        },
    )
    row, _ = _canonical_nilm_session_history_row(completed[0])
    summary = summarize_nilm_assignment_sessions(assignment, [row], now=now)
    assert row["energy_today_kwh"] == pytest.approx(expected)
    assert summary["estimated_energy_today_kwh"] == round(expected, 3)
