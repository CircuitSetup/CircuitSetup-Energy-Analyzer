from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.circuitsetup_energy_analyzer.models import (
    ApplianceProfile,
    CircuitConfig,
    CircuitMode,
    CircuitSample,
    EventType,
    SensorRole,
)
from custom_components.circuitsetup_energy_analyzer.normalize import (
    NormalizedCircuitSample,
)


def _sample(
    seconds: int,
    watts: float | None,
    *,
    circuit_id: str = "washer",
    voltage: float = 120.0,
) -> CircuitSample:
    return CircuitSample(
        timestamp=datetime(2026, 6, 18, 12, 0, tzinfo=UTC) + timedelta(seconds=seconds),
        circuit_id=circuit_id,
        real_power=watts,
        current=1.0,
        voltage=voltage,
        reactive_power=0.0,
        apparent_power=abs(watts) if watts is not None else None,
        power_factor=1.0,
        frequency=60.0,
        energy=0.0,
    )


def _electrical_transition_sample(
    seconds: int,
    watts: float,
    reactive_power: float | None,
    leg_a_w: float,
    leg_b_w: float,
) -> NormalizedCircuitSample:
    timestamp = datetime(2026, 6, 18, 12, 0, tzinfo=UTC) + timedelta(
        seconds=seconds
    )
    return NormalizedCircuitSample(
        timestamp=timestamp,
        circuit_id="fridge",
        real_power=watts,
        reactive_power=reactive_power,
        leg_a_real_power=leg_a_w,
        leg_b_real_power=leg_b_w,
        source_updated_at_by_role=(
            (SensorRole.REAL_POWER, timestamp),
            (SensorRole.REACTIVE_POWER, timestamp),
        ),
    )


def _machine(
    *,
    on_threshold_w: float = 25.0,
    off_threshold_w: float = 10.0,
    on_dwell_seconds: float = 10.0,
    off_dwell_seconds: float = 20.0,
    max_sample_gap_seconds: float = 600.0,
    appliance_profile: ApplianceProfile = ApplianceProfile.REFRIGERATOR,
    circuit_mode: CircuitMode = CircuitMode.SINGLE_PHASE,
):
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    return OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=on_threshold_w,
                off_threshold_w=off_threshold_w,
                on_dwell_seconds=on_dwell_seconds,
                off_dwell_seconds=off_dwell_seconds,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=max_sample_gap_seconds,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=appliance_profile,
            circuit_mode=circuit_mode,
        )
    )


@pytest.mark.parametrize("off_w", [40, 75])
@pytest.mark.parametrize("channels", ["both", "pf", "var"])
def test_pump_stops_at_electrical_change_above_on_threshold(off_w, channels):
    from custom_components.circuitsetup_energy_analyzer.nilm import (
        NilmEdge,
        attribute_known_loads,
    )

    machine = _machine(
        appliance_profile=ApplianceProfile.WATER_PUMP,
        on_threshold_w=100,
        off_threshold_w=off_w,
        off_dwell_seconds=30,
    )
    events = []

    def feed(seconds, watts, pf, var):
        result = machine.process(
            replace(
                _sample(seconds, watts),
                power_factor=None if channels == "var" else pf,
                reactive_power=None if channels == "pf" else var,
            )
        )
        events.extend(result.events)
        return result.snapshot

    for second in range(0, 40, 10):
        feed(second, 50, 0.75, 16)
    feed(40, 426, 0.99, -5)
    feed(50, 275, 0.99, -3)
    for second in range(60, 140, 10):
        feed(second, 410, 0.81, 279)
    # A short dip must not split a real run.
    assert feed(140, 177, 0.50, 296).state == "pending_off"
    assert feed(150, 409, 0.82, 278).state == "running"
    for second in range(160, 230, 10):
        feed(second, 410, 0.81, 279)
    for second in range(230, 600, 10):
        snapshot = feed(second, 177, 0.50, 296)
    assert snapshot.stable_state == "off"
    assert snapshot.pump_evidence == "background"
    assert [
        e.event_type for e in events if e.event_type != EventType.POWER_TRANSITION
    ] == [
        EventType.START,
        EventType.STOP,
    ]
    stop = events[-1]
    assert stop.features["run_duration_s"] == 190
    assert stop.features["operating_running_lower_w"] > 400
    assert stop.features["pump_running_w"] == 410
    assert stop.features["post_power_median_w"] == 177
    assert stop.features["stop_power_w"] == 410
    # The mains lose only the pump, not the residual load on the same circuit.
    edge = NilmEdge(stop.timestamp, -233, direction="off")
    match = attribute_known_loads([edge], [stop]).matched_edges[0]
    assert match.explained_delta_w == -233
    feed(600, 405, 0.82, 278)
    assert feed(610, 410, 0.81, 279).state == "running"


@pytest.mark.parametrize("source", ["flow", "pressure", "both"])
def test_water_supported_pump_pattern_remains_electrical_when_flow_stops(source):
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        PumpWater,
    )

    def machine():
        return _machine(
            appliance_profile=ApplianceProfile.WELL_PUMP,
            on_threshold_w=100,
            off_threshold_w=40,
        )

    def feed(detector, second, on, water):
        return detector.process(
            replace(
                _sample(second, 410 if on else 177),
                power_factor=0.81 if on else 0.5,
                reactive_power=279 if on else 296,
            ),
            pump_water=water,
        )

    detector = machine()
    detector.process(_sample(0, 0))
    mapping = PumpWater(
        flow_entity="binary_sensor.pipe" if source != "pressure" else "",
        pressure_entity="sensor.line" if source != "flow" else "",
    )
    stops = []
    for start in (10, 150):
        for second in range(start, start + 100, 10):
            on = second < start + 70
            water = replace(
                mapping,
                flow=on if source != "pressure" else None,
                pressure_kpa=(360 if on else 395) if source != "flow" else None,
            )
            result = feed(detector, second, on, water)
            for event in result.events:
                if event.event_type is EventType.STOP:
                    stops.append(event)
                    detector.pump.learn(event)
    assert [event.features["pump_water_support"] for event in stops] == [source] * 2
    restored = machine()
    for event in stops:
        restored.pump.learn(event)
    # Water alone cannot start the pump or veto a genuine dry run.
    assert (
        feed(restored, 270, False, replace(mapping, flow=True)).snapshot.state == "off"
    )
    for second in range(280, 1000, 10):
        result = feed(restored, second, True, replace(mapping, flow=False))
    assert result.snapshot.state == "running"
    assert result.snapshot.pump_evidence == "water_pattern"

    # Stored water labels from other sensors cannot suppress a new start.
    for updated in (
        PumpWater(),
        replace(mapping, flow_entity="binary_sensor.replacement"),
        replace(mapping, pressure_entity="sensor.replacement"),
        replace(mapping, learning_enabled=False),
    ):
        changed = machine()
        for event in stops:
            changed.pump.learn(event)
        for second in (280, 290, 300):
            snapshot = feed(changed, second, False, updated).snapshot
        assert snapshot.state == "running"
        assert snapshot.pump_evidence != "water_pattern"


