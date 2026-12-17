from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite
from types import MappingProxyType
from typing import Any

from .baseline import score_deviation
from .local_time import TimeZone, local_date, local_day_end, local_day_start
from .models import (
    ApplianceProfile,
    BaselineStats,
    CircuitConfig,
    CircuitEvent,
    CircuitMode,
    EventType,
)
from .operating_detection import OPERATING_RUNNING_LOWER_W

RUN_CYCLE_DURATION_FEATURE = "run_cycle_duration_s"
PUMP_RUN_DURATION = "pump_run_duration_s"
PUMP_START_INTERVAL = "pump_start_interval_s"
RUN_CYCLE_DUTY_CYCLE_FEATURE = "run_cycle_daily_duty_cycle_percent"
RUN_CYCLE_START_COUNT_FEATURE = "run_cycle_daily_start_count"
RUN_CYCLE_RUNTIME_TODAY_FEATURE = "runtime_today_seconds"
MIN_CYCLE_BASELINE_CONFIDENCE = 0.6


@dataclass(frozen=True, slots=True)
class CircuitCycleSummary:
    """Today-scoped operating-cycle evidence for one circuit."""

    circuit_id: str
    date: str
    status: str
    start_count: int
    completed_cycle_count: int
    runtime_seconds: float
    average_cycle_seconds: float
    active_cycle_seconds: float
    duty_cycle_percent: float
    day_elapsed_seconds: float
    first_start: datetime | None = None
    last_start: datetime | None = None
    last_stop: datetime | None = None
    day_start: datetime | None = None


@dataclass(frozen=True, slots=True)
class RunSession:
    """Normalized run session built from confirmed transitions."""

    started_at: datetime
    stopped_at: datetime | None
    duration_seconds: float
    merged_transition_count: int
    active_intervals: tuple[tuple[datetime, datetime | None], ...] = ()
    start_event_id: str | None = None
    stop_event_id: str | None = None
    start_known: bool = True


@dataclass(frozen=True, slots=True)
class CycleAnomalyEvidence:
    """Selected run-cycle behavior evidence for one circuit."""

    feature: str
    message: str
    observed_value: float
    baseline_value: float
    score: float
    baseline_confidence: float
    features: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "features", MappingProxyType(dict(self.features)))


def summarize_circuit_cycles(
    events: Iterable[CircuitEvent],
    *,
    circuit_id: str,
    now: datetime,
    merge_gap_seconds: float = 0.0,
    time_zone: TimeZone = None,
) -> CircuitCycleSummary:
    """Summarize today's appliance run cycles from retained start/stop events."""
    day_start = _day_start_for_datetime(now, time_zone)
    sessions = build_normalized_run_sessions(
        events,
        circuit_id=circuit_id,
        merge_gap_seconds=merge_gap_seconds,
        now=now,
    )

    start_count = 0
    completed_cycle_count = 0
    runtime_seconds = 0.0
    completed_runtime_seconds = 0.0
    active_cycle_seconds = 0.0
    first_start: datetime | None = None
    last_start: datetime | None = None
    last_stop: datetime | None = None

    for session in sessions:
        if session.started_at > now:
            continue
        if session.started_at >= day_start:
            start_count += 1
            first_start = first_start or session.started_at
            last_start = session.started_at

        session_runtime = _session_runtime_within_day(
            session,
            day_start=day_start,
            now=now,
        )
        runtime_seconds += session_runtime

        if session.stopped_at is None:
            active_cycle_seconds += session_runtime
            continue
        if session.stopped_at >= day_start:
            last_stop = session.stopped_at
            completed_cycle_count += 1
            completed_runtime_seconds += session_runtime

    day_elapsed_seconds = max((now - day_start).total_seconds(), 0.0)
    average_cycle_seconds = (
        completed_runtime_seconds / completed_cycle_count
        if completed_cycle_count > 0
        else 0.0
    )
    duty_cycle_percent = (
        (runtime_seconds / day_elapsed_seconds) * 100.0
        if day_elapsed_seconds > 0.0
        else 0.0
    )
    if active_cycle_seconds > 0.0:
        status = "running"
    elif start_count > 0 or completed_cycle_count > 0:
        status = "idle"
    else:
        status = "no_activity"

    return CircuitCycleSummary(
        circuit_id=circuit_id,
        date=_calendar_date(now, time_zone).isoformat(),
        status=status,
        start_count=start_count,
        completed_cycle_count=completed_cycle_count,
        runtime_seconds=_round_seconds(runtime_seconds),
        average_cycle_seconds=_round_seconds(average_cycle_seconds),
        active_cycle_seconds=_round_seconds(active_cycle_seconds),
        duty_cycle_percent=round(duty_cycle_percent, 1),
        day_elapsed_seconds=_round_seconds(day_elapsed_seconds),
        first_start=first_start,
        last_start=last_start,
        last_stop=last_stop,
        day_start=day_start,
    )


