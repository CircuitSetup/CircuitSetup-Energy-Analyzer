from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.circuitsetup_energy_analyzer.alerting import (
    ConservativeAlertPolicy,
    alert_feedback_fingerprint,
)
from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    BaselineStats,
    CircuitConfig,
    CircuitMode,
    CircuitSample,
    SensorRef,
    SensorRole,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)
from custom_components.circuitsetup_energy_analyzer.notifications import (
    alert_notification_message,
)
from custom_components.circuitsetup_energy_analyzer.power_quality import (
    MIN_RELATIONSHIP_SCORE,
    RESISTIVE_PROFILES,
    extract_power_quality_features,
    relationship_rms_score,
    score_power_quality_features,
    select_power_quality_evidence,
)
from custom_components.circuitsetup_energy_analyzer.processors.power_quality import (
    PowerQualityProcessor,
)
from custom_components.circuitsetup_energy_analyzer.storage import (
    FeatureStoreData,
    feature_store_data_from_dict,
    feature_store_data_to_dict,
)
from custom_components.circuitsetup_energy_analyzer.ux import alert_evidence_detail

NOW = datetime(2026, 6, 2, tzinfo=UTC)
RELATIONSHIP_EVIDENCE_FEATURES = {
    "reactive_shift_under_stable_real_power",
    "power_factor_shift_under_load",
    "apparent_power_shift",
    "motor_relationship_changed",
    "split_phase_relationship_changed",
    "resistive_load_became_reactive",
}


def test_heat_pump_profiles_are_not_resistive_loads() -> None:
    assert ApplianceProfile.MINI_SPLIT not in RESISTIVE_PROFILES
    assert ApplianceProfile.HEAT_PUMP not in RESISTIVE_PROFILES


def sample(
    *,
    real_power: float | None = 500.0,
    reactive_power: float | None = 80.0,
    apparent_power: float | None = 506.0,
    power_factor: float | None = 0.98,
) -> CircuitSample:
    return CircuitSample(
        timestamp=NOW,
        circuit_id="fridge",
        real_power=real_power,
        reactive_power=reactive_power,
        apparent_power=apparent_power,
        power_factor=power_factor,
    )


def baseline(
    feature: str,
    median: float,
    mad: float = 5.0,
    confidence: float = 1.0,
) -> BaselineStats:
    return BaselineStats(
        feature=feature,
        sample_count=20,
        median=median,
        mad=mad,
        p10=median - 10.0,
        p90=median + 10.0,
        confidence=confidence,
    )


def config(
    profile: ApplianceProfile = ApplianceProfile.REFRIGERATOR,
    mode: CircuitMode = CircuitMode.SINGLE_PHASE,
) -> CircuitConfig:
    return CircuitConfig(
        circuit_id="fridge",
        name="Fridge",
        appliance_profile=profile,
        mode=mode,
    )


class Meter:
    """Feed synchronized split-phase readings through the processor and policy."""

    def __init__(self, store=None, repeats=3):
        self.config = config(ApplianceProfile.EV_CHARGER, CircuitMode.DUAL_PHASE)
        self.store = store or FeatureStoreData()
        self.policy = ConservativeAlertPolicy(min_repeated=repeats)
        self.processor = PowerQualityProcessor(
            alert_policy_for_circuit=lambda _: self.policy,
            learning_mature=lambda *_: True,
        )
        self.at = NOW
        self.energy_evidence = {}

    def read(
        self, watts, var, *, va=None, state="off", seconds=10, skew=0, direction="load"
    ):
        self.at += timedelta(seconds=seconds)
        times = {SensorRole.REAL_POWER: self.at}
        if var is not None:
            times[SensorRole.REACTIVE_POWER] = self.at
        if va is not None:
            times[SensorRole.APPARENT_POWER] = self.at
        sample = NormalizedCircuitSample(
            timestamp=self.at,
            circuit_id="fridge",
            real_power=watts,
            reactive_power=var,
            apparent_power=va,
            power_flow_direction=direction,
            source_updated_at_by_role=tuple(times.items()),
            real_power_source_timestamps=(self.at, self.at),
            dual_source_times=tuple(
                (
                    role,
                    t,
                    t - timedelta(seconds=skew)
                    if role == SensorRole.REACTIVE_POWER
                    else t,
                )
                for role, t in times.items()
                if self.config.mode is CircuitMode.DUAL_PHASE
            ),
        )
        context = SimpleNamespace(
            now=self.at,
            state=SimpleNamespace(
                energy_usage_evidence_by_circuit=self.energy_evidence,
                operating_state_snapshot_by_circuit={
                    "fridge": {"state": state, "stable_state": state}
                },
            ),
            store_data=self.store,
        )
        return self.processor.process(sample, self.config, context)

    def learn(self, watts, var, **kwargs):
        for _ in range(15):
            result = self.read(watts, var, **kwargs)
            assert not result.alerts
            assert not result.notifications