def test_pump_recovery_uses_prior_eligible_stops_from_same_sensor_after_restart():
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        PumpWater,
    )

    def run(history, rise=8, entity="sensor.line", enabled=True, flow=False):
        machine = _machine(appliance_profile=ApplianceProfile.WATER_PUMP)
        for event in history:
            machine.pump.learn(event)
        machine.process(_sample(0, 0))
        for second in range(10, 110, 10):
            active = second < 80
            result = machine.process(
                _sample(second, 410 if active else 0),
                pump_water=PumpWater(
                    pressure_kpa=300 if active else 300 + rise,
                    flow=active if flow else None,
                    pressure_entity=entity,
                    recovery_kpa=12,
                    learning_enabled=enabled,
                ),
            )
        return next(e for e in result.events if e.event_type is EventType.STOP)

    history = []
    for rise in (7, 9, 8, 8, 8):
        event = run(history, rise)
        assert event.features["pump_pressure_threshold_kpa"] == 12
        assert "pump_water_support" not in event.features
        history.append(event)
    learned = run(history)
    assert learned.features["pump_pressure_threshold_kpa"] == 4
    assert learned.features["pump_water_support"] == "pressure"
    assert (
        run(history, entity="sensor.other").features["pump_pressure_threshold_kpa"]
        == 12
    )
    assert "pump_pressure_rise_kpa" not in run(history, enabled=False).features
    excluded = replace(event, features={**event.features, "baseline_eligible": False})
    assert "pump_water_support" not in run([*history[:4], excluded]).features
    # A variable series falls back. Five independently confirmed stops can
    # distinguish a second device on the same circuit from a pump.
    noisy = [run([], rise) for rise in (-40, 1, 8, 15, 50)]
    assert run(noisy).features["pump_pressure_threshold_kpa"] == 12
    paired = [run([], 18, flow=True) for _ in range(5)]
    assert run(history + paired + [event]).features["pump_pressure_threshold_kpa"] == 9


@pytest.mark.parametrize("flow_ends,pressure_recovers", [(40, 40), (120, 80)])
def test_pump_stop_rejects_unrelated_water_changes_despite_old_match(
    flow_ends, pressure_recovers
):
    from custom_components.circuitsetup_energy_analyzer.models import CircuitEvent
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        PumpWater,
    )

    machine = _machine(appliance_profile=ApplianceProfile.WATER_PUMP)
    for second in (-200, -100):
        machine.pump.learn(
            CircuitEvent(
                _sample(second, 0).timestamp,
                "washer",
                EventType.STOP,
                features={
                    "pump_running_w": 177,
                    "pump_running_pf": 0.5,
                    "pump_water_support": "flow",
                    "pump_water_source": PumpWater().source_key,
                },
            )
        )
    machine.process(_sample(0, 0))
    for second in range(10, 110, 10):
        on = second < 80
        result = machine.process(
            replace(
                _sample(second, 410 if on else 177), power_factor=0.81 if on else 0.5
            ),
            pump_water=PumpWater(
                flow=second < flow_ends,
                pressure_kpa=360 if second < pressure_recovers else 395,
            ),
        )
    assert result.snapshot.state == "off"
    stop = next(event for event in result.events if event.event_type is EventType.STOP)
    assert "pump_water_support" not in stop.features


@pytest.mark.parametrize("standby", [0, 18, 90])
def test_single_electrical_stop_cannot_veto_a_new_low_speed_pump_start(standby):
    machine = _machine(appliance_profile=ApplianceProfile.WELL_PUMP)
    machine.process(_sample(0, 0))
    for second in range(10, 110, 10):
        high = second < 80
        result = machine.process(
            replace(
                _sample(second, 410 if high else 177),
                power_factor=0.81 if high else 0.5,
            )
        )
    stop = next(event for event in result.events if event.event_type is EventType.STOP)
    machine.pump.learn(stop)
    residual = replace(_sample(110, 177), power_factor=0.5)
    assert machine.process(residual).snapshot.pump_evidence == "background"
    # The original residual ends, but the circuit may still have other loads.
    for second in range(120, 180, 10):
        machine.process(_sample(second, standby))
    for second in range(180, 280, 10):
        result = machine.process(replace(_sample(second, 177), power_factor=0.5))
    assert result.snapshot.state == "running"


@pytest.mark.parametrize("late", [False, True])
def test_water_learning_rejects_reused_reports_and_changes_late_in_dwell(late):
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        PumpWater,
    )

    machine = _machine(
        appliance_profile=ApplianceProfile.WELL_PUMP, off_dwell_seconds=60
    )
    machine.process(_sample(0, 0))
    for second in range(10, 150, 10):
        running = second < 80
        using_water = second < (130 if late else 80)
        stamp = _sample(second if late or not running else 10, 0).timestamp
        result = machine.process(
            _sample(second, 410 if running else 0),
            pump_water=PumpWater(
                flow=using_water,
                pressure_kpa=360 if using_water else 395,
                pressure_at=stamp,
                flow_at=stamp,
            ),
        )
    stop = next(event for event in result.events if event.event_type is EventType.STOP)
    assert "pump_water_support" not in stop.features


def test_pump_keeps_running_when_watts_and_var_fall_proportionally():
    machine = _machine(
        appliance_profile=ApplianceProfile.POOL_PUMP,
        on_threshold_w=100,
        off_threshold_w=40,
    )
    machine.process(_sample(0, 0))
    for second in range(10, 200, 10):
        watts = 1000 if second < 100 else 300
        result = machine.process(
            replace(
                _sample(second, watts), power_factor=0.8, reactive_power=0.75 * watts
            )
        )
        if second >= 100:
            assert result.snapshot.state == "running"


def test_pump_watt_only_or_misaligned_evidence_keeps_hysteresis():
    machine = _machine(
        appliance_profile=ApplianceProfile.WELL_PUMP,
        on_threshold_w=100,
        off_threshold_w=40,
    )
    for second in range(0, 100, 10):
        sample = _sample(second, 0 if second == 0 else 410)
        machine.process(replace(sample, power_factor=0.81, reactive_power=279))
    for second in range(100, 200, 10):
        now = _sample(second, 0).timestamp
        stale = now - timedelta(seconds=90)
        result = machine.process(
            NormalizedCircuitSample(
                timestamp=now,
                circuit_id="washer",
                real_power=177,
                power_factor=0.50,
                reactive_power=296,
                source_updated_at_by_role=(
                    (SensorRole.REAL_POWER, now),
                    (SensorRole.POWER_FACTOR, stale),
                    (SensorRole.REACTIVE_POWER, stale),
                ),
            )
        )
        assert result.snapshot.state == "running"
    assert result.snapshot.pump_evidence == "power_only"


def test_resolve_operating_detection_profiles_are_valid() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        resolve_operating_detection,
    )

    for profile in ApplianceProfile:
        resolved = resolve_operating_detection(
            CircuitConfig(
                circuit_id=profile.value,
                name=profile.value.title(),
                appliance_profile=profile,
                mode=CircuitMode.MAINS_NILM
                if profile is ApplianceProfile.MAINS_NILM
                else CircuitMode.SINGLE_PHASE,
            )
        )
        assert resolved.profile.on_threshold_w > resolved.profile.off_threshold_w >= 0.0
        assert resolved.profile.on_dwell_seconds >= 0.0
        assert resolved.profile.off_dwell_seconds >= 0.0
        assert resolved.profile.merge_gap_seconds >= 0.0
        assert resolved.profile.max_sample_gap_seconds > 0.0