def cycle_baseline_feature_values(
    events: Iterable[CircuitEvent],
    *,
    circuit_id: str,
    now: datetime,
    merge_gap_seconds: float = 0.0,
    time_zone: TimeZone = None,
    include_pump_timing: bool = False,
) -> dict[str, list[float]]:
    """Return prior cycle-feature samples suitable for robust baselines."""
    day_start = _day_start_for_datetime(now, time_zone)
    current_date = _calendar_date(now, time_zone)
    circuit_events = _circuit_cycle_events(events, circuit_id)
    ineligible_dates = cycle_baseline_ineligible_dates(
        circuit_events,
        circuit_id=circuit_id,
        now=day_start,
        merge_gap_seconds=merge_gap_seconds,
        time_zone=time_zone,
    )
    prior_dates = sorted(
        {
            _calendar_date(event.timestamp, time_zone)
            for event in circuit_events
            if _calendar_date(event.timestamp, time_zone) < current_date
            and _calendar_date(event.timestamp, time_zone) not in ineligible_dates
        }
    )
    daily_summaries = [
        summarize_circuit_cycles(
            circuit_events,
            circuit_id=circuit_id,
            now=_end_of_day(day, now, time_zone),
            merge_gap_seconds=merge_gap_seconds,
            time_zone=time_zone,
        )
        for day in prior_dates
    ]
    active_daily_summaries = [
        summary
        for summary in daily_summaries
        if summary.start_count > 0 or summary.completed_cycle_count > 0
    ]
    values = {
        RUN_CYCLE_DURATION_FEATURE: _completed_cycle_durations(
            circuit_events,
            circuit_id=circuit_id,
            before=day_start,
            merge_gap_seconds=merge_gap_seconds,
            excluded_dates=ineligible_dates,
            time_zone=time_zone,
        ),
        RUN_CYCLE_DUTY_CYCLE_FEATURE: [
            summary.duty_cycle_percent for summary in active_daily_summaries
        ],
        RUN_CYCLE_START_COUNT_FEATURE: [
            float(summary.start_count) for summary in active_daily_summaries
        ],
        RUN_CYCLE_RUNTIME_TODAY_FEATURE: [
            summary.runtime_seconds for summary in active_daily_summaries
        ],
    }
    if include_pump_timing:
        values.update(
            _pump_timing_samples(circuit_events, day_start, ineligible_dates, time_zone)
        )
    return values


def _pump_timing_samples(
    events: list[CircuitEvent],
    before: datetime,
    excluded: set[date],
    time_zone: TimeZone,
) -> dict[str, list[float]]:
    """Compare individual classified starts, before configurable session merging."""
    durations: list[float] = []
    intervals: list[float] = []
    running_lower_w: list[float] = []
    start: datetime | None = None
    previous_start: datetime | None = None
    for event in events:
        if event.timestamp >= before:
            break
        if (
            _calendar_date(event.timestamp, time_zone) in excluded
            or event.features.get("transition_reason") == "source_data_unavailable"
        ):
            start = previous_start = None
            continue
        if event.event_type is EventType.START:
            # An unpaired transition interrupts the cadence evidence.
            if start is not None:
                previous_start = None
            start = event.timestamp
            continue
        if start is None or (duration := _elapsed_seconds(start, event.timestamp)) <= 0:
            start = previous_start = None
            continue
        durations.append(duration)
        lower_w = event.features.get(OPERATING_RUNNING_LOWER_W)
        if isinstance(lower_w, (float, int)) and isfinite(lower_w) and lower_w > 0:
            running_lower_w.append(lower_w)
        if previous_start is not None:
            intervals.append(_elapsed_seconds(previous_start, start))
        previous_start, start = start, None
    return {
        PUMP_RUN_DURATION: durations,
        PUMP_START_INTERVAL: intervals,
        OPERATING_RUNNING_LOWER_W: running_lower_w,
    }