def test_charger_learns_standby_and_low_power_separately_from_charging():
    meter = Meter()
    meter.store.baselines["fridge:reactive_power"] = baseline("reactive_power", -51.185)
    meter.learn(3670, -51.185, va=3679, state="running")
    meter.learn(13, -129, va=132)
    meter.learn(4, -1.2, va=10)
    meter = Meter(feature_store_data_from_dict(feature_store_data_to_dict(meter.store)))
    for _ in range(4):
        for _ in range(3):
            assert not meter.read(13, -129, va=132).alerts
        for _ in range(3):
            assert not meter.read(4.068, -1.183, va=10.031).alerts
    for i in range(3):
        result = meter.read(4, -100, va=102)
        assert len(result.alerts) == len(result.notifications) == int(i == 2)
    alert = result.alerts[0]
    assert alert.baseline_value == -1.2
    assert alert.repeated_count == 3
    assert alert.features["var_delta"] == pytest.approx(-98.8)
    assert alert.features["baseline_power_w"] == 4
    detail = alert_evidence_detail(alert)
    assert detail["sample_count"] == 15
    assert detail["threshold"] == pytest.approx(-26.2)
    assert "4 W" in detail["what_happened"]
    assert "VAR" in detail["what_happened"]
    assert "-98.8 VAR" in alert_notification_message(alert)
    assert "25 VAR" in detail["what_happened"]
    for delay in (0, 10):
        repeated = meter.read(4, -100, va=102, seconds=delay)
        assert not repeated.alerts and not repeated.notifications
        assert repeated.preserved_alerts
    assert not meter.read(4, -1, va=10).preserved_alerts
    for _ in range(3):
        result = meter.read(3670, -500, state="running")
    assert result.alerts[0].baseline_value == -51.185
    assert result.alerts[0].features["var_threshold"] == pytest.approx(36.7)


@pytest.mark.parametrize(
    "interruption",
    [
        {"watts": 13, "var": -130},
        {"watts": 4, "var": -1},
        {"watts": 4, "var": 100},
        {"watts": 4, "var": None},
        {"watts": 4, "var": -100, "skew": 10},
        {"watts": 4, "var": -100, "seconds": 1, "skew": 1},
        {"watts": 4, "var": -100, "direction": "export"},
        {"watts": 4, "var": -100, "state": "pending_on"},
        {"watts": 4, "var": -100, "state": "running"},
    ],
)
def test_var_episode_needs_consecutive_comparable_samples(interruption):
    meter = Meter()
    meter.learn(4, -1)
    for _ in range(2):
        assert not meter.read(4, -100).alerts
    assert not meter.read(**interruption).alerts
    for i in range(3):
        assert len(meter.read(4, -100).alerts) == int(i == 2)


def test_source_time_and_sensitivity_control_var_confirmation():
    meter = Meter(repeats=4)
    meter.learn(4, -1)
    for seconds in (10, 10, 0, -1, 602, 10, 10):
        assert not meter.read(4, -100, seconds=seconds).alerts
    assert meter.read(4, -100).alerts[0].repeated_count == 4