def test_mixed_mode_uses_generic_thresholds_without_losing_metadata() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        resolve_operating_detection,
    )

    resolved = resolve_operating_detection(
        CircuitConfig(
            circuit_id="fridge",
            name="Fridge",
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            mode=CircuitMode.MIXED,
        )
    )

    assert resolved.profile.on_threshold_w == 80.0
    assert resolved.profile.off_threshold_w == 30.0
    assert resolved.appliance_profile is ApplianceProfile.REFRIGERATOR
    assert resolved.circuit_mode is CircuitMode.MIXED


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        (ApplianceProfile.DISHWASHER, (20.0, 8.0, 15.0, 90.0, 300.0, 600.0)),
        (
            ApplianceProfile.THREE_D_PRINTER,
            (35.0, 20.0, 10.0, 90.0, 180.0, 600.0),
        ),
        (
            ApplianceProfile.MINI_SPLIT,
            (100.0, 40.0, 30.0, 180.0, 300.0, 600.0),
        ),
        (
            ApplianceProfile.HEAT_PUMP,
            (500.0, 200.0, 10.0, 60.0, 120.0, 600.0),
        ),
    ],
)
def test_signature_specific_operating_defaults(
    profile: ApplianceProfile,
    expected: tuple[float, float, float, float, float, float],
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        resolve_operating_detection,
    )

    resolved = resolve_operating_detection(
        CircuitConfig(
            circuit_id=profile.value,
            name=profile.value,
            appliance_profile=profile,
            mode=CircuitMode.SINGLE_PHASE,
        )
    ).profile

    assert (
        resolved.on_threshold_w,
        resolved.off_threshold_w,
        resolved.on_dwell_seconds,
        resolved.off_dwell_seconds,
        resolved.merge_gap_seconds,
        resolved.max_sample_gap_seconds,
    ) == expected


def test_resolve_operating_detection_user_override_wins() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingThresholdSource,
        resolve_operating_detection,
    )

    config = CircuitConfig(
        circuit_id="washer",
        name="Washer",
        appliance_profile=ApplianceProfile.WASHER,
        mode=CircuitMode.SINGLE_PHASE,
    )

    resolved = resolve_operating_detection(
        config,
        overrides={
            "operating_on_threshold_w": 42.0,
            "operating_off_threshold_w": 18.0,
            "operating_on_dwell_seconds": 12.0,
            "operating_off_dwell_seconds": 55.0,
            "operating_merge_gap_seconds": 90.0,
        },
    )

    assert resolved.source is OperatingThresholdSource.USER_OVERRIDE
    assert resolved.profile.on_threshold_w == 42.0
    assert resolved.profile.off_threshold_w == 18.0
    assert resolved.profile.on_dwell_seconds == 12.0
    assert resolved.profile.off_dwell_seconds == 55.0
    assert resolved.profile.merge_gap_seconds == 90.0


def test_resolve_operating_detection_rejects_invalid_override() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        resolve_operating_detection,
    )

    config = CircuitConfig(
        circuit_id="washer",
        name="Washer",
        appliance_profile=ApplianceProfile.WASHER,
        mode=CircuitMode.SINGLE_PHASE,
    )

    with pytest.raises(ValueError):
        resolve_operating_detection(
            config,
            overrides={
                "operating_on_threshold_w": 10.0,
                "operating_off_threshold_w": 10.0,
            },
        )


def test_operating_state_machine_ignores_short_above_threshold_spike() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    first = machine.process(_sample(0, 5.0, circuit_id="fridge"))
    second = machine.process(_sample(5, 40.0, circuit_id="fridge"))
    third = machine.process(_sample(9, 6.0, circuit_id="fridge"))

    assert first.events == ()
    assert second.events == ()
    assert third.events == ()
    assert third.snapshot.state is OperatingState.OFF
    assert third.snapshot.stable_state is OperatingState.OFF


def test_operating_state_machine_confirms_start_after_on_dwell() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    pending = machine.process(_sample(5, 40.0, circuit_id="fridge"))
    confirmed = machine.process(_sample(16, 42.0, circuit_id="fridge"))

    assert pending.snapshot.state is OperatingState.PENDING_ON
    assert [event.event_type for event in confirmed.events] == [EventType.START]
    assert confirmed.snapshot.state is OperatingState.RUNNING
    assert confirmed.snapshot.stable_state is OperatingState.RUNNING


def test_operating_state_machine_ignores_short_below_threshold_dip() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OPERATING_IDLE_SAMPLE_COUNT,
        OPERATING_RUNNING_SAMPLE_COUNT,
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    machine.process(_sample(0, 4.0, circuit_id="fridge"))
    machine.process(_sample(1, 4.0, circuit_id="fridge"))
    machine.process(_sample(2, 5.0, circuit_id="fridge"))
    machine.process(_sample(3, 6.0, circuit_id="fridge"))
    machine.process(_sample(4, 40.0, circuit_id="fridge"))
    machine.process(_sample(16, 42.0, circuit_id="fridge"))
    machine.process(_sample(17, 80.0, circuit_id="fridge"))
    machine.process(_sample(18, 90.0, circuit_id="fridge"))
    machine.process(_sample(19, 100.0, circuit_id="fridge"))

    pending = machine.process(_sample(20, 8.0, circuit_id="fridge"))
    recovered = machine.process(_sample(35, 35.0, circuit_id="fridge"))
    machine.process(_sample(36, 80.0, circuit_id="fridge"))
    machine.process(_sample(37, 90.0, circuit_id="fridge"))
    machine.process(_sample(38, 100.0, circuit_id="fridge"))
    machine.process(_sample(39, 8.0, circuit_id="fridge"))
    stopped = machine.process(_sample(60, 7.0, circuit_id="fridge"))

    assert pending.snapshot.state is OperatingState.PENDING_OFF
    assert recovered.events == ()
    assert recovered.snapshot.state is OperatingState.RUNNING
    assert recovered.snapshot.stable_state is OperatingState.RUNNING
    assert stopped.events[0].features[OPERATING_IDLE_SAMPLE_COUNT] == 3
    assert stopped.events[0].features[OPERATING_RUNNING_SAMPLE_COUNT] == 6


@pytest.mark.parametrize(
    ("before_w", "after_w", "expected_delta_w"),
    ((500.0, 900.0, 400.0), (900.0, 500.0, -400.0)),
)
def test_running_power_step_emits_confirmed_transition_evidence(
    before_w: float,
    after_w: float,
    expected_delta_w: float,
) -> None:
    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0),
        (5, before_w),
        (15, before_w),
        (20, before_w),
        (25, before_w),
        (30, after_w),
        (35, after_w),
        (40, after_w),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    transitions = [
        event for event in events if event.event_type is EventType.POWER_TRANSITION
    ]
    assert len(transitions) == 1
    transition = transitions[0]
    assert transition.timestamp == _sample(30, after_w, circuit_id="fridge").timestamp
    assert transition.features["transition_delta_w"] == expected_delta_w
    assert transition.features["pre_power_median_w"] == before_w
    assert transition.features["post_power_median_w"] == after_w
    assert transition.features["pre_power_spread_w"] == 0.0
    assert transition.features["post_power_spread_w"] == 0.0
    assert transition.features["transition_kind"] == "step"
    assert transition.features["lifecycle_state_before"] == "running"
    assert transition.features["lifecycle_state_after"] == "running"
    assert transition.features["transition_evidence_version"] == 1
    assert transition.features["transition_quality"] == "measured"