def cycle_baseline_ineligible_dates(
    events: Iterable[CircuitEvent],
    *,
    circuit_id: str,
    now: datetime,
    merge_gap_seconds: float = 0.0,
    time_zone: TimeZone = None,
) -> set[date]:
    """Return dates containing cycle evidence excluded from learning."""
    circuit_events = _circuit_cycle_events(events, circuit_id)
    flagged_dates = {
        _calendar_date(event.timestamp, time_zone)
        for event in circuit_events
        if event.features.get("baseline_eligible") is False
    }
    ineligible_dates = set(flagged_dates)
    for session in build_normalized_run_sessions(
        circuit_events,
        circuit_id=circuit_id,
        merge_gap_seconds=merge_gap_seconds,
        now=now,
    ):
        started_on = _calendar_date(session.started_at, time_zone)
        stopped_on = _calendar_date(session.stopped_at or now, time_zone)
        session_dates = {
            started_on + timedelta(days=offset)
            for offset in range((stopped_on - started_on).days + 1)
        }
        if session_dates & flagged_dates:
            ineligible_dates.update(session_dates)
    return ineligible_dates


def select_cycle_anomaly_evidence(
    config: CircuitConfig,
    summary: CircuitCycleSummary,
    baselines: dict[str, BaselineStats],
    *,
    min_score: float = 1.5,
) -> CycleAnomalyEvidence | None:
    """Select conservative appliance run-cycle anomaly evidence."""
    if (
        config.mode in {CircuitMode.MIXED, CircuitMode.MAINS_NILM}
        or config.appliance_profile
        in {
            ApplianceProfile.MIXED,
            ApplianceProfile.MAINS_NILM,
            ApplianceProfile.SOLAR_INVERTER,
        }
    ):
        return None

    candidates = [
        candidate
        for candidate in (
            _active_cycle_duration_evidence(config, summary, baselines),
            _daily_duty_cycle_evidence(config, summary, baselines),
            _daily_start_count_evidence(config, summary, baselines),
        )
        if candidate is not None
        and candidate.score >= min_score
        and candidate.baseline_confidence >= MIN_CYCLE_BASELINE_CONFIDENCE
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate.score)


def cycle_summary_payload(summary: CircuitCycleSummary) -> dict[str, Any]:
    """Return JSON-safe diagnostic evidence for cycle summary sensors."""
    return {
        "date": summary.date,
        "status": summary.status,
        "start_count": summary.start_count,
        "completed_cycle_count": summary.completed_cycle_count,
        "runtime_seconds": summary.runtime_seconds,
        "average_cycle_seconds": summary.average_cycle_seconds,
        "active_cycle_seconds": summary.active_cycle_seconds,
        "duty_cycle_percent": summary.duty_cycle_percent,
        "day_elapsed_seconds": summary.day_elapsed_seconds,
        "first_start": _isoformat_or_none(summary.first_start),
        "last_start": _isoformat_or_none(summary.last_start),
        "last_stop": _isoformat_or_none(summary.last_stop),
        "scope": "today",
        "evidence_source": "retained_start_stop_events",
    }


def pump_cycles_for_learning(
    events: Iterable[CircuitEvent],
    circuit_id: str,
    now: datetime,
    learning_started_at: datetime | None,
) -> Iterable[CircuitEvent]:
    """Replay completed pump signatures since the last learning reset."""
    end = _timeline_instant(now)
    start = _timeline_instant(learning_started_at) if learning_started_at else None
    for event in _circuit_cycle_events(events, circuit_id):
        if event.event_type is EventType.STOP and (
            "pump_running_w" in event.features or "pump_idle_w" in event.features
        ):
            at = _timeline_instant(event.timestamp)
            if at <= end and (start is None or at >= start):
                yield event


def resume_retained_run(
    events: list[CircuitEvent],
    *,
    circuit_id: str,
    now: datetime,
    learning_started_at: datetime | None,
) -> tuple[datetime | None, bool]:
    """Recover an open run and exclude the interrupted cycle from learning."""
    now_instant = _timeline_instant(now)
    latest = next(
        (
            event
            for event in reversed(_circuit_cycle_events(events, circuit_id))
            if _timeline_instant(event.timestamp) <= now_instant
        ),
        None,
    )
    if latest is None or latest.event_type is not EventType.START:
        return None, False

    started_at = _timeline_instant(latest.timestamp)
    if (
        learning_started_at is not None
        and started_at < _timeline_instant(learning_started_at)
    ):
        return None, False

    changed = latest.features.get("baseline_eligible") is not False
    if changed:
        events[events.index(latest)] = replace(
            latest, features={**latest.features, "baseline_eligible": False}
        )

    if now.tzinfo is None:
        started_at = started_at.replace(tzinfo=None)
    return started_at, changed