def test_episode_respects_configured_meter_gap():
    meter = Meter()
    meter.store.operating_detection_settings_by_circuit["fridge"] = {
        "operating_max_sample_gap_seconds": 30
    }
    meter.learn(4, -1)
    for gap in (10, 10, 31, 10):
        assert not meter.read(4, -100, seconds=gap).alerts
    assert meter.read(4, -100).alerts


@pytest.mark.parametrize("watts", [100, 101, 104])
def test_provisional_range_cannot_absorb_shift_at_known_plateau(watts):
    meter = Meter()
    meter.learn(100, -1, state="running")
    meter.read(105.2, -1, state="running")
    results = [meter.read(watts, -100, state="running") for _ in range(18)]
    assert [i for i, result in enumerate(results, 1) if result.alerts] == [3]
    assert [
        b.median
        for b in meter.store.baselines.values()
        if b.feature == "reactive_power"
    ] == [-1]


@pytest.mark.parametrize("va", [None, 110])
def test_late_var_completes_the_same_watt_report_once(va):
    meter = Meter()
    meter.config = replace(
        meter.config,
        sensors=(SensorRef("sensor.var", SensorRole.REACTIVE_POWER),),
    )
    for i in range(18):
        var = -1 if i < 15 else -100
        meter.read(4, var, va=va, skew=4)
        result = meter.read(4, var, va=va, seconds=0)
        assert bool(result.alerts) == (i == 17)
        assert not meter.read(4, var, va=va, seconds=0).alerts
    assert result.alerts[0].baseline_value == -1


def test_continuous_watts_and_va_can_learn_while_one_var_leg_is_silent():
    meter = Meter()
    meter.config = replace(
        meter.config,
        sensors=(
            SensorRef("sensor.var", SensorRole.REACTIVE_POWER),
            SensorRef("sensor.va", SensorRole.APPARENT_POWER),
        ),
    )
    for second in range(1, 46):
        meter.read(4, -1, va=10, seconds=1, skew=second + 3)
    assert {b.feature for b in meter.store.baselines.values()} == {
        "real_power",
        "apparent_power",
    }


def test_range_selection_prefers_current_until_outside_then_nearest():
    meter = Meter()
    meter.learn(100, -1, state="running")
    meter.learn(108, -90, state="running")
    for _ in range(3):
        assert not meter.read(103, -90, state="running").alerts
    for _ in range(3):
        result = meter.read(102, -90, state="running")
    assert result.alerts[0].baseline_value == -1
    meter = Meter(meter.store)
    for _ in range(3):
        result = meter.read(105, -1, state="running")
    assert result.alerts[0].baseline_value == -90


def test_unsteady_watts_do_not_learn_or_confirm_an_alert():
    meter = Meter()
    for _ in range(10):
        for watts in (100, 104):
            meter.read(watts, -1, state="running")
    assert not meter.store.baselines
    meter.learn(100, -1, state="running")
    for watts in (104, 100, 104, 100):
        assert not meter.read(watts, -100, state="running").alerts


def test_shift_during_energy_learning_notifies_once_when_ready():
    meter = Meter()
    meter.learn(4, -1)
    meter.energy_evidence["fridge"] = {"status": "learning"}
    for _ in range(3):
        assert not meter.read(4, -100).notifications
    meter.energy_evidence["fridge"]["learning_complete"] = True
    assert len(meter.read(4, -100).notifications) == 1
    assert not meter.read(4, -100).notifications


def test_overlap_uses_a_clearly_closer_learned_plateau():
    meter = Meter()
    meter.learn(100, 0, state="running")
    other = Meter()
    other.learn(102, 100, state="running")
    meter.store.baselines.update(other.store.baselines)
    meter = Meter(meter.store)
    meter.read(96, 0, state="running")
    for _ in range(4):
        result = meter.read(102, 100, state="running")
        assert not result.alerts and not result.preserved_alerts
        assert result.clear_power_quality_state is None


