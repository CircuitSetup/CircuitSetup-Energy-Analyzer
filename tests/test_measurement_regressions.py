from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer.capacity import CapacitySettings
from custom_components.circuitsetup_energy_analyzer.contextual_baseline import (
    ContextKey,
)
from custom_components.circuitsetup_energy_analyzer.cycles import (
    RUN_CYCLE_DURATION_FEATURE,
)
from custom_components.circuitsetup_energy_analyzer.managers import processing_pipeline
from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitEvent,
    CircuitMode,
    EventType,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)
from custom_components.circuitsetup_energy_analyzer.processors import (
    UtilityComparisonProcessor,
)
from custom_components.circuitsetup_energy_analyzer.processors.base import (
    FeatureResult,
    ProcessingContext,
    StateUpdate,
)
from custom_components.circuitsetup_energy_analyzer.processors.capacity import (
    CapacityProcessor,
)
from custom_components.circuitsetup_energy_analyzer.processors.cycles import (
    RunCycleProcessor,
    _contextual_cycle_comparison,
)
from custom_components.circuitsetup_energy_analyzer.state import AnalyzerState
from custom_components.circuitsetup_energy_analyzer.storage import FeatureStoreData
from custom_components.circuitsetup_energy_analyzer.utility_comparison import (
    UtilityComparisonSettings,
)

NOW = datetime(2026, 6, 17, 15, tzinfo=UTC)
MAINS = CircuitConfig(
    circuit_id="mains",
    name="Mains",
    appliance_profile=ApplianceProfile.MAINS_NILM,
    mode=CircuitMode.MAINS_NILM,
)


def _context(store_data: FeatureStoreData | None = None) -> ProcessingContext:
    return ProcessingContext(
        now=NOW,
        hass=SimpleNamespace(data={}),
        state=AnalyzerState(),
        store_data=store_data or FeatureStoreData(),
        options={},
        entry_data={},
        known_load_circuit_ids=frozenset(),
        sensitivity="standard",
    )


@pytest.mark.parametrize(
    ("reading", "expected", "source"),
    [
        (
            {"current": 120.0, "leg_a_current": 60.0, "leg_b_current": 60.0},
            60.0,
            "current_sensor",
        ),
        ({"current": 60.0}, 60.0, "current_sensor"),
        (
            {
                "real_power": 12000.0,
                "voltage": 120.0,
                "leg_a_real_power": 7200.0,
                "leg_b_real_power": 4800.0,
                "leg_a_voltage": 120.0,
                "leg_b_voltage": 120.0,
            },
            60.0,
            "estimated_from_power_voltage",
        ),
    ],
)
def test_mains_capacity_reports_heaviest_leg(reading, expected, source) -> None:
    processor = CapacityProcessor(
        settings_for_config=lambda _id: CapacitySettings(breaker_amps=100.0),
        alert_policy_for_circuit=lambda _id: SimpleNamespace(observe=lambda _: None),
        retention_days_for_circuit=lambda _id: 14,
    )
    sample = NormalizedCircuitSample(timestamp=NOW, circuit_id="mains", **reading)

    result = processor.process(sample, MAINS, _context())

    updates = {update.path[0]: update.value for update in result.state_updates}
    assert updates["capacity_usage_by_circuit"] == expected
    assert updates["capacity_evidence_by_circuit"]["current_source"] == source


@pytest.mark.parametrize("source", ["live", "statistics"])
@pytest.mark.asyncio
async def test_utility_comparison_rejects_partial_meter_subtotal(source: str) -> None:
    async def read_statistic(*_args):
        return SimpleNamespace(
            energy_kwh=100.0,
            period_start=NOW - timedelta(days=1),
            period_end=NOW,
            data_lag_hours=0.0,
        )

    async def sum_statistics(*_args):
        return 20.0, ("sensor.a",)

    processor = UtilityComparisonProcessor(
        settings_for_circuit=lambda _id: UtilityComparisonSettings(
            utility_energy_entity="sensor.utility",
            utility_statistic_id="opower:energy" if source == "statistics" else "",
            measured_energy_entities=("sensor.a", "sensor.b"),
        ),
        alert_policy_for_circuit=lambda _id: SimpleNamespace(observe=lambda _: None),
        energy_kwh_for_entity=lambda *_args: 100.0,
        energy_kwh_sum_for_entities=lambda *_args: (20.0, ("sensor.a",)),
        statistics_kwh_for_id=read_statistic,
        statistics_kwh_sum_for_entities=sum_statistics,
        load_energy_entity_ids_for_sum=lambda _id: (),
    )

    result = await processor.process(MAINS, _context())

    updates = {update.path[0]: update.value for update in result.state_updates}
    assert updates["utility_comparison_status_by_circuit"] == "missing_measured"
    assert result.alerts == []