def test_running_power_steps_do_not_duplicate_lifecycle_events_or_cycles() -> None:
    from custom_components.circuitsetup_energy_analyzer.cycles import (
        summarize_circuit_cycles,
    )

    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0),
        (5, 500.0),
        (15, 500.0),
        (20, 500.0),
        (25, 500.0),
        (30, 900.0),
        (35, 900.0),
        (40, 900.0),
        (50, 5.0),
        (70, 5.0),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    assert [event.event_type for event in events] == [
        EventType.START,
        EventType.POWER_TRANSITION,
        EventType.STOP,
    ]
    summary = summarize_circuit_cycles(
        events,
        circuit_id="fridge",
        now=_sample(70, 5.0, circuit_id="fridge").timestamp,
        merge_gap_seconds=60.0,
    )
    assert summary.completed_cycle_count == 1


def test_running_power_step_ignores_short_spikes_and_unsettled_ramps() -> None:
    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0),
        (5, 500.0),
        (15, 500.0),
        (20, 500.0),
        (25, 500.0),
        (30, 900.0),
        (35, 500.0),
        (40, 550.0),
        (45, 600.0),
        (50, 650.0),
        (55, 700.0),
        (60, 750.0),
        (65, 800.0),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    assert EventType.POWER_TRANSITION not in [event.event_type for event in events]


def test_running_power_step_cooldown_prevents_duplicate_plateau_events() -> None:
    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0),
        (5, 500.0),
        (15, 500.0),
        (20, 500.0),
        (25, 500.0),
        (30, 900.0),
        (35, 900.0),
        (40, 900.0),
        (45, 900.0),
        (50, 900.0),
        (55, 900.0),
        (60, 900.0),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    assert [event.event_type for event in events].count(EventType.POWER_TRANSITION) == 1


def test_running_power_step_rejects_continuous_gradual_ramp() -> None:
    machine = _machine()
    events = []
    samples = [(0, 5.0), (5, 500.0), (15, 500.0), (20, 500.0), (25, 500.0)]
    samples.extend(
        (seconds, 500.0 + (seconds - 25) * 4.0)
        for seconds in range(30, 190, 5)
    )
    samples.extend(((190, 1140.0), (195, 1140.0), (200, 1140.0)))
    for seconds, watts in samples:
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    assert EventType.POWER_TRANSITION not in [event.event_type for event in events]


def test_running_power_step_rejects_early_spike_without_stable_pre_plateau() -> None:
    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0),
        (5, 500.0),
        (15, 500.0),
        (20, 900.0),
        (25, 500.0),
        (30, 500.0),
        (35, 500.0),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    assert EventType.POWER_TRANSITION not in [event.event_type for event in events]


def test_rejected_running_step_does_not_reuse_stale_pre_plateau() -> None:
    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0), (5, 500.0), (15, 500.0), (20, 500.0), (25, 500.0),
        (30, 900.0), (35, 1200.0), (40, 900.0), (45, 900.0), (50, 900.0),
        (55, 900.0), (90, 900.0), (95, 900.0), (100, 1300.0),
        (105, 1300.0), (110, 1300.0),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    transitions = [
        event for event in events if event.event_type is EventType.POWER_TRANSITION
    ]
    assert len(transitions) == 1
    assert transitions[0].features["pre_power_median_w"] == 900.0
    assert transitions[0].features["post_power_median_w"] == 1300.0


def test_pending_off_cancellation_clears_running_step_candidate() -> None:
    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0), (5, 500.0), (15, 500.0), (20, 500.0), (25, 500.0),
        (30, 900.0), (35, 5.0), (40, 700.0), (45, 700.0), (50, 700.0),
        (55, 1100.0), (60, 1100.0), (65, 1100.0),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    transitions = [
        event for event in events if event.event_type is EventType.POWER_TRANSITION
    ]
    assert len(transitions) == 1
    assert transitions[0].features["pre_power_median_w"] == 700.0
    assert transitions[0].features["post_power_median_w"] == 1100.0


def test_expired_running_step_candidate_cannot_reuse_frozen_pre_plateau() -> None:
    machine = _machine()
    events = []
    for seconds, watts in (
        (0, 5.0), (5, 500.0), (15, 500.0), (20, 500.0), (25, 500.0),
        (30, 900.0), (70, 920.0), (110, 910.0), (150, 905.0),
        (160, 900.0), (165, 900.0), (170, 900.0), (175, 1300.0),
        (180, 1300.0), (185, 1300.0),
    ):
        events.extend(
            machine.process(_sample(seconds, watts, circuit_id="fridge")).events
        )

    transitions = [
        event for event in events if event.event_type is EventType.POWER_TRANSITION
    ]
    assert len(transitions) == 1
    assert transitions[0].features["pre_power_median_w"] == 900.0
    assert transitions[0].features["post_power_median_w"] == 1300.0


def test_operating_state_machine_confirms_stop_after_off_dwell() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    machine.process(_sample(5, 40.0, circuit_id="fridge"))
    machine.process(_sample(16, 42.0, circuit_id="fridge"))
    machine.process(_sample(20, 8.0, circuit_id="fridge"))
    confirmed = machine.process(_sample(41, 6.0, circuit_id="fridge"))

    assert [event.event_type for event in confirmed.events] == [EventType.STOP]
    assert confirmed.snapshot.state is OperatingState.OFF
    assert confirmed.snapshot.stable_state is OperatingState.OFF


def test_completed_stop_records_stable_cycle_power_boundaries() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OPERATING_IDLE_SAMPLE_COUNT,
        OPERATING_IDLE_UPPER_W,
        OPERATING_RUNNING_LOWER_W,
        OPERATING_RUNNING_SAMPLE_COUNT,
    )

    machine = _machine()
    machine.process(_sample(0, 4.0))
    machine.process(_sample(1, 4.0))
    machine.process(_sample(2, 5.0))
    machine.process(_sample(3, 6.0))
    machine.process(_sample(4, 50.0))
    machine.process(_sample(15, 55.0))
    machine.process(_sample(16, 80.0))
    machine.process(_sample(17, 90.0))
    machine.process(_sample(18, 100.0))
    machine.process(_sample(19, 8.0))
    stopped = machine.process(_sample(40, 7.0))

    stop = stopped.events[0]
    assert stop.event_type is EventType.STOP
    assert stop.features[OPERATING_IDLE_UPPER_W] == 6.0
    assert stop.features[OPERATING_RUNNING_LOWER_W] == 80.0
    assert stop.features[OPERATING_IDLE_SAMPLE_COUNT] == 3
    assert stop.features[OPERATING_RUNNING_SAMPLE_COUNT] == 3