def test_maintenance_between_observations_interrupts_confirmation():
    meter = Meter()
    meter.learn(4, -1)
    meter.read(4, -100)
    meter.read(4, -100)
    meter.store.maintenance_by_circuit["fridge"] = {
        "active": False,
        "ended_at": (meter.at + timedelta(seconds=5)).isoformat(),
    }
    for index in range(3):
        assert bool(meter.read(4, -100).alerts) == (index == 2)


def test_resistive_var_episode_survives_loss_of_corroboration():
    meter = Meter()
    meter.config = config(ApplianceProfile.WATER_HEATER, CircuitMode.DUAL_PHASE)
    meter.learn(500, 5, va=500, state="running")
    for va in (610, 610, None):
        result = meter.read(500, -300, va=va, state="running")
    [alert] = result.alerts
    assert alert.feature == "resistive_load_became_reactive"
    assert alert.value_metric == "reactive_power"
    assert alert.observed_value == -300


def test_first_wattage_can_move_outside_the_learned_range():
    meter = Meter()
    meter.read(100, -10, state="running")
    meter.learn(95, -10, state="running")
    meter.learn(100, -100, state="running")
    for _ in range(3):
        result = meter.read(100, -10, state="running")
    assert result.alerts[0].baseline_value == -100


def test_crossing_ratio_floor_keeps_signed_var_detection():
    meter = Meter()
    meter.learn(79, -10, state="running")
    for _ in range(3):
        result = meter.read(81, 50, va=96, state="running")
    [alert] = result.alerts
    assert alert.baseline_value == -10
    assert alert.features["var_delta"] == 60
    assert alert_evidence_detail(alert)["threshold"] == 15
    assert "reactive_to_real_ratio" not in alert.features


def test_learning_ignores_stale_repeated_and_maintenance_readings():
    meter = Meter()
    for _ in range(15):
        meter.read(4, -70, seconds=0)
        meter.read(4, -70, skew=10)
    meter.store.maintenance_by_circuit["fridge"] = {"active": True}
    meter.learn(4, -70)
    assert all(b.feature == "real_power" for b in meter.store.baselines.values())
    meter.store.maintenance_by_circuit.clear()
    meter.learn(4, -1)
    for _ in range(3):
        result = meter.read(4, -100)
    assert result.alerts[0].baseline_value == -1


def test_remapping_starts_fresh_and_separates_feedback_by_range():
    meter = Meter()
    alerts = []
    for watts in (4, 13):
        meter.learn(watts, -1)
        for _ in range(3):
            result = meter.read(watts, -100)
        alerts.extend(result.alerts)
    assert len({alert_feedback_fingerprint(a) for a in alerts}) == 2
    meter.config = replace(
        meter.config, sensors=(SensorRef("sensor.new", SensorRole.REAL_POWER),)
    )
    meter.learn(4, -100)
    assert {b.median for b in meter.store.baselines.values()} == {4, -100}


def test_steady_ranges_survive_ramps_and_evict_least_recently_used():
    meter = Meter()
    for watts in range(1000, 200, -5):
        meter.read(watts, -100, state="running")
    assert not meter.store.baselines
    for i in range(32):
        meter.learn(100 * 1.15**i, -1, state="running")
    meter.read(100, -1, state="running")
    meter = Meter(feature_store_data_from_dict(feature_store_data_to_dict(meter.store)))
    meter.read(20000, -100, state="running")
    assert sum(b.feature == "real_power" for b in meter.store.baselines.values()) == 32
    meter.learn(10000, -1, state="running")
    centers = [
        b.median for b in meter.store.baselines.values() if b.feature == "real_power"
    ]
    assert len(centers) == 32
    assert 100 in centers and 10000 in centers
    assert all(abs(watts - 115) > 1 for watts in centers)


def test_extract_power_quality_features_calculates_loaded_relationships() -> None:
    features = extract_power_quality_features(
        sample(
            real_power=500.0,
            reactive_power=100.0,
            apparent_power=510.0,
            power_factor=0.96,
        )
    )

    assert features["real_power"] == 500.0
    assert features["reactive_power"] == 100.0
    assert features["apparent_power"] == 510.0
    assert features["power_factor"] == 0.96
    assert features["reactive_to_real_ratio"] == 0.2
    assert features["apparent_to_real_ratio"] == 1.02
    assert round(features["power_factor_deficit"], 3) == 0.04
    assert "apparent_power_residual" in features


