from datetime import UTC, datetime, timedelta
from threading import get_ident
from types import MappingProxyType

import pytest

from custom_components.circuitsetup_energy_analyzer.appliance_notifications import (
    preferences_from_dict,
)
from custom_components.circuitsetup_energy_analyzer.const import STORAGE_VERSION
from custom_components.circuitsetup_energy_analyzer.models import (
    AlertEvidence,
    BaselineStats,
    CircuitEvent,
    EventType,
    RetentionMode,
    Severity,
)
from custom_components.circuitsetup_energy_analyzer.nilm_confidence import (
    NILM_CONFIDENCE_SEMANTICS_VERSION,
)
from custom_components.circuitsetup_energy_analyzer.storage import (
    FeatureStore,
    FeatureStoreData,
    alert_from_dict,
    alert_to_dict,
    baseline_from_dict,
    baseline_to_dict,
    event_from_dict,
    event_to_dict,
    feature_store_data_from_dict,
    feature_store_data_to_dict,
    prune_events,
)


@pytest.mark.parametrize("raw", [[], "broken", 7])
def test_feature_store_rejects_non_object_root(raw: object) -> None:
    with pytest.raises(ValueError, match="storage payload must be an object"):
        feature_store_data_from_dict(raw)


def test_store_options_do_not_resolve_type_only_annotations(monkeypatch) -> None:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers import storage

    serialization_modes = []

    class Store:
        def __init__(
            self,
            hass,
            version,
            key,
            *,
            owner: str | ConfigEntry | None = None,
            serialize_in_event_loop=True,
        ):
            serialization_modes.append(serialize_in_event_loop)

    # Simulate HA's type-only import when Python defers annotation evaluation.
    del ConfigEntry
    monkeypatch.setattr(storage, "Store", Store)
    FeatureStore(object(), "test")
    assert serialization_modes == [False, False, False]


@pytest.mark.asyncio
async def test_feature_store_encodes_json_outside_event_loop(tmp_path, monkeypatch):
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import json_helper

    prepare_json = getattr(json_helper, "prepare_save_json", None)
    if prepare_json is None:
        pytest.skip("Home Assistant before 2025.11 always encodes in the executor")
    encoding_threads: list[int] = []

    def record_encoding(*args, **kwargs):
        encoding_threads.append(get_ident())
        return prepare_json(*args, **kwargs)

    monkeypatch.setattr(json_helper, "prepare_save_json", record_encoding)
    loop_thread = get_ident()
    hass = HomeAssistant(str(tmp_path))
    try:
        store = FeatureStore(hass, "executor-test")
        await store.async_save()
        assert encoding_threads
        assert all(thread != loop_thread for thread in encoding_threads)
    finally:
        await hass.async_stop(force=True)


def test_serialized_feature_store_is_isolated_from_live_history() -> None:
    standby_sample = {"power": 20.0, "sample_count": 1}
    capacity_sample = {"current": 2.0, "sample_count": 1}
    candidate = {"confidence": 0.8}
    data = FeatureStoreData(
        standby_by_circuit={"fridge": {"samples": [standby_sample]}},
        demand_by_circuit={"fridge": {"capacity_current_samples": [capacity_sample]}},
        nilm_signatures={"mains": [{"helper_candidates": [candidate]}]},
    )

    payload = feature_store_data_to_dict(data)
    standby_sample.update(power=30.0, sample_count=2)
    capacity_sample.update(current=3.0, sample_count=2)
    candidate["confidence"] = 0.9
    data.standby_by_circuit["fridge"]["samples"].append({"power": 40.0})

    assert payload["standby_by_circuit"]["fridge"]["samples"] == [
        {"power": 20.0, "sample_count": 1}
    ]
    assert payload["demand_by_circuit"]["fridge"]["capacity_current_samples"] == [
        {"current": 2.0, "sample_count": 1}
    ]
    assert payload["nilm_signatures"]["mains"][0]["helper_candidates"] == [
        {"confidence": 0.8}
    ]


def test_feature_store_round_trips_nilm_helper_candidates() -> None:
    candidate = {
        "helper_circuit_id": "hvac-2",
        "matched_on_count": 3,
        "confidence": 0.91,
    }
    data = FeatureStoreData(nilm_signatures={
        "ac-2": [{"signature_id": "sig", "helper_candidates": [candidate]}]
    })

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert STORAGE_VERSION == 11
    assert restored.nilm_signatures["ac-2"][0]["helper_candidates"] == [candidate]


def test_feature_store_round_trips_nilm_unmatched_edges() -> None:
    edge = {
        "timestamp": "2026-08-08T20:00:00+00:00",
        "delta_w": 250.0,
        "delta_var": 110.0,
        "delta_va": 275.0,
        "delta_pf": -0.08,
        "direction": "on",
        "leg_a_delta_w": 245.0,
        "leg_b_delta_w": 5.0,
        "leg_balance_ratio": 0.02,
        "dominant_leg": "a",
        "split_phase_type": "single_leg_a",
    }
    data = FeatureStoreData(nilm_unmatched_edges_by_circuit={"mains": [edge]})

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.nilm_unmatched_edges_by_circuit == {"mains": [edge]}


def test_feature_store_v10_payload_defaults_attribution_ledger() -> None:
    """The v10 payload remains readable when v11 adds the attribution ledger."""

    restored = feature_store_data_from_dict(
        {
            "schema_version": 10,
            "nilm_session_history_by_circuit": {
                "mains": [
                    {
                        "session_id": "legacy-session",
                        "start": "2026-08-01T00:00:00+00:00",
                    }
                ]
            },
        }
    )

    assert STORAGE_VERSION == 11
    assert (
        restored.nilm_session_history_by_circuit["mains"][0]["session_id"]
        == "legacy-session"
    )
    assert restored.nilm_known_load_attributions_by_circuit == {}


def test_feature_store_load_migrates_legacy_nilm_confidence_once() -> None:
    restored = feature_store_data_from_dict(
        {
            "nilm_appliance_assignments_by_circuit": {
                "mains": [
                    {
                        "assignment_id": "legacy-load",
                        "lifecycle_state": "published",
                        "confidence": 0.83,
                    }
                ]
            },
            "nilm_signatures": {
                "mains": [{"signature_id": "legacy-signature", "confidence": 0.7}]
            },
            "nilm_session_history_by_circuit": {
                "mains": [
                    {
                        "session_id": "legacy-session",
                        "confidence": 0.62,
                    }
                ]
            },
        }
    )

    assignment = restored.nilm_appliance_assignments_by_circuit["mains"][0]
    signature = restored.nilm_signatures["mains"][0]
    session = restored.nilm_session_history_by_circuit["mains"][0]
    assert assignment["lifecycle_state"] == "published"
    assert "feedback_evidence_score" not in assignment
    assert signature["evidence_strength"] == 0.7
    assert session["pairing_confidence"] == 0.62
    assert all(
        value["confidence_semantics_version"] == NILM_CONFIDENCE_SEMANTICS_VERSION
        for value in (assignment, signature, session)
    )

    serialized = feature_store_data_to_dict(restored)
    assert (
        feature_store_data_to_dict(feature_store_data_from_dict(serialized))
        == serialized
    )


def test_feature_store_preserves_empty_nilm_unmatched_edge_marker() -> None:
    data = FeatureStoreData(nilm_unmatched_edges_by_circuit={"mains": []})

    payload = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(payload)

    assert payload["nilm_unmatched_edges_by_circuit"] == {"mains": []}
    assert restored.nilm_unmatched_edges_by_circuit == {"mains": []}


def test_feature_store_round_trips_nilm_detection_sensitivity() -> None:
    data = FeatureStoreData(
        sensitivity_by_circuit={"mains": "quiet"},
        nilm_detection_sensitivity_by_circuit={
            "mains": "sensitive",
            "legacy": "unexpected",
        },
    )

    payload = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(payload)

    assert payload["sensitivity_by_circuit"] == {"mains": "quiet"}
    assert payload["nilm_detection_sensitivity_by_circuit"] == {
        "mains": "sensitive",
        "legacy": "balanced",
    }
    assert restored.sensitivity_by_circuit == {"mains": "quiet"}
    assert restored.nilm_detection_sensitivity_by_circuit == {
        "mains": "sensitive",
        "legacy": "balanced",
    }