def test_completed_cycles_keep_independent_power_boundaries() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OPERATING_IDLE_SAMPLE_COUNT,
        OPERATING_IDLE_UPPER_W,
        OPERATING_RUNNING_LOWER_W,
        OPERATING_RUNNING_SAMPLE_COUNT,
    )

    machine = _machine()
    for seconds in range(4):
        machine.process(_sample(seconds, 20.0))
    machine.process(_sample(4, 50.0))
    machine.process(_sample(15, 55.0))
    for seconds, watts in ((16, 80.0), (17, 90.0), (18, 100.0)):
        machine.process(_sample(seconds, watts))
    machine.process(_sample(19, 8.0))
    first_stop = machine.process(_sample(40, 7.0)).events[0]

    for seconds in range(41, 44):
        machine.process(_sample(seconds, 2.0))
    machine.process(_sample(44, 50.0))
    machine.process(_sample(55, 55.0))
    for seconds, watts in ((56, 40.0), (57, 50.0), (58, 60.0)):
        machine.process(_sample(seconds, watts))
    machine.process(_sample(59, 8.0))
    second_stop = machine.process(_sample(80, 7.0)).events[0]

    assert first_stop.features[OPERATING_IDLE_UPPER_W] == 20.0
    assert first_stop.features[OPERATING_IDLE_SAMPLE_COUNT] == 3
    assert second_stop.features[OPERATING_IDLE_UPPER_W] == 2.0
    assert second_stop.features[OPERATING_RUNNING_LOWER_W] == 40.0
    assert second_stop.features[OPERATING_IDLE_SAMPLE_COUNT] == 3
    assert second_stop.features[OPERATING_RUNNING_SAMPLE_COUNT] == 3


def test_unavailable_stop_omits_learned_cycle_boundaries() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OPERATING_IDLE_UPPER_W,
        OPERATING_RUNNING_LOWER_W,
    )

    machine = _machine(max_sample_gap_seconds=30.0)
    machine.process(_sample(0, 4.0))
    machine.process(_sample(1, 5.0))
    machine.process(_sample(2, 6.0))
    machine.process(_sample(3, 7.0))
    machine.process(_sample(5, 40.0))
    machine.process(_sample(16, 42.0))
    machine.process(_sample(17, 80.0))
    machine.process(_sample(18, 90.0))
    machine.process(_sample(19, 100.0))
    machine.process(_sample(30, None))
    unavailable = machine.process(_sample(50, None))

    stop = unavailable.events[0]
    assert stop.event_type is EventType.STOP
    assert OPERATING_IDLE_UPPER_W not in stop.features
    assert OPERATING_RUNNING_LOWER_W not in stop.features


def test_operating_state_machine_continued_running_preserves_state_since() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingState,
    )

    machine = _machine()

    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    machine.process(_sample(5, 40.0, circuit_id="fridge"))
    confirmed = machine.process(_sample(16, 42.0, circuit_id="fridge"))
    continued = machine.process(_sample(60, 44.0, circuit_id="fridge"))

    assert confirmed.snapshot.state is OperatingState.RUNNING
    assert continued.snapshot.state is OperatingState.RUNNING
    assert continued.snapshot.state_since == confirmed.snapshot.state_since
    assert continued.snapshot.last_sample_at == _sample(60, 44.0).timestamp


def test_operating_state_machine_continued_off_preserves_state_since() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingState,
    )

    machine = _machine()

    first = machine.process(_sample(0, 5.0, circuit_id="fridge"))
    continued = machine.process(_sample(60, 6.0, circuit_id="fridge"))

    assert first.snapshot.state is OperatingState.OFF
    assert continued.snapshot.state is OperatingState.OFF
    assert continued.snapshot.state_since == first.snapshot.state_since
    assert continued.snapshot.last_sample_at == _sample(60, 6.0).timestamp


def test_zero_on_dwell_records_a_single_sample_pump_run() -> None:
    machine = _machine(
        appliance_profile=ApplianceProfile.SUMP_PUMP,
        on_dwell_seconds=0,
        off_dwell_seconds=30,
    )
    machine.process(_sample(0, 3, circuit_id="pump"))
    high = _sample(10, 690, circuit_id="pump")
    low = _sample(20, 3, circuit_id="pump")

    start = machine.process(high)
    assert [(e.event_type, e.timestamp) for e in start.events] == [
        (EventType.START, high.timestamp)
    ]
    assert machine.process(high).events == ()
    assert machine.process(low).events == ()
    stop = machine.process(_sample(50, 3, circuit_id="pump"))
    assert [(e.event_type, e.timestamp) for e in stop.events] == [
        (EventType.STOP, low.timestamp)
    ]


def test_zero_on_dwell_does_not_invent_a_start_when_already_running() -> None:
    machine = _machine(on_dwell_seconds=0)

    assert machine.process(_sample(0, 100)).events == ()
    assert machine.process(_sample(10, 100)).events == ()


def test_operating_state_machine_cancelled_pending_on_preserves_off_start() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingState,
    )

    machine = _machine()

    off = machine.process(_sample(0, 5.0, circuit_id="fridge"))
    pending = machine.process(_sample(5, 40.0, circuit_id="fridge"))
    cancelled = machine.process(_sample(9, 6.0, circuit_id="fridge"))

    assert pending.snapshot.state is OperatingState.PENDING_ON
    assert pending.snapshot.candidate_since == _sample(5, 40.0).timestamp
    assert cancelled.snapshot.state is OperatingState.OFF
    assert cancelled.snapshot.candidate_since is None
    assert cancelled.snapshot.state_since == off.snapshot.state_since


def test_operating_state_machine_cancelled_pending_off_preserves_running_start(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingState,
    )

    machine = _machine()

    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    machine.process(_sample(5, 40.0, circuit_id="fridge"))
    running = machine.process(_sample(16, 42.0, circuit_id="fridge"))
    pending = machine.process(_sample(20, 8.0, circuit_id="fridge"))
    cancelled = machine.process(_sample(25, 35.0, circuit_id="fridge"))

    assert pending.snapshot.state is OperatingState.PENDING_OFF
    assert pending.snapshot.candidate_since == _sample(20, 8.0).timestamp
    assert cancelled.snapshot.state is OperatingState.RUNNING
    assert cancelled.snapshot.candidate_since is None
    assert cancelled.snapshot.state_since == running.snapshot.state_since


def test_operating_state_machine_long_gap_pending_reset_preserves_stable_since(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingState,
    )

    machine = _machine(max_sample_gap_seconds=30.0)

    off = machine.process(_sample(0, 5.0, circuit_id="fridge"))
    pending = machine.process(_sample(5, 40.0, circuit_id="fridge"))
    reset = machine.process(_sample(40, 6.0, circuit_id="fridge"))

    assert pending.snapshot.state is OperatingState.PENDING_ON
    assert reset.snapshot.state is OperatingState.OFF
    assert reset.snapshot.candidate_since is None
    assert reset.snapshot.state_since == off.snapshot.state_since