def test_extract_power_quality_features_suppresses_relationships_below_load_floor() -> (
    None
):
    features = extract_power_quality_features(
        sample(
            real_power=25.0, reactive_power=40.0, apparent_power=47.0, power_factor=0.53
        )
    )

    assert features["real_power"] == 25.0
    assert features["reactive_power"] == 40.0
    assert "reactive_to_real_ratio" not in features
    assert "apparent_to_real_ratio" not in features
    assert "power_factor" not in features
    assert "power_factor_deficit" not in features


def test_extract_power_quality_features_suppresses_invalid_power_factor() -> None:
    features = extract_power_quality_features(
        sample(
            real_power=500.0,
            reactive_power=100.0,
            apparent_power=510.0,
            power_factor=1.08,
        )
    )

    assert features["real_power"] == 500.0
    assert features["reactive_power"] == 100.0
    assert features["apparent_power"] == 510.0
    assert features["reactive_to_real_ratio"] == 0.2
    assert "power_factor" not in features
    assert "power_factor_deficit" not in features


def test_extract_power_quality_features_suppresses_negative_apparent_power() -> None:
    features = extract_power_quality_features(
        sample(
            real_power=500.0,
            reactive_power=80.0,
            apparent_power=-506.0,
            power_factor=0.98,
        )
    )

    assert features["real_power"] == 500.0
    assert features["reactive_power"] == 80.0
    assert features["power_factor"] == 0.98
    assert features["reactive_to_real_ratio"] == 0.16
    assert "apparent_power" not in features
    assert "apparent_to_real_ratio" not in features
    assert "apparent_power_residual" not in features


def test_score_power_quality_features_handles_missing_optional_baselines() -> None:
    features = extract_power_quality_features(
        sample(
            real_power=510.0,
            reactive_power=180.0,
            apparent_power=None,
            power_factor=None,
        )
    )
    scores = score_power_quality_features(
        features,
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
        },
    )

    by_feature = {score.feature: score for score in scores}
    assert set(by_feature) == {"real_power", "reactive_power", "reactive_to_real_ratio"}
    assert by_feature["real_power"].score < 1.0
    assert by_feature["reactive_power"].score > 3.0
    assert relationship_rms_score(scores) > 2.0


def test_score_power_quality_features_uses_unitless_spread_floor() -> None:
    scores = score_power_quality_features(
        {
            "power_factor": 0.93,
            "reactive_to_real_ratio": 0.24,
            "real_power": 510.0,
        },
        {
            "power_factor": baseline("power_factor", 0.98, 0.01),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
            "real_power": baseline("real_power", 500.0, 20.0),
        },
    )

    by_feature = {score.feature: score for score in scores}
    assert by_feature["power_factor"].score > MIN_RELATIONSHIP_SCORE
    assert by_feature["reactive_to_real_ratio"].score > MIN_RELATIONSHIP_SCORE
    assert by_feature["real_power"].score < 1.0


def test_relationship_rms_score_excludes_apparent_power_residual() -> None:
    scores = score_power_quality_features(
        {
            "real_power": 500.0,
            "apparent_power_residual": 100.0,
        },
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "apparent_power_residual": baseline(
                "apparent_power_residual",
                0.0,
                1.0,
            ),
        },
    )

    assert relationship_rms_score(scores) == 0.0