def test_prune_events_uses_retention_mode_and_preserves_other_data() -> None:
    now = datetime(2026, 6, 2, tzinfo=UTC)
    old = CircuitEvent(
        timestamp=now - timedelta(days=45),
        circuit_id="fridge",
        event_type=EventType.START,
    )
    recent = CircuitEvent(
        timestamp=now - timedelta(days=5),
        circuit_id="fridge",
        event_type=EventType.STOP,
    )
    baseline = BaselineStats("startup_power_w", 4, 100.0, 5.0, 90.0, 110.0, 0.7)
    alert = AlertEvidence(
        timestamp=now,
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
    )
    signatures = {"mains": [{"label": "unknown", "confidence": 0.5}]}
    nilm_session_history = {
        "mains": [
            {
                "session_id": "session-1",
                "mains_circuit_id": "mains",
                "signature_fingerprint": "signature_1",
                "on_edge_id": "edge-on",
                "off_edge_id": "edge-off",
                "start": (now - timedelta(hours=2)).isoformat(),
                "end": (now - timedelta(hours=1)).isoformat(),
                "duration_seconds": 3600.0,
                "median_power_w": 820.0,
                "estimated_energy_kwh": 0.82,
                "confidence": 0.9,
                "assignment_id": "assignment-dishwasher",
            }
        ]
    }
    sensitivity_by_circuit = {"fridge": "quiet"}
    nilm_detection_sensitivity_by_circuit = {"mains": "sensitive"}
    maintenance_by_circuit = {"fridge": {"active": True}}
    alert_feedback = {"fridge:reactive_power": {"action": "expected"}}
    nilm_label_intervals = {
        "mains": [
            {
                "interval_id": "label-1",
                "mains_circuit_id": "mains",
                "appliance_id": "dishwasher",
                "label": "Dishwasher",
                "start": (now - timedelta(hours=2)).isoformat(),
                "end": (now - timedelta(hours=1)).isoformat(),
                "source": "manual",
                "confidence": 1.0,
                "mains_entity_id": "sensor.mains_power",
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ]
    }
    nilm_assignments = {
        "mains": [
            {
                "assignment_id": "assignment-dishwasher",
                "appliance_id": "dishwasher",
                "display_name": "Dishwasher",
                "appliance_profile": "dishwasher",
                "mains_circuit_id": "mains",
                "signature_fingerprints": ["signature_1"],
                "session_ids": ["session_1"],
                "label_interval_ids": ["label-1"],
                "lifecycle_state": "assigned",
                "confidence": 0.9,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "created_device": False,
                "publish_entities": False,
            }
        ]
    }
    energy_usage_settings_by_circuit = {
        "fridge": {"window_days": 14, "daily_spike_ratio": 0.2}
    }
    energy_goal_settings_by_circuit = {
        "fridge": {"daily_goal_kwh": 12.0, "goal_alert_ratio": 1.0}
    }
    demand_settings_by_circuit = {
        "hvac": {"window_minutes": 15, "demand_limit_w": 4500.0}
    }
    capacity_settings_by_circuit = {
        "ev": {"breaker_amps": 40.0, "warning_ratio": 0.8}
    }
    utility_comparison_settings_by_circuit = {
        "mains": {
            "utility_energy_entity": "sensor.opower_current_bill_usage",
            "measured_energy_entities": ["sensor.panel_import_energy"],
            "tolerance_percent": 10.0,
        }
    }
    standby_settings_by_circuit = {
        "office": {
            "window_hours": 24,
            "standby_threshold_w": 8.0,
            "always_on_alert_w": 25.0,
        }
    }
    operating_detection_settings_by_circuit = {
        "fridge": {
            "operating_on_threshold_w": 25.0,
            "operating_off_threshold_w": 10.0,
            "operating_detection_source": "learned_recommendation",
        }
    }
    standby_by_circuit = {
        "office": {
            "samples": [
                {"timestamp": now.isoformat(), "real_power_w": 6.0},
            ],
        }
    }
    demand_by_circuit = {
        "hvac": {
            "samples": [
                {"timestamp": now.isoformat(), "real_power_w": 3200.0},
            ],
            "daily_peaks": [{"date": "2026-06-02", "peak_demand_w": 3200.0}],
        }
    }
    energy_usage_by_circuit = {
        "fridge": {
            "last_energy_kwh": 112.5,
            "last_sample_at": now.isoformat(),
            "days": [{"date": "2026-06-02", "usage_kwh": 8.5}],
        }
    }
    data = FeatureStoreData(
        events=[old, recent],
        baselines={"fridge:startup_power_w": baseline},
        alerts=[alert],
        nilm_signatures=signatures,
        nilm_session_history_by_circuit=nilm_session_history,
        nilm_label_intervals_by_circuit=nilm_label_intervals,
        nilm_appliance_assignments_by_circuit=nilm_assignments,
        sensitivity_by_circuit=sensitivity_by_circuit,
        nilm_detection_sensitivity_by_circuit=nilm_detection_sensitivity_by_circuit,
        maintenance_by_circuit=maintenance_by_circuit,
        alert_feedback=alert_feedback,
        energy_usage_settings_by_circuit=energy_usage_settings_by_circuit,
        energy_goal_settings_by_circuit=energy_goal_settings_by_circuit,
        energy_usage_by_circuit=energy_usage_by_circuit,
        demand_settings_by_circuit=demand_settings_by_circuit,
        demand_by_circuit=demand_by_circuit,
        capacity_settings_by_circuit=capacity_settings_by_circuit,
        utility_comparison_settings_by_circuit=(
            utility_comparison_settings_by_circuit
        ),
        standby_settings_by_circuit=standby_settings_by_circuit,
        operating_detection_settings_by_circuit=(
            operating_detection_settings_by_circuit
        ),
        standby_by_circuit=standby_by_circuit,
    )

    pruned = prune_events(data, RetentionMode.LIGHTWEIGHT, now)

    assert pruned.events == [recent]
    assert pruned.baselines is data.baselines
    assert pruned.alerts is data.alerts
    assert pruned.nilm_signatures is data.nilm_signatures
    assert (
        pruned.nilm_session_history_by_circuit
        is data.nilm_session_history_by_circuit
    )
    assert (
        pruned.nilm_label_intervals_by_circuit
        is data.nilm_label_intervals_by_circuit
    )
    assert (
        pruned.nilm_appliance_assignments_by_circuit
        is data.nilm_appliance_assignments_by_circuit
    )
    assert pruned.sensitivity_by_circuit is data.sensitivity_by_circuit
    assert (
        pruned.nilm_detection_sensitivity_by_circuit
        is data.nilm_detection_sensitivity_by_circuit
    )
    assert pruned.maintenance_by_circuit is data.maintenance_by_circuit
    assert pruned.alert_feedback is data.alert_feedback
    assert (
        pruned.energy_usage_settings_by_circuit
        is data.energy_usage_settings_by_circuit
    )
    assert (
        pruned.energy_goal_settings_by_circuit
        is data.energy_goal_settings_by_circuit
    )
    assert pruned.energy_usage_by_circuit is data.energy_usage_by_circuit
    assert pruned.demand_settings_by_circuit is data.demand_settings_by_circuit
    assert pruned.demand_by_circuit is data.demand_by_circuit
    assert pruned.capacity_settings_by_circuit is data.capacity_settings_by_circuit
    assert (
        pruned.utility_comparison_settings_by_circuit
        is data.utility_comparison_settings_by_circuit
    )
    assert pruned.standby_settings_by_circuit is data.standby_settings_by_circuit
    assert (
        pruned.operating_detection_settings_by_circuit
        is data.operating_detection_settings_by_circuit
    )
    assert pruned.standby_by_circuit is data.standby_by_circuit
    assert data.events == [old, recent]


def test_standard_retention_keeps_at_least_month_of_events() -> None:
    now = datetime(2026, 6, 2, tzinfo=UTC)
    event = CircuitEvent(
        timestamp=now - timedelta(days=31),
        circuit_id="fridge",
        event_type=EventType.START,
    )
    data = FeatureStoreData(
        events=[event],
        baselines={},
        alerts=[],
        nilm_signatures={},
    )

    pruned = prune_events(data, RetentionMode.STANDARD, now)

    assert pruned.events == [event]










def test_feature_store_resets_malformed_optional_sections_safely() -> None:
    restored = feature_store_data_from_dict(
        {
            "schema_version": STORAGE_VERSION,
            "weather_context_history_by_circuit": {"hvac": "not-a-list"},
            "alert_feedback": {
                "alert:v2|fridge|daily_energy_spike": {
                    "action": "expected",
                },
                "bad-feedback": "not-a-dict",
            },
            "energy_usage_by_circuit": {"fridge": "not-a-dict"},
            "nilm_appliance_assignments_by_circuit": {"mains": "not-a-list"},
            "sensitivity_by_circuit": "not-a-dict",
            "settings_recommendations": {
                "valid": {
                    "recommendation_id": "rec-hvac-daily-spike",
                    "unique_key": "hvac:daily_spike_ratio",
                    "circuit_id": "hvac",
                    "circuit_name": "HVAC",
                    "setting_key": "daily_spike_ratio",
                    "setting_label": "Daily spike ratio",
                    "current_value": 0.25,
                    "suggested_value": 0.35,
                    "unit": "ratio",
                    "feature": "daily_energy_spike_ratio",
                    "group": "energy_usage",
                    "confidence": 0.82,
                    "reason": "Recent usage is above the configured threshold.",
                    "evidence": {"observed_ratio": 0.43},
                    "apply_payload": {"daily_spike_ratio": 0.35},
                    "status": "pending",
                    "created_at": "2026-06-02T12:00:00+00:00",
                    "expires_at": "2026-07-02T12:00:00+00:00",
                    "advisor_version": 1,
                },
                "bad": {"recommendation_id": "missing-required-fields"},
            },
            "settings_recommendation_decisions": {
                "valid": {
                    "unique_key": "hvac:daily_spike_ratio",
                    "status": "denied",
                    "decided_at": "2026-06-03T12:00:00+00:00",
                    "denied_value": 0.35,
                    "evidence_fingerprint": "observed-ratio-043",
                },
                "bad": {"unique_key": "missing-required-fields"},
            },
        }
    )

    assert restored.weather_context_history_by_circuit == {}
    assert restored.energy_usage_by_circuit == {}
    assert restored.nilm_appliance_assignments_by_circuit == {}
    assert restored.alert_feedback == {
        "alert:v2|fridge|daily_energy_spike": {"action": "expected"}
    }
    assert restored.sensitivity_by_circuit == {}
    assert set(restored.settings_recommendations) == {"valid"}
    assert set(restored.settings_recommendation_decisions) == {"valid"}


def test_feature_store_round_trips_unknown_load_inventory() -> None:
    data = FeatureStoreData(
        nilm_unknown_loads_by_circuit={
            "mains": {
                "schema_version": 2,
                "unknown_load_count": 1,
                "unknown_loads": [
                    {
                        "signature_id": "on-1",
                        "component_id": "on-1",
                        "component_fingerprint": "direction=on|watts=500",
                        "on_signature_id": "on-1",
                        "on_signature_fingerprint": "direction=on|watts=500",
                        "off_signature_id": "off-1",
                        "off_signature_fingerprint": "direction=off|watts=500",
                        "signature_pair_status": "paired",
                        "signature_pair_score": 0.92,
                        "alternate_signature_pair_count": 0,
                        "matched_on_edge_count": 3,
                        "matched_off_edge_count": 3,
                        "ambiguous_edge_count": 0,
                        "likely_type": "motor",
                        "estimated_energy_today_kwh": 0.42,
                    }
                ],
            }
        }
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.nilm_unknown_loads_by_circuit == data.nilm_unknown_loads_by_circuit
    assert feature_store_data_to_dict(data)["schema_version"] == STORAGE_VERSION


def test_feature_store_round_trips_known_load_attribution_ledger() -> None:
    attribution = {
        "attribution_id": "known-load-attribution:v1|edge-1",
        "timestamp": "2026-08-12T11:42:03+00:00",
        "aggregate_edge_id": "edge-1",
        "aggregate_delta_w": 1204.0,
        "explained_delta_w": 1006.0,
        "residual_delta_w": 198.0,
        "known_circuit_ids": ["dryer"],
        "selection_method": "global_assignment",
        "compound": False,
        "magnitude_score": 0.96,
        "time_score": 0.98,
        "topology_score": 1.0,
        "total_score": 0.95,
        "time_offsets_s": [1.8],
        "topology_statuses": ["consistent"],
        "residual_edge_id": "edge-1-residual",
        "ambiguity_status": "matched",
        "rejected_candidate_summaries": [
            {
                "known_circuit_id": "water_heater",
                "reason": "topology_mismatch",
            }
        ],
        "provenance_version": 1,
        "electrical_dimension_statuses": {
            "var": "measured_subtraction",
            "va": "recomputed",
            "pf": "recomputed",
        },
    }
    data = FeatureStoreData(
        nilm_known_load_attributions_by_circuit={"mains": [attribution]}
    )

    payload = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(payload)

    assert payload["nilm_known_load_attributions_by_circuit"] == {
        "mains": [attribution]
    }
    assert restored.nilm_known_load_attributions_by_circuit == {
        "mains": [attribution]
    }


def test_feature_store_round_trips_weather_context() -> None:
    data = FeatureStoreData(
        weather_context_by_circuit={
            "hvac": {
                "status": "weather_correlated",
                "current_outdoor_temperature": 91.0,
            }
        },
        weather_context_history_by_circuit={
            "hvac": [
                {
                    "timestamp": "2026-06-02T12:00:00+00:00",
                    "temperature": 91.0,
                    "runtime_minutes": 180.0,
                    "duty_cycle_percent": 45.0,
                }
            ]
        },
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.weather_context_by_circuit == data.weather_context_by_circuit
    assert (
        restored.weather_context_history_by_circuit
        == data.weather_context_history_by_circuit
    )


def test_feature_store_round_trips_water_correlation_state() -> None:
    data = FeatureStoreData(
        rain_pump_context_by_circuit={
            "sump_pump": {
                "status": "rain_explained",
                "pump_runtime_minutes": 18.0,
            }
        },
        water_flow_context_by_circuit={
            "washer": {
                "status": "possible_flow_without_load",
                "mismatch_minutes": 14.0,
            }
        },
        water_context_history_by_circuit={
            "sump_pump": [
                {
                    "timestamp": "2026-06-10T12:00:00+00:00",
                    "rain_status": "rain_explained",
                }
            ]
        },
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.rain_pump_context_by_circuit == data.rain_pump_context_by_circuit
    assert restored.water_flow_context_by_circuit == data.water_flow_context_by_circuit
    assert (
        restored.water_context_history_by_circuit
        == data.water_context_history_by_circuit
    )


def test_feature_store_schema_eleven_round_trips_hvac_efficiency_history() -> None:
    assert STORAGE_VERSION == 11
    history = {
        "heat_pump|climate.downstairs|heating": [
            {
                "stream_id": "heat_pump|climate.downstairs|heating",
                "complete": True,
                "elapsed_minutes": 42.0,
            }
        ]
    }
    data = FeatureStoreData(
        hvac_response_history_by_stream=history,
        hvac_response_context_by_stream={
            "heat_pump|climate.downstairs|heating": {
                "selected": "context-2",
                "known": ["context-1", "context-2"],
            }
        },
        hvac_baseline_era_by_stream={
            "heat_pump|climate.downstairs|heating": "era-2"
        },
    )

    payload = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(payload)

    assert payload["schema_version"] == 11
    assert restored.hvac_response_history_by_stream == history
    assert restored.hvac_response_context_by_stream == {
        "heat_pump|climate.downstairs|heating": {
            "selected": "context-2",
            "known": ["context-1", "context-2"],
        }
    }
    assert restored.hvac_baseline_era_by_stream == {
        "heat_pump|climate.downstairs|heating": "era-2"
    }


def test_feature_store_schema_nine_round_trips_hvac_correlation_history() -> None:
    history = {
        "heat_pump": [
            {
                "thermostat_entity_id": "climate.downstairs",
                "mode": "cooling",
                "overlap_ratio": 0.9,
            }
        ]
    }
    restored = feature_store_data_from_dict(
        {
            "schema_version": 9,
            "hvac_correlation_history_by_circuit": history,
        }
    )

    assert getattr(restored, "hvac_correlation_history_by_circuit", None) == history
    assert restored.nilm_unmatched_edges_by_circuit == {}
    assert feature_store_data_to_dict(restored)[
        "hvac_correlation_history_by_circuit"
    ] == history


def test_feature_store_schema_eight_loads_with_empty_hvac_history() -> None:
    restored = feature_store_data_from_dict(
        {
            "schema_version": 8,
            "sensitivity_by_circuit": {"fridge": "quiet"},
        }
    )

    assert restored.sensitivity_by_circuit == {"fridge": "quiet"}
    assert restored.hvac_response_history_by_stream == {}
    assert restored.hvac_response_context_by_stream == {}
    assert restored.hvac_baseline_era_by_stream == {}


def test_feature_store_loads_without_contextual_baselines() -> None:
    restored = feature_store_data_from_dict({"events": []})

    assert restored.contextual_baseline_samples_by_circuit == {}
    assert restored.contextual_baselines_by_circuit == {}


def test_feature_store_round_trips_contextual_baselines() -> None:
    now = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)
    data = FeatureStoreData(
        contextual_baseline_samples_by_circuit={
            "hvac": [
                {
                    "timestamp": now.isoformat(),
                    "feature": "daily_energy_kwh",
                    "value": 8.4,
                    "context": {
                        "season": "summer",
                        "temperature_bin": "very_hot",
                    },
                    "source": "energy_usage",
                }
            ]
        },
        contextual_baselines_by_circuit={
            "hvac": {
                "daily_energy_kwh|season=summer|temperature_bin=very_hot": {
                    "feature": "daily_energy_kwh",
                    "context_fingerprint": (
                        "season=summer|temperature_bin=very_hot"
                    ),
                    "context": {
                        "season": "summer",
                        "temperature_bin": "very_hot",
                    },
                    "sample_count": 12,
                    "median": 7.8,
                    "mad": 0.9,
                    "p10": 6.4,
                    "p90": 9.2,
                    "confidence": 0.8,
                    "fallback_level": "exact_context",
                    "first_seen": "2026-06-01T00:00:00+00:00",
                    "last_seen": now.isoformat(),
                }
            }
        },
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.contextual_baseline_samples_by_circuit == (
        data.contextual_baseline_samples_by_circuit
    )
    assert restored.contextual_baselines_by_circuit == (
        data.contextual_baselines_by_circuit
    )


def test_feature_store_preserves_fractional_contextual_sample_count() -> None:
    raw = {
        "schema_version": STORAGE_VERSION,
        "events": [],
        "contextual_baselines_by_circuit": {
            "hvac": {
                "daily_energy_kwh|context:v2|season=summer": {
                    "feature": "daily_energy_kwh",
                    "context_fingerprint": "context:v2|season=summer",
                    "context": {"season": "summer"},
                    "sample_count": 1.3,
                    "median": 7.8,
                    "mad": 0.9,
                    "p10": 6.4,
                    "p90": 9.2,
                    "confidence": 0.8,
                    "fallback_level": "exact_context",
                }
            }
        },
    }

    restored = feature_store_data_from_dict(raw)

    assert restored.contextual_baselines_by_circuit["hvac"][
        "daily_energy_kwh|context:v2|season=summer"
    ]["sample_count"] == 1.3


def test_feature_store_drops_nonfinite_contextual_sample_count() -> None:
    raw = {
        "events": [],
        "contextual_baselines_by_circuit": {
            "hvac": {
                "daily_energy_kwh|season=summer": {
                    "feature": "daily_energy_kwh",
                    "context_fingerprint": "season=summer",
                    "context": {"season": "summer"},
                    "sample_count": "nan",
                    "median": 7.8,
                    "mad": 0.9,
                    "p10": 6.4,
                    "p90": 9.2,
                    "confidence": 0.8,
                    "fallback_level": "exact_context",
                }
            }
        },
    }

    restored = feature_store_data_from_dict(raw)

    assert restored.contextual_baselines_by_circuit == {}


def test_prune_events_prunes_contextual_samples_and_enforces_cap() -> None:
    now = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)
    samples = [
        {
            "timestamp": (now - timedelta(days=day)).isoformat(),
            "feature": "daily_energy_kwh",
            "value": float(day),
            "context": {"season": "summer"},
        }
        for day in range(20, -1, -1)
    ]
    data = FeatureStoreData(
        contextual_baseline_samples_by_circuit={"hvac": samples},
        contextual_baselines_by_circuit={"hvac": {"old": {"feature": "x"}}},
    )

    pruned = prune_events(
        data,
        RetentionMode.LIGHTWEIGHT,
        now,
        contextual_sample_cap_per_circuit=5,
    )

    retained = pruned.contextual_baseline_samples_by_circuit["hvac"]
    assert len(retained) == 5
    assert [sample["value"] for sample in retained] == [4.0, 3.0, 2.0, 1.0, 0.0]
    assert (
        pruned.contextual_baselines_by_circuit
        is data.contextual_baselines_by_circuit
    )


def test_prune_events_caps_contextual_stats_per_feature_by_strength() -> None:
    now = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)

    def stats_payload(
        key: str,
        *,
        feature: str = "daily_energy_kwh",
        sample_count: int,
        last_seen: datetime,
    ) -> tuple[str, dict[str, object]]:
        context = dict(part.split("=", 1) for part in key.split("|"))
        return (
            f"{feature}|{key}",
            {
                "feature": feature,
                "context_fingerprint": key,
                "context": context,
                "sample_count": sample_count,
                "median": 8.0,
                "mad": 0.5,
                "p10": 7.0,
                "p90": 9.0,
                "confidence": 0.8,
                "fallback_level": "exact_context",
                "first_seen": (last_seen - timedelta(days=7)).isoformat(),
                "last_seen": last_seen.isoformat(),
            },
        )

    weak_key, weak_stats = stats_payload(
        "season=summer|temperature_bin=warm",
        sample_count=3,
        last_seen=now,
    )
    strong_key, strong_stats = stats_payload(
        "season=summer|temperature_bin=hot",
        sample_count=12,
        last_seen=now - timedelta(days=2),
    )
    recent_tie_key, recent_tie_stats = stats_payload(
        "season=summer|temperature_bin=mild",
        sample_count=12,
        last_seen=now,
    )
    demand_key, demand_stats = stats_payload(
        "season=summer|time_of_day=afternoon",
        feature="demand_peak_w",
        sample_count=2,
        last_seen=now,
    )
    data = FeatureStoreData(
        contextual_baselines_by_circuit={
            "hvac": {
                weak_key: weak_stats,
                strong_key: strong_stats,
                recent_tie_key: recent_tie_stats,
                demand_key: demand_stats,
            }
        }
    )

    pruned = prune_events(
        data,
        RetentionMode.LIGHTWEIGHT,
        now,
        contextual_bucket_cap_per_feature=2,
    )

    assert set(pruned.contextual_baselines_by_circuit["hvac"]) == {
        recent_tie_key,
        strong_key,
        demand_key,
    }


def test_feature_store_drops_malformed_contextual_baseline_entries() -> None:
    restored = feature_store_data_from_dict(
        {
            "schema_version": STORAGE_VERSION,
            "contextual_baseline_samples_by_circuit": {
                "hvac": [
                    {
                        "timestamp": "not-a-date",
                        "feature": "daily_energy_kwh",
                        "value": "bad",
                        "context": [],
                    },
                    {
                        "timestamp": "2026-06-17T12:00:00+00:00",
                        "feature": "daily_energy_kwh",
                        "value": 8.4,
                        "context": {"season": "summer"},
                    },
                ]
            },
            "contextual_baselines_by_circuit": {
                "hvac": {
                    "bad": [],
                    "good": {
                        "feature": "daily_energy_kwh",
                        "context_fingerprint": "context:v2|season=summer",
                        "context": {"season": "summer"},
                        "sample_count": 7,
                        "median": 8.0,
                        "mad": 1.0,
                        "p10": 6.0,
                        "p90": 10.0,
                        "confidence": 0.8,
                    },
                }
            },
        }
    )

    assert restored.contextual_baseline_samples_by_circuit == {
        "hvac": [
            {
                "timestamp": "2026-06-17T12:00:00+00:00",
                "feature": "daily_energy_kwh",
                "value": 8.4,
                "context": {"season": "summer"},
            }
        ]
    }
    assert list(restored.contextual_baselines_by_circuit["hvac"]) == ["good"]


def test_event_round_trip_serialization_uses_current_shape() -> None:
    event = CircuitEvent(
        timestamp=datetime(2026, 6, 2, 12, 0, tzinfo=UTC),
        circuit_id="fridge",
        event_type=EventType.VOLTAGE_SAG,
        severity=Severity.WARNING,
        features={"startup_power_w": 412.4, "voltage_drop_ratio": 0.12},
    )

    raw = event_to_dict(event)
    restored = event_from_dict(raw)

    assert raw == {
        "timestamp": "2026-06-02T12:00:00+00:00",
        "circuit_id": "fridge",
        "event_type": "voltage_sag",
        "severity": "warning",
        "features": {"startup_power_w": 412.4, "voltage_drop_ratio": 0.12},
    }
    assert restored == event
    assert isinstance(restored.features, MappingProxyType)


def test_baseline_and_alert_serialization_are_json_safe() -> None:
    baseline = BaselineStats(
        feature="cycle_duration_s",
        sample_count=15,
        median=360.0,
        mad=12.0,
        p10=330.0,
        p90=390.0,
        confidence=1.0,
    )
    alert = AlertEvidence(
        timestamp=datetime(2026, 6, 2, 12, 30, tzinfo=UTC),
        circuit_id="fridge",
        severity=Severity.WARNING,
        message="Possible issue",
        event_type=EventType.STEADY_WINDOW,
        features={"cycle_duration_s": 2.4},
        feature="cycle_duration_s",
        value_metric="reactive_to_real_ratio",
        observed_value=420.0,
        baseline_value=360.0,
        change_ratio=0.1667,
        repeated_count=3,
        first_seen=datetime(2026, 6, 2, 10, 30, tzinfo=UTC),
        last_seen=datetime(2026, 6, 2, 12, 30, tzinfo=UTC),
    )

    baseline_raw = baseline_to_dict(baseline)
    alert_raw = alert_to_dict(alert)

    assert baseline_from_dict(baseline_raw) == baseline
    assert alert_from_dict(alert_raw) == alert
    assert alert_raw["value_metric"] == "reactive_to_real_ratio"
    assert alert_raw["features"] == {"cycle_duration_s": 2.4}
    assert isinstance(alert_raw["features"], dict)


def test_feature_store_round_trips_user_experience_state() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    data = FeatureStoreData(
        sensitivity_by_circuit={"fridge": "quiet"},
        maintenance_by_circuit={
            "fridge": {
                "active": True,
                "note": "Cleaned coils",
                "started_at": now.isoformat(),
                "relearn_on_end": True,
            }
        },
        alert_feedback={
            "fridge:reactive_power": {
                "action": "expected",
                "alert_id": "alert-1",
                "created_at": now.isoformat(),
                "change_ratio": 0.42,
            }
        },
        energy_usage_settings_by_circuit={
            "fridge": {"window_days": 14, "daily_spike_ratio": 0.2}
        },
        energy_goal_settings_by_circuit={
            "fridge": {"daily_goal_kwh": 12.0, "goal_alert_ratio": 1.0}
        },
        activity_alert_settings_by_circuit={
            "fridge": {"max_active_minutes": 45.0, "max_idle_minutes": 120.0}
        },
        billing_settings_by_circuit={
            "fridge": {
                "cycle_start_day": 15,
                "budget_kwh": 300.0,
                "budget_alert_ratio": 0.9,
            }
        },
        billing_by_circuit={
            "fridge": {
                "cycle_start": "2026-05-15",
                "cycle_end": "2026-06-15",
                "cycle_usage_kwh": 42.0,
                "last_energy_kwh": 112.5,
                "last_sample_at": now.isoformat(),
            }
        },
        cost_settings_by_circuit={
            "fridge": {
                "cycle_start_day": 1,
                "default_rate_per_kwh": 0.2,
                "tou_rate_per_kwh": 0.3,
                "tou_start": "17:00",
                "tou_end": "21:00",
                "tou_weekdays": "0,1,2,3,4",
                "tou_name": "Peak",
            }
        },
        cost_by_circuit={
            "fridge": {
                "cycle_start": "2026-06-01",
                "cycle_end": "2026-07-01",
                "cycle_cost": 18.0,
                "last_energy_kwh": 112.5,
                "last_sample_at": now.isoformat(),
            }
        },
        demand_settings_by_circuit={
            "hvac": {"window_minutes": 15, "demand_limit_w": 4500.0}
        },
        capacity_settings_by_circuit={
            "ev": {"breaker_amps": 40.0, "warning_ratio": 0.8}
        },
        utility_comparison_settings_by_circuit={
            "mains": {
                "utility_energy_entity": "sensor.opower_current_bill_usage",
                "measured_energy_entities": ["sensor.panel_import_energy"],
                "tolerance_percent": 10.0,
            }
        },
        standby_settings_by_circuit={
            "office": {
                "window_hours": 24,
                "standby_threshold_w": 8.0,
                "always_on_alert_w": 25.0,
            }
        },
        standby_by_circuit={
            "office": {
                "standby_sample_format": "1m-min-v1",
                "samples": [
                    {
                        "timestamp": now.isoformat(),
                        "real_power_w": 6.0,
                        "sample_count": 4,
                    }
                ],
            }
        },
        operating_detection_settings_by_circuit={
            "fridge": {
                "operating_on_threshold_w": 25.0,
                "operating_off_threshold_w": 10.0,
                "operating_on_dwell_seconds": 10.0,
                "operating_off_dwell_seconds": 45.0,
                "operating_merge_gap_seconds": 90.0,
            }
        },
        demand_by_circuit={
            "hvac": {
                "capacity_current_sample_format": "5m-max-v1",
                "capacity_current_samples": [
                    {
                        "timestamp": now.isoformat(),
                        "current_amps": 28.0,
                        "sample_count": 4,
                    }
                ],
                "samples": [{"timestamp": now.isoformat(), "real_power_w": 3200.0}],
                "daily_peaks": [{"date": "2026-06-02", "peak_demand_w": 3200.0}],
            }
        },
        nilm_signatures={
            "mains": [
                {
                    "signature_id": "on-1",
                    "review_state": "expected",
                    "user_label": "Microwave",
                }
            ]
        },
        energy_usage_by_circuit={
            "fridge": {
                "last_energy_kwh": 112.5,
                "last_sample_at": now.isoformat(),
                "days": [{"date": "2026-06-02", "usage_kwh": 8.5}],
            }
        },
        dashboard_status={
            "entry_id": "entry-1",
            "dashboard_path": "/circuitsetup-energy-analyzer",
            "title": "CircuitSetup Energy Analyzer",
            "layout": "standard",
            "action": "created",
        },
    )

    raw = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(raw)

    assert restored.sensitivity_by_circuit == {"fridge": "quiet"}
    assert restored.maintenance_by_circuit["fridge"]["note"] == "Cleaned coils"
    assert restored.alert_feedback["fridge:reactive_power"]["action"] == "expected"
    assert restored.energy_usage_settings_by_circuit["fridge"] == {
        "window_days": 14,
        "daily_spike_ratio": 0.2,
    }
    assert restored.energy_goal_settings_by_circuit["fridge"] == {
        "daily_goal_kwh": 12.0,
        "goal_alert_ratio": 1.0,
    }
    assert restored.activity_alert_settings_by_circuit["fridge"] == {
        "max_active_minutes": 45.0,
        "max_idle_minutes": 120.0,
    }
    assert restored.billing_settings_by_circuit["fridge"] == {
        "cycle_start_day": 15,
        "budget_kwh": 300.0,
        "budget_alert_ratio": 0.9,
    }
    assert restored.billing_by_circuit["fridge"]["cycle_usage_kwh"] == 42.0
    assert restored.cost_settings_by_circuit["fridge"] == {
        "cycle_start_day": 1,
        "default_rate_per_kwh": 0.2,
        "tou_rate_per_kwh": 0.3,
        "tou_start": "17:00",
        "tou_end": "21:00",
        "tou_weekdays": "0,1,2,3,4",
        "tou_name": "Peak",
    }
    assert restored.cost_by_circuit["fridge"]["cycle_cost"] == 18.0
    assert restored.demand_settings_by_circuit["hvac"] == {
        "window_minutes": 15,
        "demand_limit_w": 4500.0,
    }
    assert restored.demand_by_circuit["hvac"]["daily_peaks"] == [
        {"date": "2026-06-02", "peak_demand_w": 3200.0}
    ]
    assert restored.demand_by_circuit["hvac"][
        "capacity_current_sample_format"
    ] == "5m-max-v1"
    assert restored.demand_by_circuit["hvac"]["capacity_current_samples"] == [
        {
            "timestamp": now.isoformat(),
            "current_amps": 28.0,
            "sample_count": 4,
        }
    ]
    assert restored.capacity_settings_by_circuit["ev"] == {
        "breaker_amps": 40.0,
        "warning_ratio": 0.8,
    }
    assert restored.utility_comparison_settings_by_circuit["mains"] == {
        "utility_energy_entity": "sensor.opower_current_bill_usage",
        "measured_energy_entities": ["sensor.panel_import_energy"],
        "tolerance_percent": 10.0,
    }
    assert restored.standby_settings_by_circuit["office"] == {
        "window_hours": 24,
        "standby_threshold_w": 8.0,
        "always_on_alert_w": 25.0,
    }
    assert restored.standby_by_circuit["office"] == {
        "standby_sample_format": "1m-min-v1",
        "samples": [
            {
                "timestamp": now.isoformat(),
                "real_power_w": 6.0,
                "sample_count": 4,
            }
        ],
    }
    assert restored.operating_detection_settings_by_circuit["fridge"] == {
        "operating_on_threshold_w": 25.0,
        "operating_off_threshold_w": 10.0,
        "operating_on_dwell_seconds": 10.0,
        "operating_off_dwell_seconds": 45.0,
        "operating_merge_gap_seconds": 90.0,
    }
    assert restored.nilm_signatures["mains"][0]["review_state"] == "expected"
    assert restored.energy_usage_by_circuit["fridge"]["days"] == [
        {"date": "2026-06-02", "usage_kwh": 8.5}
    ]
    assert restored.dashboard_status == {
        "entry_id": "entry-1",
        "dashboard_path": "/circuitsetup-energy-analyzer",
        "title": "CircuitSetup Energy Analyzer",
        "layout": "standard",
        "action": "created",
    }


def test_feature_store_round_trips_fingerprint_alert_feedback() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    expires_at = now + timedelta(days=90)
    fingerprint = (
        "fridge|daily_energy_spike|sources=energy|observed=2.5-3.0|"
        "baseline=2.0-2.5|ratio=25-50pct"
    )
    data = FeatureStoreData(
        alert_feedback={
            fingerprint: {
                "fingerprint": fingerprint,
                "status": "expected",
                "action": "expected",
                "source_alert_id": "alert-1",
                "alert_id": "alert-1",
                "decided_at": now.isoformat(),
                "created_at": now.isoformat(),
                "expires_at": expires_at.isoformat(),
                "last_seen": now.isoformat(),
                "circuit_id": "fridge",
                "feature": "daily_energy_spike",
                "evidence_count": 2,
                "note": "Vacation schedule",
            }
        }
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.alert_feedback[fingerprint] == data.alert_feedback[fingerprint]


def test_feature_store_round_trips_nilm_label_intervals() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    interval = {
        "interval_id": "mains-dishwasher-20260602T120000Z",
        "mains_circuit_id": "mains",
        "appliance_id": "dishwasher",
        "label": "Dishwasher",
        "start": now.isoformat(),
        "end": (now + timedelta(minutes=45)).isoformat(),
        "source": "manual",
        "confidence": 1.0,
        "mains_entity_id": "sensor.mains_power",
        "ground_truth_entity_id": "sensor.dishwasher_power",
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    data = FeatureStoreData(
        nilm_label_intervals_by_circuit={"mains": [interval]},
    )

    raw = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(raw)

    assert raw["nilm_label_intervals_by_circuit"] == {"mains": [interval]}
    assert restored.nilm_label_intervals_by_circuit == {"mains": [interval]}


@pytest.mark.parametrize("reverse", [False, True])
def test_nilm_history_repairs_shared_shutoffs_on_load(reverse: bool) -> None:
    original = {
        "session_id": "original", "on_edge_id": "a", "off_edge_id": "x",
        "start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:20:00+00:00",
        "pairing_confidence": 0.85,
    }
    replay = {
        **original, "session_id": "replay", "on_edge_id": "b", "off_edge_id": " x ",
        "start": "2026-01-01T00:15:00+00:00", "pairing_confidence": 0.6,
    }
    reviewed = {
        **replay, "session_id": "reviewed", "on_edge_id": "c", "off_edge_id": "y",
        "assignment_id": "pump",
    }
    stronger = {
        **original, "session_id": "stronger", "on_edge_id": "d", "off_edge_id": "y",
        "assignment_id": "pump",
    }
    measured = {
        **replay, "session_id": "measured", "on_edge_id": "e", "off_edge_id": "z",
        "energy_source": "residual_trace_measured", "measured_energy_kwh": 0.05,
    }
    fallback = {
        **original, "session_id": "fallback", "on_edge_id": "f", "off_edge_id": "z",
        "energy_source": "transition_fallback", "estimated_energy_kwh": 0.2,
    }
    rows = [original, replay, reviewed, stronger, measured, fallback]
    if reverse:
        rows.reverse()
    restored = feature_store_data_from_dict({
        "nilm_appliance_assignments_by_circuit": {
            "mains": [{"assignment_id": "pump", "confirmed_session_ids": ["reviewed"]}]
        },
        "nilm_session_history_by_circuit": {"mains": rows, "other": [replay]},
    })
    history = restored.nilm_session_history_by_circuit
    assert {s["session_id"] for s in history["mains"]} == {
        "original", "reviewed", "measured",
    }
    assert sum(s.get("measured_energy_kwh", 0) for s in history["mains"]) == 0.05
    assert [s["session_id"] for s in history["other"]] == ["replay"]


def test_feature_store_round_trips_nilm_session_history() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    session = {
        "session_id": "session-dishwasher",
        "mains_circuit_id": "mains",
        "signature_fingerprint": "signature_1",
        "on_edge_id": "edge-on",
        "off_edge_id": "edge-off",
        "start": now.isoformat(),
        "end": (now + timedelta(minutes=45)).isoformat(),
        "duration_seconds": 2700.0,
        "median_power_w": 820.0,
        "estimated_energy_kwh": 0.615,
        "confidence": 0.9,
        "overlap_count": 0,
        "ambiguous": False,
        "alternate_match_count": 0,
        "known_load_masked": False,
        "known_load_confidence": None,
        "assignment_id": "assignment-dishwasher",
    }
    data = FeatureStoreData(
        nilm_session_history_by_circuit={"mains": [session]},
    )

    raw = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(raw)

    assert raw["nilm_session_history_by_circuit"] == {"mains": [session]}
    expected_session = {
        key: value for key, value in session.items() if key != "confidence"
    }
    assert restored.nilm_session_history_by_circuit == {
        "mains": [
            {
                **expected_session,
                "pairing_confidence": 0.9,
                "confidence_kind": "pairing_confidence",
                "confidence_semantics_version": NILM_CONFIDENCE_SEMANTICS_VERSION,
            }
        ]
    }


def test_feature_store_bounds_nilm_session_history_during_deserialization() -> None:
    """Persisted history is bounded and identities sanitized before materialization."""

    max_rows = 2_000
    max_chars = 256
    rows = [
        {
            "session_id": f"session-{index}",
            "on_edge_id": f"edge-{index}",
            "start": "2026-08-10T00:00:00+00:00",
            "end": "2026-08-10T00:05:00+00:00",
        }
        for index in range(max_rows + 2)
    ]
    rows[0]["session_id"] = "x" * (max_chars + 1)
    rows[1]["on_edge_id"] = "é" * max_chars

    restored = feature_store_data_from_dict(
        {"nilm_session_history_by_circuit": {"mains": rows}}
    )

    retained = restored.nilm_session_history_by_circuit["mains"]
    assert len(retained) == max_rows
    assert retained[-1]["session_id"] == f"session-{max_rows - 1}"
    assert "session_id" not in retained[0]
    assert "on_edge_id" not in retained[1]
    ingress = restored.nilm_session_history_ingress_by_circuit["mains"]
    assert ingress["source_count_before_ingress"] == max_rows
    assert ingress["was_truncated"] is True
    assert ingress["identity_aliases_complete"] is False


def test_feature_store_rejects_non_utf8_session_scalars_without_raising() -> None:
    """A direct caller cannot make the ingress encoder throw on a surrogate."""

    restored = feature_store_data_from_dict(
        {
            "nilm_session_history_by_circuit": {
                "mains": [
                    {
                        "session_id": "\ud800",
                        "mains_circuit_id": "\ud800",
                        "signature_fingerprint": "\ud800",
                        "on_edge_id": "\ud800",
                        "start": "\ud800",
                    }
                ]
            }
        }
    )

    assert restored.nilm_session_history_by_circuit["mains"] == [{}]
    assert restored.nilm_session_history_ingress_by_circuit["mains"][
        "identity_aliases_complete"
    ] is False


def test_feature_store_projects_nilm_session_rows_to_canonical_scalars() -> None:
    """Hydration keeps the supported serializer payload but drops raw nesting."""
    from custom_components.circuitsetup_energy_analyzer.nilm import (
        NilmSession,
        nilm_session_to_dict,
    )

    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    canonical = nilm_session_to_dict(
        NilmSession(
            session_id="session-a",
            mains_circuit_id="mains",
            signature_fingerprint="revision=2|load-a",
            on_edge_id="on-a",
            off_edge_id="off-a",
            start=now,
            end=now + timedelta(minutes=30),
            duration_seconds=1800.0,
            median_power_w=820.0,
            estimated_energy_kwh=0.41,
            confidence=0.8,
            overlap_count=1,
            ambiguous=False,
            alternate_match_count=0,
            known_load_masked=False,
            known_load_confidence=0.9,
            assignment_id="assignment-a",
            on_delta_w=820.0,
            off_delta_w=-820.0,
            on_delta_var=20.0,
            off_delta_var=-20.0,
            plateau_power_w=800.0,
            measured_energy_kwh=0.4,
            power_coverage=0.95,
            intermediate_transition_count=2,
            energy_source="residual_trace_measured",
            energy_estimate_confidence=0.92,
            covered_duration_seconds=1710.0,
            longest_trace_gap_seconds=15.0,
            pre_context_coverage=True,
            post_context_coverage=True,
            known_source_coverage_min=1.0,
            known_source_coverage_time_weighted=1.0,
            trace_point_cap_truncated=False,
            trace_started_at=now - timedelta(seconds=30),
            trace_ended_at=now + timedelta(minutes=30, seconds=30),
            stale_subtraction_prevented_count=2,
            partial_residual_point_count=3,
            negative_residual_point_count=1,
            trace_point_cap_truncation_count=4,
        )
    )
    assert "confidence" not in canonical
    forward = {
        **canonical,
        "raw_nested": {"items": ["unbounded", {"still": "raw"}]},
        "raw_order_a": [1, 2, 3],
    }
    reverse = {
        "raw_order_a": [1, 2, 3],
        "raw_nested": {"items": ["unbounded", {"still": "raw"}]},
        **canonical,
    }

    restored_forward = feature_store_data_from_dict(
        {"nilm_session_history_by_circuit": {"mains": [forward]}}
    )
    restored_reverse = feature_store_data_from_dict(
        {"nilm_session_history_by_circuit": {"mains": [reverse]}}
    )

    canonical.pop("confidence", None)
    assert restored_forward.nilm_session_history_by_circuit["mains"] == [canonical]
    assert restored_reverse.nilm_session_history_by_circuit["mains"] == [canonical]
    assert list(restored_forward.nilm_session_history_by_circuit["mains"][0]) == list(
        canonical
    )
    assert list(restored_reverse.nilm_session_history_by_circuit["mains"][0]) == list(
        canonical
    )
    assert (
        restored_forward.nilm_session_history_ingress_by_circuit["mains"][
            "unknown_field_count"
        ]
        == 2
    )


def test_feature_store_round_trips_bounded_nilm_ambiguity_candidates() -> None:
    """Closed ambiguous sessions retain only their compact audit evidence."""
    from custom_components.circuitsetup_energy_analyzer.nilm import (
        NilmAmbiguityCandidateSummary,
        NilmSession,
        nilm_session_to_dict,
    )

    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    candidates = (
        NilmAmbiguityCandidateSummary(
            candidate_id="candidate-low",
            candidate_kind="assignment",
            signature_fingerprint="signature-low",
            assignment_id="assignment-low",
            edge_id=None,
            total_score=0.7,
            score_margin_from_best=0.25,
            reason_code="assignment_candidate_conflict",
        ),
        NilmAmbiguityCandidateSummary(
            candidate_id="candidate-best",
            candidate_kind="assignment",
            signature_fingerprint="signature-best",
            assignment_id="assignment-best",
            edge_id=None,
            total_score=0.95,
            score_margin_from_best=0.0,
            reason_code="assignment_candidate_conflict",
        ),
        NilmAmbiguityCandidateSummary(
            candidate_id="candidate-middle",
            candidate_kind="assignment",
            signature_fingerprint="signature-middle",
            assignment_id="assignment-middle",
            edge_id=None,
            total_score=0.92,
            score_margin_from_best=0.03,
            reason_code="assignment_candidate_conflict",
        ),
        NilmAmbiguityCandidateSummary(
            candidate_id="candidate-other",
            candidate_kind="assignment",
            signature_fingerprint="signature-other",
            assignment_id="assignment-other",
            edge_id=None,
            total_score=0.9,
            score_margin_from_best=0.05,
            reason_code="assignment_candidate_conflict",
        ),
    )
    canonical = nilm_session_to_dict(
        NilmSession(
            session_id="ambiguous-session",
            mains_circuit_id="mains",
            signature_fingerprint="signature-best",
            on_edge_id="on-edge",
            off_edge_id="off-edge",
            start=now,
            end=now + timedelta(minutes=5),
            duration_seconds=300.0,
            median_power_w=500.0,
            estimated_energy_kwh=0.042,
            confidence=0.9,
            ambiguous=True,
            ambiguity_candidates=candidates,
        )
    )
    assert "confidence" not in canonical

    restored = feature_store_data_from_dict(
        {"nilm_session_history_by_circuit": {"mains": [canonical]}}
    )

    assert [
        candidate["candidate_id"] for candidate in canonical["ambiguity_candidates"]
    ] == ["candidate-best", "candidate-middle", "candidate-other"]
    canonical.pop("confidence", None)
    assert restored.nilm_session_history_by_circuit["mains"] == [canonical]


def test_feature_store_migrates_legacy_session_energy_to_public_scalar() -> None:
    """Legacy runtime rows retain energy through the canonical public field."""

    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    legacy = {
        "session_id": "legacy-session-a",
        "mains_circuit_id": "mains",
        "signature_fingerprint": "signature-a",
        "on_edge_id": "on-a",
        "off_edge_id": "off-a",
        "start": now.isoformat(),
        "end": (now + timedelta(minutes=5)).isoformat(),
        "energy_kwh": 0.125,
        "confidence": 0.8,
    }

    restored = feature_store_data_from_dict(
        {"nilm_session_history_by_circuit": {"mains": [legacy]}}
    )

    row = restored.nilm_session_history_by_circuit["mains"][0]
    assert row["estimated_energy_kwh"] == pytest.approx(0.125)
    assert "energy_kwh" not in row
    assert "mains" not in restored.nilm_session_history_ingress_by_circuit


def test_feature_store_keeps_only_complete_bounded_duration_close_records() -> None:
    """Private duration restoration data is all-or-nothing at hydration."""
    now = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    valid_close = {
        "session_id": "closed-a",
        "off_edge_id": "off-a",
        "end": (now + timedelta(minutes=5)).isoformat(),
        "duration_seconds": 300.0,
        "estimated_energy_kwh": 0.5,
        "confidence": 0.8,
        "ambiguous": False,
        "alternate_match_count": 0,
        "ambiguity_candidates": [
            {
                "candidate_id": "stop-boundary-early",
                "candidate_kind": "stop_boundary",
                "signature_fingerprint": "signature-a",
                "assignment_id": "dryer",
                "edge_id": "off-a",
                "total_score": 0.9,
                "score_margin_from_best": 0.0,
                "reason_code": "stop_boundary_conflict",
            }
        ],
    }
    base = {
        "mains_circuit_id": "mains",
        "signature_fingerprint": "signature-a",
        "start": now.isoformat(),
    }
    restored = feature_store_data_from_dict(
        {
            "nilm_session_history_by_circuit": {
                "mains": [
                    {
                        **base,
                        "session_id": "open-a",
                        "_duration_bound_close": valid_close,
                    },
                    {
                        **base,
                        "session_id": "open-partial",
                        "_duration_bound_close": {"session_id": "closed-partial"},
                    },
                    {
                        **base,
                        "session_id": "open-nested",
                        "_duration_bound_close": {
                            **valid_close,
                            "end": {"not": "a scalar"},
                        },
                    },
                ]
            }
        }
    )

    rows = restored.nilm_session_history_by_circuit["mains"]
    assert rows[0]["_duration_bound_close"] == valid_close
    assert "_duration_bound_close" not in rows[1]
    assert "_duration_bound_close" not in rows[2]
    assert restored.nilm_session_history_ingress_by_circuit["mains"][
        "duration_bound_close_incomplete"
    ] is True


def test_feature_store_round_trips_nilm_appliance_assignments() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    assignment = {
        "assignment_id": "assignment-dishwasher",
        "appliance_key": "nilm:assignment-dishwasher",
        "appliance_id": "dishwasher",
        "display_name": "Dishwasher",
        "appliance_profile": "dishwasher",
        "mains_circuit_id": "mains",
        "signature_fingerprints": ["signature_1"],
        "session_ids": ["session_1"],
        "label_interval_ids": ["label-1"],
        "lifecycle_state": "assigned",
        "confidence": 0.9,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "created_device": False,
        "publish_entities": False,
    }
    data = FeatureStoreData(
        nilm_appliance_assignments_by_circuit={"mains": [assignment]},
    )

    raw = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(raw)

    assert raw["nilm_appliance_assignments_by_circuit"] == {"mains": [assignment]}
    expected_assignment = {
        key: value for key, value in assignment.items() if key != "confidence"
    }
    assert restored.nilm_appliance_assignments_by_circuit == {
        "mains": [
            {
                **expected_assignment,
                "confidence_semantics_version": NILM_CONFIDENCE_SEMANTICS_VERSION,
            }
        ]
    }


def test_feature_store_round_trips_multistate_nilm_assignment_and_session() -> None:
    """Assignments retain models while session history keeps its public schema."""
    assignment = {
        "assignment_id": "assignment-dryer",
        "model_schema_version": 2,
        "model_kind": "multi_state",
        "power_states_w": [0.0, 120.0, 820.0],
        "states": [
            {"id": "off", "kind": "off", "power_w": 0.0, "spread_w": 0.0},
            {"id": "active_1", "kind": "active", "power_w": 120.0, "spread_w": 4.0},
            {"id": "active_2", "kind": "active", "power_w": 820.0, "spread_w": 9.0},
        ],
        "transition_prototypes": [{
            "id": "assignment-dryer:state_up:active_1->active_2",
            "kind": "state_up",
            "direction": "on",
            "from_state_id": "active_1",
            "to_state_id": "active_2",
            "from_state_w": 120.0,
            "to_state_w": 820.0,
            "delta_w": 700.0,
            "spread_w": 12.0,
            "sample_count": 4,
        }],
        "state_dwell_profiles": {
            "active_1": {"median_seconds": 120.0, "effective_support": 5.0},
        },
    }
    session = {
        "session_id": "dryer-session",
        "assignment_id": "assignment-dryer",
        "state_path": [{
            "state_id": "active_1",
            "started_at": "2026-06-02T12:00:00+00:00",
            "power_w": 120.0,
        }],
        "state_dwell_seconds": {"active_1": 120.0},
        "time_weighted_mean_power_w": 120.0,
    }
    data = FeatureStoreData(
        nilm_appliance_assignments_by_circuit={"mains": [assignment]},
        nilm_session_history_by_circuit={"mains": [session]},
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.nilm_appliance_assignments_by_circuit == {"mains": [assignment]}
    assert restored.nilm_session_history_by_circuit == {
        "mains": [
            {
                "session_id": "dryer-session",
                "assignment_id": "assignment-dryer",
            }
        ]
    }


def test_feature_store_persists_canonical_nilm_identity_with_session_history() -> None:
    assignment = {
        "assignment_id": "assignment-dishwasher",
        "appliance_key": "nilm:assignment-dishwasher",
        "appliance_id": "dishwasher",
        "display_name": "Kitchen Dishwasher",
        "session_ids": ["session-1"],
        "confirmed_session_ids": ["session-1"],
        "last_validation": "correct",
    }
    session = {
        "session_id": "session-1",
        "assignment_id": "assignment-dishwasher",
        "start": "2026-06-02T10:00:00+00:00",
        "end": "2026-06-02T10:30:00+00:00",
    }
    data = FeatureStoreData(
        nilm_appliance_assignments_by_circuit={"mains": [assignment]},
        nilm_session_history_by_circuit={"mains": [session]},
    )

    raw = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(raw)
    restored_assignment = restored.nilm_appliance_assignments_by_circuit["mains"][0]

    assert raw["nilm_appliance_assignments_by_circuit"]["mains"][0][
        "appliance_key"
    ] == "nilm:assignment-dishwasher"
    assert restored_assignment["appliance_key"] == "nilm:assignment-dishwasher"
    assert restored_assignment["display_name"] == "Kitchen Dishwasher"
    assert restored_assignment["confirmed_session_ids"] == ["session-1"]
    assert restored.nilm_session_history_by_circuit == {"mains": [session]}




def test_feature_store_preserves_settings_recommendations() -> None:
    raw = {
        "settings_recommendations": {
            "rec-hvac-daily-spike": {
                "recommendation_id": "rec-hvac-daily-spike",
                "unique_key": "hvac:daily_spike_ratio",
                "circuit_id": "hvac",
                "circuit_name": "HVAC",
                "setting_key": "daily_spike_ratio",
                "setting_label": "Daily spike ratio",
                "current_value": 0.25,
                "suggested_value": 0.35,
                "unit": "ratio",
                "feature": "daily_energy_spike_ratio",
                "group": "energy_usage",
                "confidence": 0.82,
                "reason": "Recent usage is above the configured threshold.",
                "evidence": {"observed_ratio": 0.43, "sample_days": 14},
                "apply_payload": {"daily_spike_ratio": 0.35},
                "status": "pending",
                "created_at": "2026-06-02T12:00:00+00:00",
                "expires_at": "2026-07-02T12:00:00+00:00",
                "advisor_version": 1,
            }
        },
        "settings_recommendation_decisions": {
            "hvac:daily_spike_ratio": {
                "unique_key": "hvac:daily_spike_ratio",
                "status": "denied",
                "decided_at": "2026-06-03T12:00:00+00:00",
                "denied_value": 0.35,
                "evidence_fingerprint": "observed-ratio-043",
            }
        },
        "settings_recommendation_notification_episode_key": [
            [
                "rec-hvac-daily-spike",
                "hvac",
                "daily_spike_ratio",
                "0.25",
                "0.35",
                "[('daily_spike_ratio', 0.35)]",
                "Recent usage is above the configured threshold.",
                "(('observed_ratio', 0.43), ('sample_days', 14))",
            ]
        ],
    }

    restored = feature_store_data_from_dict(raw)
    serialized = feature_store_data_to_dict(restored)

    expected_recommendations = {
        key: dict(value) for key, value in raw["settings_recommendations"].items()
    }
    expected_recommendations["rec-hvac-daily-spike"]["setting_label"] = (
        "Daily Spike Ratio"
    )
    assert serialized["settings_recommendations"] == expected_recommendations
    assert (
        serialized["settings_recommendation_decisions"]
        == raw["settings_recommendation_decisions"]
    )
    assert (
        serialized["settings_recommendation_notification_episode_key"]
        == raw["settings_recommendation_notification_episode_key"]
    )


def test_feature_store_preserves_mains_power_quality_settings() -> None:
    data = FeatureStoreData(
        mains_power_quality_settings_by_circuit={
            "mains": {
                "voltage_sag_ratio": 0.09,
                "voltage_swell_ratio": 0.1,
                "frequency_drop_hz": 0.7,
                "frequency_spike_hz": 0.8,
                "voltage_imbalance_ratio": 0.04,
            }
        }
    )

    raw = feature_store_data_to_dict(data)
    restored = feature_store_data_from_dict(raw)

    assert raw["mains_power_quality_settings_by_circuit"] == {
        "mains": {
            "voltage_sag_ratio": 0.09,
            "voltage_swell_ratio": 0.1,
            "frequency_drop_hz": 0.7,
            "frequency_spike_hz": 0.8,
            "voltage_imbalance_ratio": 0.04,
        }
    }
    assert restored.mains_power_quality_settings_by_circuit == {
        "mains": {
            "voltage_sag_ratio": 0.09,
            "voltage_swell_ratio": 0.1,
            "frequency_drop_hz": 0.7,
            "frequency_spike_hz": 0.8,
            "voltage_imbalance_ratio": 0.04,
        }
    }


def test_notification_preferences_and_digest_settings_round_trip() -> None:
    data = FeatureStoreData(
        learning_started_at_by_circuit={
            "dryer": "2026-07-13T12:00:00+00:00"
        },
        appliance_notification_preferences={
            "circuit:dryer": {
                "finished_running": True,
                "delivery_mode": "daily_summary",
            },
            "circuit:washer": {"other_issue": False},
        },
        notification_delivery_state={
            "cooldowns": {
                "circuit:dryer|unusual_runtime": "2026-07-13T12:00:00+00:00"
            },
            "deferred": [
                {
                    "alert_id": "alert-1",
                    "defer_until": "2026-07-14T07:00:00-04:00",
                }
            ],
        },
        weekly_digest_settings={"enabled": True, "delivery": "panel_only"},
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert STORAGE_VERSION == 11
    assert restored.appliance_notification_preferences == (
        data.appliance_notification_preferences
    )
    assert preferences_from_dict(
        restored.appliance_notification_preferences["circuit:dryer"],
        appliance_key="circuit:dryer",
    ).other_issue is True
    assert preferences_from_dict(
        restored.appliance_notification_preferences["circuit:washer"],
        appliance_key="circuit:washer",
    ).other_issue is False
    assert restored.notification_delivery_state == data.notification_delivery_state
    assert restored.learning_started_at_by_circuit == (
        data.learning_started_at_by_circuit
    )
    assert restored.weekly_digest_settings == data.weekly_digest_settings




def test_expected_schedule_settings_and_evidence_round_trip() -> None:
    data = FeatureStoreData(
        appliance_schedule_settings={
            "circuit:pool_pump": {
                "enabled": True,
                "schedule_entity_id": "schedule.pool_pump",
                "minimum_duration_minutes": 30,
            }
        },
        appliance_schedule_evidence={
            "circuit:pool_pump": {
                "missed_window_ids": ["window-1", "window-2"],
                "evaluated_window_ids": ["window-1", "window-2"],
            }
        },
    )

    restored = feature_store_data_from_dict(feature_store_data_to_dict(data))

    assert restored.appliance_schedule_settings == data.appliance_schedule_settings
    assert restored.appliance_schedule_evidence == data.appliance_schedule_evidence


@pytest.mark.asyncio
async def test_feature_store_defers_serialization_to_executor() -> None:
    """Catch feature-store snapshots being rebuilt on the event loop."""
    executor_calls: list[tuple[object, object]] = []
    saved: list[dict[str, object]] = []

    class FakeHass:
        async def async_add_executor_job(
            self,
            target: object,
            data: object,
        ) -> dict[str, object]:
            executor_calls.append((target, data))
            return {"serialized": True}

    class FakeHAStore:
        async def async_save(self, data: dict[str, object]) -> None:
            saved.append(data)

    store = FeatureStore.__new__(FeatureStore)
    store._hass = FakeHass()
    store._store = FakeHAStore()
    store.data = FeatureStoreData()

    await store.async_save()

    assert executor_calls == [(feature_store_data_to_dict, store.data)]
    assert saved == [{"serialized": True}]