def test_operating_state_machine_unknown_start_stop_does_not_emit_orphan_stop(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingState,
    )

    machine = _machine()

    machine.process(_sample(0, 40.0, circuit_id="fridge"))
    initial_running = machine.process(_sample(12, 42.0, circuit_id="fridge"))
    pending_stop = machine.process(_sample(20, 8.0, circuit_id="fridge"))
    stopped = machine.process(_sample(41, 6.0, circuit_id="fridge"))

    assert initial_running.events == ()
    assert initial_running.snapshot.state is OperatingState.RUNNING
    assert pending_stop.snapshot.state is OperatingState.PENDING_OFF
    assert stopped.events == ()
    assert stopped.snapshot.state is OperatingState.OFF


def test_operating_state_machine_does_not_emit_false_start_on_initial_high_power(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    first = machine.process(_sample(0, 40.0, circuit_id="fridge"))
    second = machine.process(_sample(12, 42.0, circuit_id="fridge"))

    assert first.events == ()
    assert second.events == ()
    assert second.snapshot.state is OperatingState.RUNNING
    assert second.snapshot.stable_state is OperatingState.RUNNING


def test_operating_state_machine_initial_high_waits_for_on_dwell() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    first = machine.process(_sample(0, 40.0, circuit_id="fridge"))
    second = machine.process(_sample(5, 42.0, circuit_id="fridge"))
    third = machine.process(_sample(12, 43.0, circuit_id="fridge"))

    assert first.events == ()
    assert second.events == ()
    assert second.snapshot.state is OperatingState.PENDING_ON
    assert second.snapshot.stable_state is OperatingState.UNKNOWN
    assert third.events == ()
    assert third.snapshot.state is OperatingState.RUNNING
    assert third.snapshot.stable_state is OperatingState.RUNNING


def test_operating_state_machine_confirmed_events_keep_threshold_crossing_time(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=45.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    machine.process(_sample(30, 300.0, circuit_id="fridge"))
    start = machine.process(_sample(60, 300.0, circuit_id="fridge"))
    stop_pending = machine.process(_sample(120, 0.0, circuit_id="fridge"))
    stop = machine.process(_sample(180, 0.0, circuit_id="fridge"))

    assert stop_pending.events == ()
    assert (
        start.events[0].timestamp
        == _sample(30, 300.0, circuit_id="fridge").timestamp
    )
    assert (
        stop.events[0].timestamp
        == _sample(120, 0.0, circuit_id="fridge").timestamp
    )
    assert stop.events[0].features["run_duration_s"] == 90.0


def test_operating_state_machine_ignores_duplicate_and_out_of_order_samples() -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OPERATING_IDLE_SAMPLE_COUNT,
        OPERATING_RUNNING_SAMPLE_COUNT,
        OperatingDetectionProfile,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=600.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    machine.process(_sample(0, 4.0, circuit_id="fridge"))
    machine.process(_sample(1, 4.0, circuit_id="fridge"))
    machine.process(_sample(2, 5.0, circuit_id="fridge"))
    machine.process(_sample(3, 6.0, circuit_id="fridge"))
    duplicate_off = machine.process(_sample(3, 6.0, circuit_id="fridge"))
    out_of_order_off = machine.process(_sample(2, 5.0, circuit_id="fridge"))
    machine.process(_sample(4, 40.0, circuit_id="fridge"))
    confirmed = machine.process(_sample(16, 42.0, circuit_id="fridge"))
    machine.process(_sample(17, 80.0, circuit_id="fridge"))
    duplicate_running = machine.process(_sample(17, 80.0, circuit_id="fridge"))
    out_of_order_running = machine.process(_sample(16, 42.0, circuit_id="fridge"))
    machine.process(_sample(18, 90.0, circuit_id="fridge"))
    machine.process(_sample(19, 100.0, circuit_id="fridge"))
    machine.process(_sample(20, 8.0, circuit_id="fridge"))
    stopped = machine.process(_sample(41, 7.0, circuit_id="fridge"))

    assert duplicate_off.events == ()
    assert out_of_order_off.events == ()
    assert duplicate_running.events == ()
    assert out_of_order_running.events == ()
    assert [event.event_type for event in confirmed.events] == [EventType.START]
    assert stopped.events[0].features[OPERATING_IDLE_SAMPLE_COUNT] == 3
    assert stopped.events[0].features[OPERATING_RUNNING_SAMPLE_COUNT] == 3


def test_operating_state_machine_marks_state_unavailable_after_missing_power_grace(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=30.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    machine.process(_sample(5, 40.0, circuit_id="fridge"))
    machine.process(_sample(16, 42.0, circuit_id="fridge"))

    brief_gap = machine.process(_sample(30, None, circuit_id="fridge"))
    extended_gap = machine.process(_sample(50, None, circuit_id="fridge"))

    assert brief_gap.snapshot.state is OperatingState.RUNNING
    assert brief_gap.snapshot.stable_state is OperatingState.RUNNING
    assert extended_gap.snapshot.state is OperatingState.UNAVAILABLE
    assert extended_gap.snapshot.stable_state is OperatingState.UNAVAILABLE
    assert [event.event_type for event in extended_gap.events] == [EventType.STOP]
    assert extended_gap.events[0].timestamp == _sample(
        46,
        0.0,
        circuit_id="fridge",
    ).timestamp


def test_operating_state_machine_closes_running_cycle_when_gap_turns_unavailable(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.cycles import (
        summarize_circuit_cycles,
    )
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=30.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    events = []
    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    machine.process(_sample(5, 40.0, circuit_id="fridge"))
    start = machine.process(_sample(16, 42.0, circuit_id="fridge"))
    events.extend(start.events)
    machine.process(_sample(30, None, circuit_id="fridge"))
    unavailable = machine.process(_sample(50, None, circuit_id="fridge"))
    events.extend(unavailable.events)
    settled = machine.process(_sample(70, 5.0, circuit_id="fridge"))

    assert unavailable.snapshot.state is OperatingState.UNAVAILABLE
    assert unavailable.snapshot.stable_state is OperatingState.UNAVAILABLE
    assert [event.event_type for event in unavailable.events] == [EventType.STOP]
    assert unavailable.events[0].timestamp == _sample(
        46,
        0.0,
        circuit_id="fridge",
    ).timestamp
    assert unavailable.events[0].features["stop_power_w"] == 42.0
    assert unavailable.events[0].features["run_duration_s"] == 41.0
    assert settled.events == ()
    assert settled.snapshot.state is OperatingState.OFF
    assert settled.snapshot.stable_state is OperatingState.OFF

    summary = summarize_circuit_cycles(
        events,
        circuit_id="fridge",
        now=_sample(70, 5.0, circuit_id="fridge").timestamp,
        merge_gap_seconds=60.0,
    )

    assert summary.status == "idle"
    assert summary.completed_cycle_count == 1
    assert summary.runtime_seconds == 41.0
    assert summary.active_cycle_seconds == 0.0


def test_confirmed_start_includes_synchronized_transition_evidence() -> None:
    import json

    machine = _machine()
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 120.0, circuit_id="fridge"))
    start = machine.process(_sample(15, 120.0, circuit_id="fridge")).events[0]

    assert start.timestamp == _sample(5, 120.0, circuit_id="fridge").timestamp
    assert start.features["startup_power_w"] == 120.0
    assert start.features["pre_power_median_w"] == 20.0
    assert start.features["post_power_median_w"] == 120.0
    assert start.features["transition_delta_w"] == 100.0
    assert start.features["pre_power_spread_w"] == 0.0
    assert start.features["post_power_spread_w"] == 0.0
    assert start.features["transition_spread_w"] == 0.0
    assert start.features["pre_sample_count"] == 1
    assert start.features["post_sample_count"] == 2
    assert start.features["transition_evidence_version"] == 1
    assert start.features["transition_quality"] == "measured"
    assert start.features["transition_timestamp"] == "2026-06-18T12:00:05+00:00"
    assert start.features["transition_window_start"] == "2026-06-18T12:00:00+00:00"
    assert start.features["transition_window_end"] == "2026-06-18T12:00:05+00:00"
    assert start.features["transition_timing_uncertainty_s"] == 5.0
    json.dumps(dict(start.features), allow_nan=False)


def test_confirmed_start_with_w_only_samples_keeps_legacy_feature_shape() -> None:
    machine = _machine()
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 120.0, circuit_id="fridge"))
    start = machine.process(_sample(15, 120.0, circuit_id="fridge")).events[0]

    assert "transition_electrical_evidence_version" not in start.features
    assert not any(
        key.startswith(
            ("transition_var_", "transition_leg_a_w_", "transition_leg_b_w_")
        )
        or key
        in {
            "transition_delta_var",
            "transition_delta_leg_a_w",
            "transition_delta_leg_b_w",
        }
        for key in start.features
    )