def test_select_evidence_finds_reactive_shift_under_stable_real_power() -> None:
    features = extract_power_quality_features(
        sample(
            real_power=510.0,
            reactive_power=220.0,
            apparent_power=560.0,
            power_factor=0.91,
        )
    )
    scores = score_power_quality_features(
        features,
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
            "apparent_power": baseline("apparent_power", 506.0, 12.0),
            "power_factor": baseline("power_factor", 0.98, 0.01),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
            "apparent_to_real_ratio": baseline("apparent_to_real_ratio", 1.01, 0.01),
            "power_factor_deficit": baseline("power_factor_deficit", 0.02, 0.01),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert evidence is not None
    assert evidence.feature == "reactive_shift_under_stable_real_power"
    assert "reactive power" in evidence.message
    assert "real power stayed" in evidence.message
    assert evidence.features["relationship_rms"] > 2.0


@pytest.mark.parametrize(
    ("watts", "normal", "observed", "mad", "expected"),
    [
        (4, -1, -100, 0.1, True),
        (4, -1, -26, 0.1, False),
        (4, -1, -26.01, 0.1, True),
        (4, 0, -50, 10, False),
        (4, 0, -60, 10, True),
        (3670, -51, -87.7, 1, False),
        (3670, -51.185, -1.183, 1, True),
        (3670, -51, -500, 1, True),
        (3670, -51, 51, 1, True),
        (3670, -500, -400, 1, False),
        (79.9, 0, 50, 1, True),
        (80, 0, 50, 1, True),
    ],
)
def test_isolated_signed_var_shift_needs_absolute_load_and_spread_thresholds(
    watts, normal, observed, mad, expected
) -> None:
    scores = score_power_quality_features(
        {"real_power": watts, "reactive_power": observed},
        {
            "real_power": baseline("real_power", watts),
            "reactive_power": baseline("reactive_power", normal, mad),
        },
    )

    evidence = select_power_quality_evidence(
        config(ApplianceProfile.EV_CHARGER, CircuitMode.DUAL_PHASE), scores
    )

    assert (evidence is not None) is expected
    if evidence:
        assert evidence.feature == "reactive_shift_under_stable_real_power"
        assert evidence.metric == "reactive_power"


def test_select_evidence_requires_multiple_relationship_contributors() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=110.0,
                apparent_power=None,
                power_factor=None,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert relationship_rms_score(scores) > 0.0
    assert evidence is None or evidence.feature not in RELATIONSHIP_EVIDENCE_FEATURES


def test_select_evidence_requires_two_material_relationship_contributors() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=110.0,
                apparent_power=None,
                power_factor=0.98,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
            "power_factor": baseline("power_factor", 0.98, 0.01),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert relationship_rms_score(scores) > 0.0
    assert evidence is None or evidence.feature not in RELATIONSHIP_EVIDENCE_FEATURES


def test_select_evidence_counts_pf_family_once() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=None,
                apparent_power=None,
                power_factor=0.90,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "power_factor": baseline("power_factor", 0.98, 0.01),
            "power_factor_deficit": baseline("power_factor_deficit", 0.02, 0.01),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert relationship_rms_score(scores) > MIN_RELATIONSHIP_SCORE
    assert evidence is None or evidence.feature != "power_factor_shift_under_load"


def test_select_evidence_counts_reactive_family_once() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=110.0,
                apparent_power=None,
                power_factor=None,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert relationship_rms_score(scores) > MIN_RELATIONSHIP_SCORE
    assert evidence is None or evidence.feature not in RELATIONSHIP_EVIDENCE_FEATURES


def test_select_evidence_ignores_real_power_only_change() -> None:
    scores = score_power_quality_features(
        {"real_power": 700.0},
        {"real_power": baseline("real_power", 500.0, 20.0)},
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert relationship_rms_score(scores) == 0.0
    assert evidence is None


def test_select_evidence_requires_scored_real_power_for_stable_shift() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=220.0,
                apparent_power=560.0,
                power_factor=0.91,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0, confidence=0.4),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
            "power_factor": baseline("power_factor", 0.98, 0.01),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
            "power_factor_deficit": baseline("power_factor_deficit", 0.02, 0.01),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert evidence is None


def test_select_evidence_confidence_uses_lowest_contributor() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=220.0,
                apparent_power=560.0,
                power_factor=0.91,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0, confidence=0.72),
            "reactive_power": baseline("reactive_power", 80.0, 10.0, confidence=0.9),
            "power_factor": baseline("power_factor", 0.98, 0.01, confidence=0.86),
            "reactive_to_real_ratio": baseline(
                "reactive_to_real_ratio", 0.16, 0.02, confidence=0.93
            ),
            "power_factor_deficit": baseline(
                "power_factor_deficit", 0.02, 0.01, confidence=0.81
            ),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert evidence is not None
    assert evidence.feature == "reactive_shift_under_stable_real_power"
    assert evidence.baseline_confidence == 0.72