@pytest.mark.asyncio
async def test_utility_pipeline_discards_results_for_removed_comparison() -> None:
    store_data = FeatureStoreData(
        utility_comparison_settings_by_circuit={"mains": {"utility": "sensor.a"}}
    )
    published = []

    async def apply_result(result):
        published.extend(result.state_updates)
        return [], result.alerts

    async def compare(config, _context):
        del store_data.utility_comparison_settings_by_circuit[config.circuit_id]
        return FeatureResult(
            state_updates=[
                StateUpdate(
                    ("utility_comparison_status_by_circuit", "mains"), "tracking"
                )
            ]
        )

    async def sync_repairs(_id):
        pass

    pipeline = processing_pipeline.ProcessingPipeline(
        SimpleNamespace(
            store_data=store_data,
            circuit_registry=SimpleNamespace(config_for_circuit=lambda _id: MAINS),
            async_apply_feature_result=apply_result,
        )
    )
    pipeline._hvac_efficiency_processor = None
    pipeline._mains_balance_processor = SimpleNamespace(
        process=lambda *_args: FeatureResult()
    )
    pipeline._solar_flow_processor = SimpleNamespace(
        process=lambda *_args: FeatureResult()
    )
    pipeline._utility_comparison_processor = SimpleNamespace(process=compare)
    pipeline._sync_setup_health_repairs = sync_repairs

    await pipeline.async_process_cross_circuit([], _context(store_data))

    assert published == []


def test_mature_cycle_records_contextual_samples_when_baseline_is_dirty() -> None:
    events = []
    for offset in reversed(range(10)):
        started_at = NOW - timedelta(days=offset, hours=1)
        events.extend(
            [
                CircuitEvent(started_at, "hvac", EventType.START),
                CircuitEvent(
                    started_at + timedelta(minutes=15), "hvac", EventType.STOP
                ),
            ]
        )
    store_data = FeatureStoreData(events=events)
    config = CircuitConfig(
        circuit_id="hvac",
        name="HVAC",
        appliance_profile=ApplianceProfile.HVAC,
        mode=CircuitMode.DUAL_PHASE,
    )
    processor = RunCycleProcessor(
        alert_policy_for_circuit=lambda _id: SimpleNamespace(
            min_average_score=100.0, observe=lambda _: None
        ),
        learning_mature=lambda *_args: True,
    )
    sample = NormalizedCircuitSample(timestamp=NOW, circuit_id="hvac", real_power=0.0)

    result = processor.process(sample, config, _context(store_data))

    assert result.store_dirty
    assert store_data.contextual_baseline_samples_by_circuit.get("hvac")


def test_cycle_contextual_baseline_excludes_samples_before_relearn() -> None:
    context_key = ContextKey.from_mapping({"appliance_profile": "hvac"})
    old_samples = [
        {
            "timestamp": (NOW - timedelta(days=offset)).isoformat(),
            "feature": RUN_CYCLE_DURATION_FEATURE,
            "value": 3600.0,
            "context": context_key.as_dict(),
            "source": "run_cycle",
        }
        for offset in range(2, 10)
    ]
    store_data = FeatureStoreData(
        contextual_baseline_samples_by_circuit={"hvac": list(old_samples)},
        learning_started_at_by_circuit={"hvac": (NOW - timedelta(days=1)).isoformat()},
    )

    comparison = _contextual_cycle_comparison(
        store_data=store_data,
        circuit_id="hvac",
        feature=RUN_CYCLE_DURATION_FEATURE,
        observed_value=1800.0,
        context_key=context_key,
        now=NOW,
        contextual_samples_cache={},
    )

    assert comparison["comparison_basis"] == "global"
    assert store_data.contextual_baseline_samples_by_circuit["hvac"] == old_samples