def build_normalized_run_sessions(
    events: Iterable[CircuitEvent],
    *,
    circuit_id: str,
    merge_gap_seconds: float,
    now: datetime,
) -> list[RunSession]:
    """Build normalized run sessions from retained start/stop transitions."""
    circuit_events = _circuit_cycle_events(events, circuit_id)
    raw_sessions: list[RunSession] = []
    active_start: datetime | None = None

    for event in circuit_events:
        if _timeline_instant(event.timestamp) > _timeline_instant(now):
            break
        if event.event_type is EventType.START:
            active_start = event.timestamp
            continue
        if event.event_type is not EventType.STOP or active_start is None:
            continue
        duration = _elapsed_seconds(active_start, event.timestamp)
        raw_sessions.append(
            RunSession(
                started_at=active_start,
                stopped_at=event.timestamp,
                duration_seconds=_round_seconds(duration),
                merged_transition_count=2,
                active_intervals=((active_start, event.timestamp),),
            )
        )
        active_start = None

    if active_start is not None:
        raw_sessions.append(
            RunSession(
                started_at=active_start,
                stopped_at=None,
                duration_seconds=_round_seconds(
                    _elapsed_seconds(active_start, now)
                ),
                merged_transition_count=1,
                active_intervals=((active_start, None),),
            )
        )

    if not raw_sessions:
        return []

    merged_sessions: list[RunSession] = [raw_sessions[0]]
    for session in raw_sessions[1:]:
        previous = merged_sessions[-1]
        if (
            previous.stopped_at is not None
            and _timeline_instant(session.started_at)
            >= _timeline_instant(previous.stopped_at)
            and _elapsed_seconds(previous.stopped_at, session.started_at)
            <= merge_gap_seconds
        ):
            merged_sessions[-1] = RunSession(
                started_at=previous.started_at,
                stopped_at=session.stopped_at,
                duration_seconds=_round_seconds(
                    previous.duration_seconds + session.duration_seconds
                ),
                merged_transition_count=(
                    previous.merged_transition_count + session.merged_transition_count
                ),
                active_intervals=previous.active_intervals + session.active_intervals,
                start_known=previous.start_known,
            )
            continue
        merged_sessions.append(session)
    return merged_sessions