def test_evidence_confidence_ignores_noncontributing_low_confidence_scores() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=220.0,
                apparent_power=506.0,
                power_factor=0.91,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0, confidence=0.9),
            "reactive_power": baseline("reactive_power", 80.0, 10.0, confidence=0.95),
            "reactive_to_real_ratio": baseline(
                "reactive_to_real_ratio", 0.16, 0.02, confidence=0.94
            ),
            "power_factor": baseline("power_factor", 0.98, 0.01, confidence=0.93),
            "power_factor_deficit": baseline(
                "power_factor_deficit", 0.02, 0.01, confidence=0.92
            ),
            "apparent_power": baseline("apparent_power", 506.0, 12.0, confidence=0.6),
        },
    )

    evidence = select_power_quality_evidence(config(), scores)

    assert evidence is not None
    assert evidence.feature == "reactive_shift_under_stable_real_power"
    assert evidence.baseline_confidence == 0.9


def test_select_evidence_flags_resistive_load_that_became_reactive() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=4400.0,
                reactive_power=900.0,
                apparent_power=4492.0,
                power_factor=0.96,
            )
        ),
        {
            "real_power": baseline("real_power", 4400.0, 80.0),
            "reactive_power": baseline("reactive_power", 20.0, 8.0),
            "power_factor": baseline("power_factor", 0.99, 0.01),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.005, 0.002),
            "power_factor_deficit": baseline("power_factor_deficit", 0.01, 0.005),
        },
    )

    evidence = select_power_quality_evidence(
        config(ApplianceProfile.WATER_HEATER, CircuitMode.DUAL_PHASE),
        scores,
    )

    assert evidence is not None
    assert evidence.feature == "resistive_load_became_reactive"
    assert evidence.metric == "reactive_power"
    assert "resistive" in evidence.message


def test_select_evidence_treats_electric_heat_as_resistive_load() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=9500.0,
                reactive_power=1400.0,
                apparent_power=9602.0,
                power_factor=0.92,
            )
        ),
        {
            "real_power": baseline("real_power", 9500.0, 120.0),
            "reactive_power": baseline("reactive_power", 30.0, 8.0),
            "power_factor": baseline("power_factor", 0.99, 0.01),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.003, 0.002),
            "power_factor_deficit": baseline("power_factor_deficit", 0.01, 0.005),
        },
    )

    evidence = select_power_quality_evidence(
        config(ApplianceProfile.ELECTRIC_HEAT, CircuitMode.DUAL_PHASE),
        scores,
    )

    assert evidence is not None
    assert evidence.feature == "resistive_load_became_reactive"


def test_select_evidence_requires_comparable_motor_power() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=3200.0,
                reactive_power=1100.0,
                apparent_power=3384.0,
                power_factor=0.88,
            )
        ),
        {
            "real_power": baseline("real_power", 2600.0, 90.0),
            "reactive_power": baseline("reactive_power", 520.0, 40.0),
            "apparent_power": baseline("apparent_power", 3223.0, 50.0),
            "power_factor": baseline("power_factor", 0.96, 0.01),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
            "apparent_to_real_ratio": baseline("apparent_to_real_ratio", 1.01, 0.01),
            "power_factor_deficit": baseline("power_factor_deficit", 0.04, 0.01),
        },
    )

    evidence = select_power_quality_evidence(
        config(ApplianceProfile.HVAC_COMPRESSOR, CircuitMode.SINGLE_PHASE),
        scores,
    )

    assert evidence is None