def test_confirmed_start_includes_aligned_var_and_leg_transition_evidence() -> None:
    machine = _machine()
    machine.process(_electrical_transition_sample(0, 20.0, 10.0, 12.0, 8.0))
    machine.process(_electrical_transition_sample(5, 120.0, 40.0, 72.0, 48.0))
    start = machine.process(
        _electrical_transition_sample(15, 120.0, 40.0, 72.0, 48.0)
    ).events[0]

    assert start.features["transition_electrical_evidence_version"] == 1
    assert start.features["transition_delta_var"] == 30.0
    assert start.features["transition_var_pre_median"] == 10.0
    assert start.features["transition_var_post_median"] == 40.0
    assert start.features["transition_var_coverage"] == 1.0
    assert start.features["transition_var_alignment_status"] == "aligned"
    assert start.features["transition_var_convention"] == "signed_var_v1"
    assert start.features["transition_delta_leg_a_w"] == 60.0
    assert start.features["transition_delta_leg_b_w"] == 40.0
    assert start.features["transition_leg_a_w_coverage"] == 1.0
    assert start.features["transition_leg_b_w_coverage"] == 1.0
    assert start.features["transition_leg_a_w_alignment_status"] == "aligned"
    assert start.features["transition_leg_b_w_alignment_status"] == "aligned"


def test_confirmed_start_marks_missing_var_evidence_unknown() -> None:
    machine = _machine()
    machine.process(_electrical_transition_sample(0, 20.0, None, 12.0, 8.0))
    machine.process(_electrical_transition_sample(5, 120.0, None, 72.0, 48.0))
    start = machine.process(
        _electrical_transition_sample(15, 120.0, None, 72.0, 48.0)
    ).events[0]

    assert start.features["transition_var_alignment_status"] == "missing"
    assert "transition_delta_var" not in start.features


def test_confirmed_start_does_not_treat_fresh_w_as_fresh_var() -> None:
    def sample_with_stale_var(seconds: int, watts: float) -> NormalizedCircuitSample:
        sample = _electrical_transition_sample(seconds, watts, 10.0, 12.0, 8.0)
        return replace(
            sample,
            source_updated_at_by_role=(
                (SensorRole.REAL_POWER, sample.timestamp),
                (
                    SensorRole.REACTIVE_POWER,
                    sample.timestamp - timedelta(seconds=20),
                ),
            ),
        )

    machine = _machine()
    machine.process(sample_with_stale_var(0, 20.0))
    machine.process(sample_with_stale_var(5, 120.0))
    start = machine.process(sample_with_stale_var(15, 120.0)).events[0]

    assert start.features["transition_var_alignment_status"] == "stale"
    assert "transition_delta_var" not in start.features
    assert start.features["transition_delta_leg_a_w"] == 0.0


def test_confirmed_start_requires_explicit_real_source_time_for_leg_evidence() -> None:
    def sample_without_source_times(
        seconds: int,
        watts: float,
    ) -> NormalizedCircuitSample:
        return replace(
            _electrical_transition_sample(
                seconds,
                watts,
                None,
                watts * 0.6,
                watts * 0.4,
            ),
            source_updated_at_by_role=(),
        )

    machine = _machine()
    machine.process(sample_without_source_times(0, 20.0))
    machine.process(sample_without_source_times(5, 120.0))
    start = machine.process(sample_without_source_times(15, 120.0)).events[0]

    assert "transition_electrical_evidence_version" not in start.features
    assert "transition_delta_leg_a_w" not in start.features
    assert "transition_delta_leg_b_w" not in start.features


def test_confirmed_start_uses_post_plateau_median_not_confirmation_power() -> None:
    machine = _machine()
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 145.0, circuit_id="fridge"))
    machine.process(_sample(10, 122.0, circuit_id="fridge"))
    start = machine.process(_sample(15, 118.0, circuit_id="fridge")).events[0]

    assert start.features["startup_power_w"] == 118.0
    assert start.features["post_plateau_power_w"] == 122.0
    assert start.features["post_power_median_w"] == 122.0
    assert start.features["transition_delta_w"] == 102.0


def test_transition_features_use_plateau_medians_and_adjacent_boundaries() -> None:
    machine = _machine()
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 22.0, circuit_id="fridge"))
    machine.process(_sample(10, 18.0, circuit_id="fridge"))
    machine.process(_sample(15, 145.0, circuit_id="fridge"))
    machine.process(_sample(20, 118.0, circuit_id="fridge"))
    start = machine.process(_sample(25, 122.0, circuit_id="fridge")).events[0]

    assert start.features["pre_power_median_w"] == 20.0
    assert start.features["post_power_median_w"] == 122.0
    assert start.features["transition_delta_w"] == 102.0
    assert start.features["transition_window_start"] == "2026-06-18T12:00:10+00:00"
    assert start.features["transition_window_end"] == "2026-06-18T12:00:15+00:00"
    assert start.features["transition_timing_uncertainty_s"] == 5.0
    assert start.features["pre_sample_count"] == 3
    assert start.features["post_sample_count"] == 3
    assert start.features["transition_pre_sample_count"] == 3
    assert start.features["transition_post_sample_count"] == 3


def test_confirmed_stop_includes_signed_transition_evidence() -> None:
    machine = _machine(on_threshold_w=30.0, off_threshold_w=25.0)
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 120.0, circuit_id="fridge"))
    machine.process(_sample(15, 120.0, circuit_id="fridge"))
    machine.process(_sample(16, 120.0, circuit_id="fridge"))
    machine.process(_sample(20, 20.0, circuit_id="fridge"))
    machine.process(_sample(30, 15.0, circuit_id="fridge"))
    stop = machine.process(_sample(40, 25.0, circuit_id="fridge")).events[0]

    assert stop.timestamp == _sample(20, 20.0, circuit_id="fridge").timestamp
    assert stop.features["stop_power_w"] == 120.0
    assert stop.features["pre_power_median_w"] == 120.0
    assert stop.features["post_power_median_w"] == 20.0
    assert stop.features["post_plateau_power_w"] == 20.0
    assert stop.features["transition_delta_w"] == -100.0
    assert stop.features["transition_quality"] == "measured"