def _elapsed_seconds(start: datetime, end: datetime) -> float:
    if start.tzinfo is not None and end.tzinfo is not None:
        return max(
            (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds(),
            0.0,
        )
    return max((end - start).total_seconds(), 0.0)


def _timeline_instant(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(UTC)
    return value.replace(tzinfo=UTC)


def _isoformat_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _active_cycle_duration_evidence(
    config: CircuitConfig,
    summary: CircuitCycleSummary,
    baselines: dict[str, BaselineStats],
) -> CycleAnomalyEvidence | None:
    baseline = baselines.get(RUN_CYCLE_DURATION_FEATURE)
    observed = summary.active_cycle_seconds
    if baseline is None or observed <= baseline.median or observed <= 0.0:
        return None
    score = score_deviation(observed, baseline)
    return CycleAnomalyEvidence(
        feature=RUN_CYCLE_DURATION_FEATURE,
        message=(
            f"Possible issue: {config.name} has been running for "
            f"{_format_seconds(observed)}, above its learned "
            f"{_format_seconds(baseline.median)} cycle-duration baseline. "
            "Evidence is retained start/stop timing only, not a diagnosis."
        ),
        observed_value=observed,
        baseline_value=baseline.median,
        score=score,
        baseline_confidence=baseline.confidence,
        features={
            "active_cycle_seconds": observed,
            "baseline_cycle_seconds": baseline.median,
            "baseline_p90_cycle_seconds": baseline.p90,
            "baseline_sample_count": float(baseline.sample_count),
            "baseline_confidence": baseline.confidence,
            "score": score,
        },
    )


def _daily_duty_cycle_evidence(
    config: CircuitConfig,
    summary: CircuitCycleSummary,
    baselines: dict[str, BaselineStats],
) -> CycleAnomalyEvidence | None:
    baseline = baselines.get(RUN_CYCLE_DUTY_CYCLE_FEATURE)
    observed = summary.duty_cycle_percent
    if baseline is None or observed <= baseline.median or observed <= 0.0:
        return None
    score = score_deviation(observed, baseline)
    return CycleAnomalyEvidence(
        feature=RUN_CYCLE_DUTY_CYCLE_FEATURE,
        message=(
            f"Possible issue: {config.name} has run for {observed}% of today, "
            f"above its learned {baseline.median}% daily duty-cycle baseline. "
            "Evidence is retained start/stop timing only, not a diagnosis."
        ),
        observed_value=observed,
        baseline_value=baseline.median,
        score=score,
        baseline_confidence=baseline.confidence,
        features={
            "duty_cycle_percent": observed,
            "baseline_duty_cycle_percent": baseline.median,
            "baseline_p90_duty_cycle_percent": baseline.p90,
            "baseline_sample_count": float(baseline.sample_count),
            "baseline_confidence": baseline.confidence,
            "score": score,
        },
    )


def _daily_start_count_evidence(
    config: CircuitConfig,
    summary: CircuitCycleSummary,
    baselines: dict[str, BaselineStats],
) -> CycleAnomalyEvidence | None:
    baseline = baselines.get(RUN_CYCLE_START_COUNT_FEATURE)
    observed = float(summary.start_count)
    if baseline is None or observed <= baseline.median or observed <= 0.0:
        return None
    score = score_deviation(observed, baseline)
    return CycleAnomalyEvidence(
        feature=RUN_CYCLE_START_COUNT_FEATURE,
        message=(
            f"Possible issue: {config.name} has started {summary.start_count} "
            f"times today, above its learned {baseline.median:g} starts-per-day "
            "baseline. Evidence is retained start/stop timing only, not a "
            "diagnosis."
        ),
        observed_value=observed,
        baseline_value=baseline.median,
        score=score,
        baseline_confidence=baseline.confidence,
        features={
            "start_count": observed,
            "baseline_start_count": baseline.median,
            "baseline_p90_start_count": baseline.p90,
            "baseline_sample_count": float(baseline.sample_count),
            "baseline_confidence": baseline.confidence,
            "score": score,
        },
    )


def _completed_cycle_durations(
    events: Iterable[CircuitEvent],
    *,
    circuit_id: str,
    before: datetime,
    merge_gap_seconds: float = 0.0,
    excluded_dates: set[date] | None = None,
    time_zone: TimeZone = None,
) -> list[float]:
    excluded_dates = excluded_dates or set()
    return [
        session.duration_seconds
        for session in build_normalized_run_sessions(
            events,
            circuit_id=circuit_id,
            merge_gap_seconds=merge_gap_seconds,
            now=before,
        )
        if (
            session.stopped_at is not None
            and session.stopped_at < before
            and _calendar_date(session.started_at, time_zone) not in excluded_dates
            and _calendar_date(session.stopped_at, time_zone) not in excluded_dates
        )
    ]


def _circuit_cycle_events(
    events: Iterable[CircuitEvent],
    circuit_id: str,
) -> list[CircuitEvent]:
    return sorted(
        (
            event
            for event in events
            if event.circuit_id == circuit_id
            and event.event_type in {EventType.START, EventType.STOP}
        ),
        key=lambda event: _timeline_instant(event.timestamp),
    )


def _end_of_day(day: date, now: datetime, time_zone: TimeZone = None) -> datetime:
    if time_zone is not None:
        return local_day_end(day, time_zone)
    return datetime.combine(day, time.max, tzinfo=now.tzinfo)


def _day_start_for_datetime(now: datetime, time_zone: TimeZone) -> datetime:
    if time_zone is None or now.tzinfo is None:
        return datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    return local_day_start(now, time_zone)


def _calendar_date(timestamp: datetime, time_zone: TimeZone) -> date:
    if time_zone is None or timestamp.tzinfo is None:
        return timestamp.date()
    return local_date(timestamp, time_zone)


def _session_runtime_within_day(
    session: RunSession,
    *,
    day_start: datetime,
    now: datetime,
) -> float:
    if session.stopped_at is None:
        if session.started_at >= day_start:
            return session.duration_seconds
        return _round_seconds(max((now - day_start).total_seconds(), 0.0))

    if session.stopped_at <= day_start:
        return 0.0
    if session.started_at >= day_start:
        return session.duration_seconds
    return _round_seconds(max((session.stopped_at - day_start).total_seconds(), 0.0))


def _format_seconds(value: float) -> str:
    seconds = round(value)
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds / 60.0
    if minutes < 60:
        return f"{minutes:.1f}".rstrip("0").rstrip(".") + " min"
    hours = minutes / 60.0
    return f"{hours:.1f}".rstrip("0").rstrip(".") + " h"


def _round_seconds(value: float) -> float:
    return round(float(value), 3)