@pytest.mark.parametrize(
    ("profile", "mode"),
    [
        (ApplianceProfile.WASHER, CircuitMode.SINGLE_PHASE),
        (ApplianceProfile.DISHWASHER, CircuitMode.SINGLE_PHASE),
        (ApplianceProfile.EV_CHARGER, CircuitMode.DUAL_PHASE),
    ],
)
def test_select_evidence_rejects_relationship_change_at_different_load(
    profile: ApplianceProfile, mode: CircuitMode
) -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=850.0,
                reactive_power=390.0,
                apparent_power=935.0,
                power_factor=0.82,
            )
        ),
        {
            "real_power": baseline("real_power", 700.0, 40.0),
            "reactive_power": baseline("reactive_power", 180.0, 25.0),
            "apparent_power": baseline("apparent_power", 872.0, 30.0),
            "power_factor": baseline("power_factor", 0.94, 0.02),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.22, 0.03),
            "apparent_to_real_ratio": baseline("apparent_to_real_ratio", 1.06, 0.02),
            "power_factor_deficit": baseline("power_factor_deficit", 0.06, 0.02),
        },
    )

    evidence = select_power_quality_evidence(
        config(profile, mode),
        scores,
    )

    assert evidence is None


@pytest.mark.parametrize(
    ("profile", "mode"),
    [
        (ApplianceProfile.HVAC_COMPRESSOR, CircuitMode.SINGLE_PHASE),
        (ApplianceProfile.EV_CHARGER, CircuitMode.DUAL_PHASE),
    ],
)
def test_processor_compares_relationships_within_each_load_range(profile, mode):
    meter = Meter()
    meter.config = config(profile, mode)
    meter.learn(800, 80, va=804, state="running")
    meter.learn(1200, 300, va=1237, state="running")

    for i in range(3):
        result = meter.read(800, 300, va=854, state="running")
        assert len(result.alerts) == len(result.notifications) == int(i == 2)
    alert = result.alerts[0]
    assert alert.feature == "reactive_shift_under_stable_real_power"
    assert alert.features["baseline_power_w"] == 800
    assert alert.baseline_value == 80


def test_select_evidence_ignores_raw_var_when_real_power_changed() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=4000.0,
                reactive_power=400.0,
                apparent_power=None,
                power_factor=None,
            )
        ),
        {
            "real_power": baseline("real_power", 2000.0, 40.0),
            "reactive_power": baseline("reactive_power", 200.0, 10.0),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.10, 0.01),
        },
    )

    evidence = select_power_quality_evidence(
        config(ApplianceProfile.WATER_HEATER, CircuitMode.DUAL_PHASE),
        scores,
    )

    assert evidence is None


def test_select_evidence_suppresses_proportional_motor_load_scaling() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=1000.0,
                reactive_power=160.0,
                apparent_power=1012.0,
                power_factor=0.98,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
            "apparent_power": baseline("apparent_power", 506.0, 12.0),
            "power_factor": baseline("power_factor", 0.98, 0.01),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
            "apparent_to_real_ratio": baseline("apparent_to_real_ratio", 1.012, 0.01),
            "power_factor_deficit": baseline("power_factor_deficit", 0.02, 0.01),
        },
    )

    evidence = select_power_quality_evidence(
        config(ApplianceProfile.MOTOR_LOAD),
        scores,
    )

    assert evidence is None


def test_select_evidence_suppresses_mixed_circuit_appliance_alerts() -> None:
    scores = score_power_quality_features(
        extract_power_quality_features(
            sample(
                real_power=510.0,
                reactive_power=220.0,
                apparent_power=560.0,
                power_factor=0.91,
            )
        ),
        {
            "real_power": baseline("real_power", 500.0, 20.0),
            "reactive_power": baseline("reactive_power", 80.0, 10.0),
            "reactive_to_real_ratio": baseline("reactive_to_real_ratio", 0.16, 0.02),
        },
    )

    assert (
        select_power_quality_evidence(
            config(ApplianceProfile.MIXED, CircuitMode.MIXED),
            scores,
        )
        is None
    )