def test_cancelled_pending_transitions_do_not_leak_transition_evidence() -> None:
    machine = _machine()
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 120.0, circuit_id="fridge"))
    machine.process(_sample(8, 20.0, circuit_id="fridge"))
    machine.process(_sample(20, 130.0, circuit_id="fridge"))
    start = machine.process(_sample(30, 130.0, circuit_id="fridge")).events[0]

    assert start.features["post_power_median_w"] == 130.0
    assert start.features["post_sample_count"] == 2

    machine.process(_sample(31, 125.0, circuit_id="fridge"))
    machine.process(_sample(35, 10.0, circuit_id="fridge"))
    machine.process(_sample(40, 125.0, circuit_id="fridge"))
    machine.process(_sample(45, 125.0, circuit_id="fridge"))
    machine.process(_sample(50, 10.0, circuit_id="fridge"))
    stop = machine.process(
        _sample(70, 10.0, circuit_id="fridge")
    ).events[0]

    assert stop.features["pre_power_median_w"] == 125.0
    assert stop.features["post_power_median_w"] == 10.0
    assert stop.features["post_sample_count"] == 2


def test_invalid_gap_and_timestamp_samples_cannot_contaminate_transition_evidence(
) -> None:
    machine = _machine(max_sample_gap_seconds=30.0)
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 120.0, circuit_id="fridge"))
    machine.process(_sample(5, 999.0, circuit_id="fridge"))
    machine.process(_sample(4, 999.0, circuit_id="fridge"))
    machine.process(_sample(15, None, circuit_id="fridge"))
    machine.process(_sample(50, 20.0, circuit_id="fridge"))
    machine.process(_sample(60, 130.0, circuit_id="fridge"))
    start = machine.process(_sample(70, 130.0, circuit_id="fridge")).events[0]

    assert start.features["pre_power_median_w"] == 20.0
    assert start.features["post_power_median_w"] == 130.0
    assert start.features["transition_delta_w"] == 110.0


def test_unavailable_stop_is_legacy_fallback_without_fabricated_delta() -> None:
    machine = _machine(max_sample_gap_seconds=30.0)
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 120.0, circuit_id="fridge"))
    machine.process(_sample(15, 120.0, circuit_id="fridge"))
    machine.process(_sample(20, None, circuit_id="fridge"))
    stop = machine.process(_sample(50, None, circuit_id="fridge")).events[0]

    assert stop.features["stop_power_w"] == 120.0
    assert stop.features["transition_quality"] == "legacy_fallback"
    assert "transition_delta_w" not in stop.features
    assert "post_plateau_power_w" not in stop.features


def test_unavailable_stop_after_pending_off_drops_measured_transition_evidence(
) -> None:
    machine = _machine(
        on_threshold_w=30.0,
        off_threshold_w=25.0,
        max_sample_gap_seconds=30.0,
    )
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(5, 120.0, circuit_id="fridge"))
    machine.process(_sample(15, 120.0, circuit_id="fridge"))
    machine.process(_sample(16, 120.0, circuit_id="fridge"))
    machine.process(_sample(20, 20.0, circuit_id="fridge"))
    stop = machine.process(_sample(51, None, circuit_id="fridge")).events[0]

    assert stop.features["stop_power_w"] == 120.0
    assert stop.features["transition_quality"] == "legacy_fallback"
    assert "transition_delta_w" not in stop.features
    assert "post_plateau_power_w" not in stop.features


def test_transition_crossing_prunes_pre_context_older_than_sixty_seconds() -> None:
    machine = _machine(max_sample_gap_seconds=600.0)
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    machine.process(_sample(61, 120.0, circuit_id="fridge"))
    start = machine.process(_sample(71, 120.0, circuit_id="fridge")).events[0]

    assert start.features["pre_sample_count"] == 0
    assert start.features["post_sample_count"] == 2
    assert start.features["transition_quality"] == "partial"
    assert "transition_delta_w" not in start.features


def test_pending_transition_post_samples_remain_bounded_and_age_pruned() -> None:
    machine = _machine(on_dwell_seconds=100.0)
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    for seconds in range(1, 100, 5):
        machine.process(_sample(seconds, 120.0, circuit_id="fridge"))
    start = machine.process(_sample(101, 120.0, circuit_id="fridge")).events[0]

    assert start.features["post_sample_count"] == 12
    assert start.features["post_power_median_w"] == 120.0
    assert start.features["transition_window_end"] == "2026-06-18T12:00:01+00:00"
    assert start.features["transition_timing_uncertainty_s"] == 1.0


def test_pending_transition_post_window_excludes_samples_older_than_sixty_seconds(
) -> None:
    machine = _machine(on_dwell_seconds=100.0)
    machine.process(_sample(0, 20.0, circuit_id="fridge"))
    for seconds, watts in (
        (1, 100.0),
        (21, 110.0),
        (41, 120.0),
        (61, 130.0),
        (81, 140.0),
    ):
        machine.process(_sample(seconds, watts, circuit_id="fridge"))
    start = machine.process(_sample(101, 150.0, circuit_id="fridge")).events[0]

    assert start.features["post_sample_count"] == 4
    assert start.features["post_power_median_w"] == 135.0


def test_operating_state_machine_recovers_from_unavailable_without_false_start(
) -> None:
    from custom_components.circuitsetup_energy_analyzer.operating_detection import (
        OperatingDetectionProfile,
        OperatingState,
        OperatingStateMachine,
        OperatingThresholdSource,
        ResolvedOperatingDetection,
    )

    machine = OperatingStateMachine(
        ResolvedOperatingDetection(
            profile=OperatingDetectionProfile(
                on_threshold_w=25.0,
                off_threshold_w=10.0,
                on_dwell_seconds=10.0,
                off_dwell_seconds=20.0,
                merge_gap_seconds=60.0,
                max_sample_gap_seconds=30.0,
            ),
            source=OperatingThresholdSource.PROFILE_DEFAULT,
            appliance_profile=ApplianceProfile.REFRIGERATOR,
            circuit_mode=CircuitMode.SINGLE_PHASE,
        )
    )

    machine.process(_sample(0, 5.0, circuit_id="fridge"))
    machine.process(_sample(5, 40.0, circuit_id="fridge"))
    machine.process(_sample(16, 42.0, circuit_id="fridge"))
    machine.process(_sample(50, None, circuit_id="fridge"))

    pending = machine.process(_sample(60, 41.0, circuit_id="fridge"))
    recovered = machine.process(_sample(72, 43.0, circuit_id="fridge"))

    assert pending.snapshot.state is OperatingState.PENDING_ON
    assert pending.snapshot.stable_state is OperatingState.UNKNOWN
    assert pending.events == ()
    assert recovered.snapshot.state is OperatingState.RUNNING
    assert recovered.snapshot.stable_state is OperatingState.RUNNING
    assert recovered.events == ()
