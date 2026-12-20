from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from hashlib import sha256
from itertools import combinations
from math import copysign, hypot, isclose, isfinite, log
from statistics import median
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .metric_consistency import evaluate_metric_consistency
from .models import (
    CircuitConfig,
    CircuitEvent,
    CircuitMode,
    CircuitSample,
    EventType,
    SensorRole,
)
from .nilm_confidence import NILM_CONFIDENCE_SEMANTICS_VERSION
from .nilm_interval_evidence import DEFAULT_THRESHOLDS
from .nilm_load_identification import identify_estimated_load

_LEGACY_INTERVAL_CONFIDENCE_CAP = 0.25
_MAX_POSITIVE_EVIDENCE = 96
_MAX_EVIDENCE_PER_DAY = 4
_MAX_EVIDENCE_PER_SOURCE = 64
_LEGACY_STOP_WEIGHT = 0.35
_ESTIMATED_ENERGY_WEIGHT = 0.5
_EDGE_DERIVED_PLATEAU_WEIGHT = 0.35
_TRANSITION_ONLY_CONFIDENCE_CAP = 0.65
_SOURCE_TRUST = {"session": 1.0, "interval": 0.85, "legacy_interval": 0.45}
_CONFIDENCE_CAP = 0.95
_POWER_ENERGY_DISAGREEMENT_RATIO = 0.35
_NILM_MAX_SCORE_BREAKDOWNS = 5
_NILM_COMPOUND_CANDIDATE_MAX_ITEMS = 10
_NILM_MAX_ACTIVE_STATES = 3
_NILM_STATE_SPLIT_MIN_EFFECTIVE_SUPPORT = 8.0
_NILM_STATE_MIN_EFFECTIVE_SUPPORT = 3.0
_NILM_STATE_MIN_DISTINCT_DAYS = 2
_NILM_STATE_MIN_DISPERSION_REDUCTION = 0.30
_NILM_ENERGY_MEAN_MIN_QUALITY = 0.70
NILM_DURATION_MIN_EFFECTIVE_SUPPORT = 5.0
NILM_DURATION_MIN_DISTINCT_DAYS = 3
NILM_DURATION_MAX_CENTRAL_RATIO = 100.0
NILM_DURATION_MIN_LOG_TAPER = log(2.0)
NILM_VALIDATION_MIN_OUTCOMES = 5
NILM_VALIDATION_MIN_DISTINCT_DAYS = 3
NILM_VALIDATION_PRIOR_CORRECT = 2.0
NILM_VALIDATION_PRIOR_WRONG = 2.0
NILM_VALIDATION_MAX_REPLAY_WINDOW = timedelta(days=31)
NILM_SESSION_MAX_DURATION = timedelta(hours=12)
NILM_AMBIGUITY_CANDIDATE_MAX_ITEMS = 3
NILM_RESIDUAL_TRACE_PRE_CONTEXT = timedelta(seconds=30)
NILM_RESIDUAL_TRACE_POST_CONTEXT = timedelta(seconds=30)
NILM_RESIDUAL_TRACE_SAFETY_MARGIN = timedelta(minutes=5)
NILM_RESIDUAL_TRACE_REQUIRED_HORIZON = (
    NILM_SESSION_MAX_DURATION
    + NILM_RESIDUAL_TRACE_PRE_CONTEXT
    + NILM_RESIDUAL_TRACE_POST_CONTEXT
    + NILM_RESIDUAL_TRACE_SAFETY_MARGIN
)


@dataclass(frozen=True, slots=True)
class _NormalizedAssignmentEvidence:
    """One normalized, assignment-owned evidence record."""

    evidence_id: str
    source_type: str
    timestamp: datetime | None
    local_day: str
    positive: bool
    on_delta_w: float | None
    off_delta_w: float | None
    plateau_w: float | None
    plateau_source: str | None
    duration_s: float | None
    energy_kwh: float | None
    energy_source: str | None
    quality: float
    inferred_stop: bool = False
    issues: tuple[str, ...] = ()
    on_delta_var: float | None = None
    off_delta_var: float | None = None
    power_coverage: float | None = None
    started_at: datetime | None = None


def build_nilm_assignment_model(
    assignment: Mapping[str, Any],
    sessions: Iterable[Mapping[str, Any]],
    *,
    label_intervals: Iterable[Mapping[str, Any]] = (),
    time_zone: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic binary, variable-envelope, multi-state model.

    The normalized model retains a compatibility projection for older consumers
    while describing learned on/off transitions, variable envelopes, and the
    bounded active-state representation used by current NILM processing.
    """
    assignment_id = str(assignment.get("assignment_id") or "").strip()
    session_items = tuple(sessions)
    local_day_key = _nilm_local_day_key(time_zone)
    confirmed = _assignment_ids(assignment, "confirmed_session_ids")
    rejected = _assignment_ids(assignment, "rejected_session_ids")
    records = [
        record
        for session in session_items
        if (
            record := _normalize_session_evidence(
                session, assignment_id, confirmed, rejected, local_day_key
            )
        )
        is not None
    ]
    interval_ids = _assignment_ids(assignment, "label_interval_ids")
    records.extend(
        record
        for interval in label_intervals
        if (
            record := _normalize_interval_evidence(
                interval, assignment_id, interval_ids, local_day_key
            )
        )
        is not None
    )
    observed_modern_on = any(
        record.positive
        and record.source_type != "legacy_interval"
        and record.on_delta_w is not None
        for record in records
    )
    observed_modern_off = any(
        record.positive
        and record.source_type != "legacy_interval"
        and record.off_delta_w is not None
        for record in records
    )
    if observed_modern_on or observed_modern_off:
        records = [
            replace(
                record,
                on_delta_w=None if observed_modern_on else record.on_delta_w,
                off_delta_w=None if observed_modern_off else record.off_delta_w,
            )
            if record.source_type == "legacy_interval"
            else record
            for record in records
        ]
    positives = _select_positive_evidence(
        record for record in records if record.positive
    )
    negatives = [record for record in records if not record.positive]
    normalized = normalize_nilm_assignment_model(assignment)
    model = _empty_assignment_model(normalized)
    if not positives:
        model["evidence_summary"]["negative_count"] = len(negatives)
        if not negatives and not any(
            key in assignment
            for key in (
                "confirmed_session_ids",
                "rejected_session_ids",
                "label_interval_ids",
            )
        ):
            return model
        return _finalize_assignment_model(model, normalized)
    on = [record for record in positives if record.on_delta_w is not None]
    off = [record for record in positives if record.off_delta_w is not None]
    plateau = [record for record in positives if record.plateau_w is not None]
    weighted_plateau = _weighted_plateau_records(plateau)
    state_evidence = _state_evidence_records(weighted_plateau, positives)
    power_source = "plateau"
    if plateau:
        active_power = _weighted_median(
            [record.plateau_w for record in weighted_plateau], weighted_plateau
        )
        if not any(
            record.plateau_source in {"trace", "residual_trace"} for record in plateau
        ):
            power_source = "edge_derived_plateau"
    else:
        energy_power = [
            record
            for record in positives
            if record.energy_kwh is not None
            and record.duration_s
            and record.duration_s > 0
        ]
        if energy_power:
            active_power = _weighted_median(
                [
                    record.energy_kwh * 3_600_000 / record.duration_s
                    for record in energy_power
                ],
                energy_power,
            )
            power_source = "energy_mean"
        else:
            active_power = max(
                _weighted_median([record.on_delta_w for record in on], on)
                if on
                else 0.0,
                abs(_weighted_median([record.off_delta_w for record in off], off))
                if off
                else 0.0,
            )
            power_source = "transition_fallback"
    active_power = round(active_power, 3)
    learned_states = _learn_nilm_active_states(state_evidence)
    model_kind = "binary"
    if learned_states is not None and len(learned_states) > 1:
        model_kind = "multi_state"
    elif learned_states is None and plateau:
        model_kind = "variable_envelope"
    state_powers = learned_states or [active_power]
    model["model_kind"] = model_kind
    model["power_states_w"] = [0.0, *state_powers]
    model["states"] = [
        {"id": "off", "kind": "off", "power_w": 0.0, "spread_w": 0.0},
        *[
            {
                "id": (f"active_{index}" if model_kind == "multi_state" else "running"),
                "kind": ("active" if model_kind == "multi_state" else "running"),
                "power_w": power,
                "spread_w": round(
                    _weighted_mad([record.plateau_w for record in members], members),
                    3,
                )
                if members
                else 0.0,
                "power_source": power_source,
            }
            for index, (power, members) in enumerate(
                _state_members(state_powers, state_evidence), 1
            )
        ],
    ]
    if model_kind == "variable_envelope":
        model["active_power_envelope_w"] = _profile(
            [record.plateau_w for record in weighted_plateau], weighted_plateau
        )
    stage_changes, start_states, stop_states = _state_path_transition_prototypes(
        session_items, positives, assignment_id, model["states"]
    )
    for index, (power, members) in enumerate(
        _state_members(state_powers, state_evidence), 1
    ):
        state_id = f"active_{index}" if model_kind == "multi_state" else "running"
        member_ids = {record.evidence_id for record in members}
        state_on = [
            record
            for record in on
            if (
                start_states[record.evidence_id] == state_id
                if record.evidence_id in start_states
                else record.evidence_id in member_ids
                or (
                    record.plateau_w is None
                    and abs(record.on_delta_w - power) <= max(15.0, power * 0.20)
                )
            )
        ]
        state_off = [
            record
            for record in off
            if (
                stop_states[record.evidence_id] == state_id
                if record.evidence_id in stop_states
                else record.evidence_id in member_ids
                or (
                    record.plateau_w is None
                    and abs(abs(record.off_delta_w) - power) <= max(15.0, power * 0.20)
                )
            )
        ]
        if not plateau:
            state_on, state_off = on, off
        if state_on:
            model["transition_prototypes"].append(
                _rich_transition_prototype(
                    assignment_id,
                    "on",
                    0.0,
                    power,
                    state_on,
                    from_state_id="off",
                    to_state_id=state_id,
                )
            )
        if state_off:
            model["transition_prototypes"].append(
                _rich_transition_prototype(
                    assignment_id,
                    "off",
                    power,
                    0.0,
                    state_off,
                    from_state_id=state_id,
                    to_state_id="off",
                )
            )
    model["transition_prototypes"].extend(stage_changes)
    profile_records = [
        record for record in positives if record.duration_s and record.duration_s > 0
    ]
    model["run_profile"] = {
        "plateau_w": _profile(
            [record.plateau_w for record in weighted_plateau], weighted_plateau
        ),
        "duration_s": _duration_profile(profile_records),
        "energy_kwh": {},
    }
    energy_records = [
        record for record in profile_records if record.energy_kwh is not None
    ]
    model["run_profile"]["energy_kwh"] = _energy_profile(energy_records)
    if cycle := _reviewed_cycle_profile(profile_records):
        model["run_profile"]["cycle"] = cycle
    model["run_profile"]["plateau_w"]["source_counts"] = _count_values(
        record.plateau_source for record in plateau
    )
    state_dwell_profiles = _build_nilm_state_dwell_profiles(
        session_items,
        positives,
        assignment_id,
        {state["id"] for state in model["states"] if state["id"] != "off"},
    )
    if state_dwell_profiles:
        model["state_dwell_profiles"] = state_dwell_profiles
    conflicts = _close_rejected_conflicts(negatives, on, off)
    issues = sorted({issue for record in positives for issue in record.issues})
    state_support = min(_weighted_support(state_evidence) / 3, 1.0)
    confidence = _evidence_confidence(
        positives, on, off, conflicts, state_support=state_support
    )
    model["evidence_confidence"] = confidence
    model["model_confidence"] = confidence
    model["evidence_summary"] = {
        "positive_count": len(positives),
        "negative_count": len(negatives),
        "positive_distinct_days": _distinct_days(positives),
        "effective_support": round(_effective_support(positives), 3),
        "state_support": round(state_support, 3),
        "source_counts": _count_values(record.source_type for record in positives),
        "inferred_stop_count": sum(
            record.inferred_stop and record.off_delta_w is not None
            for record in positives
        ),
        "close_rejected_conflicts": conflicts,
        "quality_issues": issues,
    }
    return _finalize_assignment_model(model, normalized)


def _build_nilm_state_dwell_profiles(
    sessions: Iterable[Mapping[str, Any]],
    records: list[_NormalizedAssignmentEvidence],
    assignment_id: str,
    active_state_ids: set[str],
) -> dict[str, dict[str, Any]]:
    """Build bounded state-dwell profiles from completed, normalized sessions."""
    record_by_id = {
        record.evidence_id: record
        for record in records
        if record.source_type == "session"
    }
    dwell_records: defaultdict[str, list[_NormalizedAssignmentEvidence]] = defaultdict(
        list
    )
    for session in sessions:
        session_id = str(session.get("session_id") or "").strip()
        record = record_by_id.get(session_id)
        if record is None or str(session.get("assignment_id") or "").strip() not in {
            "",
            assignment_id,
        }:
            continue
        if _nilm_datetime(session.get("end")) is None:
            continue
        path = session.get("state_path")
        dwell = session.get("state_dwell_seconds")
        if not isinstance(path, list) or not isinstance(dwell, Mapping):
            continue
        path_ids = {
            str(item.get("state_id") or "").strip()
            for item in path
            if isinstance(item, Mapping)
        }
        for raw_state_id, raw_seconds in dwell.items():
            state_id = str(raw_state_id or "").strip()
            seconds = _positive_number(raw_seconds)
            if (
                not state_id
                or state_id not in active_state_ids
                or state_id not in path_ids
                or seconds is None
            ):
                continue
            dwell_records[state_id].append(replace(record, duration_s=seconds))
    return {
        state_id: _duration_profile(state_records)
        for state_id, state_records in sorted(dwell_records.items())
        if state_records
    }


def _finalize_assignment_model(
    model: dict[str, Any], normalized: Mapping[str, Any]
) -> dict[str, Any]:
    model["model_fingerprint"] = _model_fingerprint(model)
    previous = {
        key: normalized.get(key)
        for key in ("power_states_w", "transition_prototypes", "model_fingerprint")
    }
    current = {key: model.get(key) for key in previous}
    previous["transition_prototypes"] = sorted(
        previous["transition_prototypes"],
        key=lambda item: (item["direction"], item.get("id", "")),
    )
    current["transition_prototypes"] = sorted(
        current["transition_prototypes"],
        key=lambda item: (item["direction"], item.get("id", "")),
    )
    if current != previous:
        model["model_revision"] += 1
    return model


def _assignment_ids(assignment: Mapping[str, Any], key: str) -> set[str]:
    return {
        str(value or "").strip()
        for value in assignment.get(key, ())
        if str(value or "").strip()
    }


def _normalize_session_evidence(
    session: Mapping[str, Any],
    assignment_id: str,
    confirmed: set[str],
    rejected: set[str],
    local_day_key: Callable[[datetime], str] | None = None,
) -> _NormalizedAssignmentEvidence | None:
    evidence_id = str(session.get("session_id") or "").strip()
    owner = str(session.get("assignment_id") or "").strip()
    if (
        not evidence_id
        or (owner and owner != assignment_id)
        or (evidence_id not in confirmed and evidence_id not in rejected)
    ):
        return None
    on, off = _session_transition_values(session)
    on = on if on is not None and on > 0 else None
    off = off if off is not None and off < 0 else None
    trace_plateau = _positive_number(session.get("plateau_power_w"))
    plateau = trace_plateau or _positive_number(session.get("median_power_w"))
    duration = _duration_seconds(session)
    measured_energy = _positive_number(session.get("measured_energy_kwh"))
    estimated_energy = (
        _positive_number(session.get("estimated_energy_kwh"))
        if measured_energy is None and on is not None and off is not None and duration
        else None
    )
    energy = measured_energy or estimated_energy
    energy_source = (
        "measured"
        if measured_energy is not None
        else "estimated"
        if estimated_energy is not None
        else None
    )
    if not any((on, off, plateau, energy)):
        return None
    record = _evidence_record(
        evidence_id,
        "session",
        session,
        evidence_id in confirmed and evidence_id not in rejected,
        on,
        off,
        plateau,
        "residual_trace"
        if trace_plateau is not None
        else "edge_derived"
        if plateau is not None
        else None,
        duration,
        energy,
        energy_source,
        _quality(session),
        False,
        local_day_key=local_day_key,
    )
    return replace(
        record,
        on_delta_var=_session_edge_metric(
            session, value_key="on_delta_var", edge_id_key="on_edge_id", metric="var"
        ),
        off_delta_var=_session_edge_metric(
            session, value_key="off_delta_var", edge_id_key="off_edge_id", metric="var"
        ),
    )


def _normalize_interval_evidence(
    interval: Mapping[str, Any],
    assignment_id: str,
    interval_ids: set[str],
    local_day_key: Callable[[datetime], str] | None = None,
) -> _NormalizedAssignmentEvidence | None:
    evidence_id = str(interval.get("interval_id") or "").strip()
    owner = str(interval.get("assignment_id") or "").strip()
    if (
        not evidence_id
        or evidence_id not in interval_ids
        or (owner and owner != assignment_id)
    ):
        return None
    if not _is_schema_2_interval(interval):
        edge = _positive_number(interval.get("observed_transition_w"))
        if edge is None:
            return None
        energy = _positive_number(interval.get("measured_energy_kwh"))
        return _evidence_record(
            evidence_id,
            "legacy_interval",
            interval,
            True,
            edge,
            -edge,
            None,
            None,
            _duration_seconds(interval),
            energy,
            "measured" if energy is not None else None,
            min(_quality(interval), _LEGACY_INTERVAL_CONFIDENCE_CAP),
            True,
            local_day_key=local_day_key,
        )
    on = (
        _positive_number(interval.get("start_transition_w"))
        if interval.get("start_transition_eligible") is True
        else None
    )
    raw_off = (
        _model_number(interval.get("stop_transition_w"))
        if interval.get("stop_transition_eligible") is True
        else None
    )
    off = raw_off if raw_off is not None and raw_off < 0 else None
    plateau = _schema_2_interval_plateau(interval)
    duration = _duration_seconds(interval)
    energy = _positive_number(interval.get("measured_energy_kwh"))
    if not any((on, off, plateau, energy)):
        return None
    issues: list[str] = []
    if plateau and energy and duration:
        mean_power = energy * 3_600_000 / duration
        if (
            abs(plateau - mean_power) / max(plateau, mean_power)
            > _POWER_ENERGY_DISAGREEMENT_RATIO
        ):
            issues.append("power_energy_disagreement")
    quality = _schema_2_interval_confidence(interval) * (0.5 if issues else 1.0)
    return _evidence_record(
        evidence_id,
        "interval",
        interval,
        True,
        on,
        off,
        plateau,
        "trace" if plateau is not None else None,
        duration,
        energy,
        "measured" if energy is not None else None,
        quality,
        False,
        tuple(issues),
        local_day_key=local_day_key,
    )


def _evidence_record(
    evidence_id: str,
    source_type: str,
    source: Mapping[str, Any],
    positive: bool,
    on: float | None,
    off: float | None,
    plateau: float | None,
    plateau_source: str | None,
    duration: float | None,
    energy: float | None,
    energy_source: str | None,
    quality: float,
    inferred_stop: bool,
    issues: tuple[str, ...] = (),
    *,
    local_day_key: Callable[[datetime], str] | None = None,
) -> _NormalizedAssignmentEvidence:
    timestamp = _nilm_datetime(source.get("end") or source.get("start"))
    coverage = _model_number(source.get("power_coverage"))
    return _NormalizedAssignmentEvidence(
        evidence_id,
        source_type,
        timestamp,
        local_day_key(timestamp)
        if timestamp and local_day_key
        else timestamp.date().isoformat()
        if timestamp
        else str(source.get("end") or source.get("start") or evidence_id)[:10],
        positive,
        on,
        off,
        plateau,
        plateau_source,
        duration,
        energy,
        energy_source,
        quality,
        inferred_stop,
        issues,
        power_coverage=(
            min(max(coverage, 0.0), 1.0) if coverage is not None else None
        ),
        started_at=_nilm_datetime(source.get("start")),
    )


def _select_positive_evidence(
    records: Iterable[_NormalizedAssignmentEvidence],
) -> list[_NormalizedAssignmentEvidence]:
    ordered = sorted(records, key=_evidence_sort_key)
    representatives: list[_NormalizedAssignmentEvidence] = []
    seen_days: set[str] = set()
    source_counts: defaultdict[str, int] = defaultdict(int)
    for record in ordered:
        if record.local_day not in seen_days:
            if source_counts[record.source_type] >= _MAX_EVIDENCE_PER_SOURCE:
                continue
            representatives.append(record)
            seen_days.add(record.local_day)
            source_counts[record.source_type] += 1
    selected = representatives[:_MAX_POSITIVE_EVIDENCE]
    day_counts = defaultdict(int)
    source_counts = defaultdict(int)
    for record in selected:
        day_counts[record.local_day] += 1
        source_counts[record.source_type] += 1
    for record in ordered:
        if len(selected) >= _MAX_POSITIVE_EVIDENCE:
            break
        if (
            record in selected
            or day_counts[record.local_day] >= _MAX_EVIDENCE_PER_DAY
            or source_counts[record.source_type] >= _MAX_EVIDENCE_PER_SOURCE
        ):
            continue
        selected.append(record)
        day_counts[record.local_day] += 1
        source_counts[record.source_type] += 1
    return selected


def _evidence_sort_key(
    record: _NormalizedAssignmentEvidence,
) -> tuple[float, float, float, str]:
    return (
        -record.quality,
        -_SOURCE_TRUST[record.source_type],
        -(record.timestamp.timestamp() if record.timestamp else 0.0),
        record.evidence_id,
    )


def _weighted_median(
    values: list[float | None], records: list[_NormalizedAssignmentEvidence]
) -> float:
    pairs = sorted(
        (float(value), _evidence_weight(record))
        for value, record in zip(values, records, strict=False)
        if value is not None
    )
    target = sum(weight for _, weight in pairs) / 2
    total = 0.0
    for index, (value, weight) in enumerate(pairs):
        total += weight
        if total == target and index + 1 < len(pairs):
            return (value + pairs[index + 1][0]) / 2
        if total >= target:
            return value
    return pairs[-1][0]


def _weighted_mad(
    values: list[float | None], records: list[_NormalizedAssignmentEvidence]
) -> float:
    usable = [
        (float(value), record)
        for value, record in zip(values, records, strict=False)
        if value is not None
    ]
    if not usable:
        return 0.0
    center = _weighted_median(
        [value for value, _ in usable], [record for _, record in usable]
    )
    return _weighted_median(
        [abs(value - center) for value, _ in usable], [record for _, record in usable]
    )


def _profile(
    values: list[float | None],
    records: list[_NormalizedAssignmentEvidence],
    *,
    precision: int = 3,
) -> dict[str, Any]:
    usable = [
        (float(value), record)
        for value, record in zip(values, records, strict=False)
        if value is not None
    ]
    if not usable:
        return {
            "median": None,
            "mad": None,
            "p10": None,
            "p90": None,
            "sample_count": 0,
            "effective_support": 0.0,
            "distinct_days": 0,
        }
    vals, recs = zip(*usable, strict=False)
    return {
        "median": round(_weighted_median(list(vals), list(recs)), precision),
        "mad": round(_weighted_mad(list(vals), list(recs)), precision),
        "p10": round(_weighted_percentile(list(vals), list(recs), 0.1), precision),
        "p90": round(_weighted_percentile(list(vals), list(recs), 0.9), precision),
        "sample_count": len(recs),
        "effective_support": round(_effective_support(list(recs)), 3),
        "distinct_days": _distinct_days(recs),
    }


def _utc_start_minute(timestamp: datetime) -> int:
    utc = _nilm_aware(timestamp).astimezone(UTC)
    return utc.hour * 60 + utc.minute


def _minute_offset(minute: float, center: float) -> float:
    """Signed clock distance, including runs either side of midnight."""
    return (minute - center + 720) % 1440 - 720


def _reviewed_cycle_profile(
    records: list[_NormalizedAssignmentEvidence],
) -> dict[str, float]:
    """Summarize consistent reviewed cycles once, during model training."""
    runs = [
        r
        for r in records
        if r.source_type == "session"
        and r.quality >= 0.7
        and r.started_at
        and r.on_delta_w is not None
        and r.off_delta_w is not None
    ]
    if (
        _weighted_support(runs) < NILM_DURATION_MIN_EFFECTIVE_SUPPORT
        or _distinct_days(runs) < NILM_DURATION_MIN_DISTINCT_DAYS
    ):
        return {}
    result = {}
    minutes = [_utc_start_minute(r.started_at) for r in runs]
    offsets = [_minute_offset(m, minutes[0]) for m in minutes]
    if max(offsets) - min(offsets) <= 90:
        result["start_minute_utc"] = (minutes[0] + median(offsets)) % 1440
    # Keep the sign, which is lost when comparing VAR magnitudes alone.
    reactive = [
        r for r in runs if r.on_delta_var is not None and r.off_delta_var is not None
    ]
    if (
        _weighted_support(reactive) >= NILM_DURATION_MIN_EFFECTIVE_SUPPORT
        and _distinct_days(reactive) >= NILM_DURATION_MIN_DISTINCT_DAYS
    ):
        start = median(r.on_delta_var for r in reactive)
        stop = median(r.off_delta_var for r in reactive)
        if (
            start * stop < 0
            and min(abs(start), abs(stop)) >= 75
            and all(
                abs(r.on_delta_var - start) <= abs(start) * 0.25
                and abs(r.off_delta_var - stop) <= abs(stop) * 0.25
                for r in reactive
            )
        ):
            result.update(start_var=start, stop_var=stop)
    return result


def _duration_profile(
    records: list[_NormalizedAssignmentEvidence],
) -> dict[str, Any]:
    profile = _profile([record.duration_s for record in records], records)
    log_values = [log(float(record.duration_s)) for record in records]
    profile.update(
        median_seconds=profile["median"],
        mad_seconds=profile["mad"],
        p10_seconds=profile["p10"],
        p90_seconds=profile["p90"],
        median_log_seconds=(
            round(_weighted_median(log_values, records), 3) if records else None
        ),
        mad_log_seconds=(
            round(_weighted_mad(log_values, records), 3) if records else None
        ),
    )
    return profile


def _energy_profile(
    records: list[_NormalizedAssignmentEvidence],
) -> dict[str, Any]:
    weighted_records = [
        replace(
            record,
            quality=record.quality
            * (
                _ESTIMATED_ENERGY_WEIGHT if record.energy_source == "estimated" else 1.0
            ),
        )
        for record in records
    ]
    profile = _profile(
        [record.energy_kwh for record in weighted_records],
        weighted_records,
        precision=6,
    )
    measured_count = sum(record.energy_source == "measured" for record in records)
    estimated_count = sum(record.energy_source == "estimated" for record in records)
    profile.update(
        sample_count=len(records),
        measured_count=measured_count,
        estimated_count=estimated_count,
        source=(
            "mixed"
            if measured_count and estimated_count
            else "measured"
            if measured_count
            else "estimated"
            if estimated_count
            else "unknown"
        ),
        weighted_median_kwh=profile["median"],
        weighted_mad_kwh=profile["mad"],
        weighted_p10_kwh=profile["p10"],
        weighted_p90_kwh=profile["p90"],
        median_kwh=profile["median"],
        mad_kwh=profile["mad"],
        p10_kwh=profile["p10"],
        p90_kwh=profile["p90"],
    )
    return profile


def _weighted_plateau_records(
    records: list[_NormalizedAssignmentEvidence],
) -> list[_NormalizedAssignmentEvidence]:
    return [
        replace(
            record,
            quality=record.quality
            * (
                _EDGE_DERIVED_PLATEAU_WEIGHT
                if record.plateau_source == "edge_derived"
                else 1.0
            ),
        )
        for record in records
    ]


def _state_evidence_records(
    plateau: list[_NormalizedAssignmentEvidence],
    positives: list[_NormalizedAssignmentEvidence],
) -> list[_NormalizedAssignmentEvidence]:
    """Include qualified energy means only where direct plateau evidence is absent."""
    derived = [
        replace(
            record,
            plateau_w=record.energy_kwh * 3_600_000 / record.duration_s,
            plateau_source="energy_mean",
        )
        for record in positives
        if record.plateau_w is None
        and record.energy_kwh is not None
        and record.duration_s is not None
        and record.duration_s > 0
        and record.energy_source == "measured"
        and record.quality >= _NILM_ENERGY_MEAN_MIN_QUALITY
        and (
            record.power_coverage is None
            or record.power_coverage >= DEFAULT_THRESHOLDS.complete_energy_coverage
        )
        and "power_energy_disagreement" not in record.issues
    ]
    return [*plateau, *derived]


def _state_path_transition_prototypes(
    sessions: Iterable[Mapping[str, Any]],
    records: list[_NormalizedAssignmentEvidence],
    assignment_id: str,
    states: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    """Learn stage changes and which stages actually started and stopped."""
    start_states: dict[str, str] = {}
    stop_states: dict[str, str] = {}
    by_id = {
        record.evidence_id: record
        for record in records
        if record.source_type == "session"
    }
    active = [state for state in states if state.get("id") != "off"]
    grouped: defaultdict[tuple[str, str], list[_NormalizedAssignmentEvidence]] = (
        defaultdict(list)
    )
    for session in sessions:
        record = by_id.get(str(session.get("session_id") or "").strip())
        path = session.get("state_path")
        if (
            record is None
            or str(session.get("assignment_id") or "").strip()
            not in {"", assignment_id}
            or _nilm_datetime(session.get("end")) is None
            or not isinstance(path, list)
            or not path
        ):
            continue
        mapped = [_map_state_path_entry(item, active) for item in path]
        if len(active) > 1:
            for state, delta, target in (
                (mapped[0], record.on_delta_w, start_states),
                (mapped[-1], record.off_delta_w, stop_states),
            ):
                if (
                    state
                    and delta is not None
                    and abs(abs(delta) - state["power_w"])
                    <= max(15.0, 0.20 * state["power_w"])
                ):
                    target[record.evidence_id] = state["id"]
        for source, target in zip(mapped, mapped[1:], strict=False):
            if source is None or target is None or source["id"] == target["id"]:
                continue
            delta = target["power_w"] - source["power_w"]
            grouped[(source["id"], target["id"])].append(
                replace(
                    record,
                    on_delta_w=delta if delta > 0 else None,
                    off_delta_w=delta if delta < 0 else None,
                    on_delta_var=None,
                    off_delta_var=None,
                )
            )
    prototypes: list[dict[str, Any]] = []
    state_by_id = {state["id"]: state for state in active}
    for (source_id, target_id), members in sorted(grouped.items()):
        if _effective_support(members) < 3.0 or _distinct_days(members) < 2:
            continue
        source, target = state_by_id[source_id], state_by_id[target_id]
        direction = "on" if target["power_w"] > source["power_w"] else "off"
        prototypes.append(
            _rich_transition_prototype(
                assignment_id,
                direction,
                source["power_w"],
                target["power_w"],
                members,
                from_state_id=source_id,
                to_state_id=target_id,
            )
        )
    return prototypes, start_states, stop_states


def _map_state_path_entry(
    entry: Any, active_states: list[dict[str, Any]]
) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    state_id = str(entry.get("state_id") or "").strip()
    power = _model_number(entry.get("power_w"))
    matches = [state for state in active_states if state["id"] == state_id]
    if len(matches) != 1:
        return None
    state = matches[0]
    tolerance = max(15.0, 0.20 * state["power_w"], 3.0 * state.get("spread_w", 0.0))
    return (
        state if power is None or abs(power - state["power_w"]) <= tolerance else None
    )


def _learn_nilm_active_states(
    records: list[_NormalizedAssignmentEvidence],
) -> list[float] | None:
    """Learn up to three compact active plateaus, or an envelope when broad."""
    if not records:
        return []
    one_center = _weighted_median([record.plateau_w for record in records], records)
    if _effective_support(records) < _NILM_STATE_SPLIT_MIN_EFFECTIVE_SUPPORT:
        return [round(one_center, 3)]
    baseline = _weighted_absolute_deviation(records, one_center)
    best: tuple[float, list[list[_NormalizedAssignmentEvidence]]] | None = None
    ordered = sorted(
        records, key=lambda record: (record.plateau_w or 0.0, record.evidence_id)
    )
    for count in range(2, _NILM_MAX_ACTIVE_STATES + 1):
        for groups in _nilm_contiguous_groups(ordered, count):
            centers = [
                _weighted_median([item.plateau_w for item in group], group)
                for group in groups
            ]
            if not _nilm_state_groups_valid(groups, centers):
                continue
            deviation = sum(
                _weighted_absolute_deviation(group, center)
                for group, center in zip(groups, centers, strict=True)
            )
            if (
                baseline <= 0
                or (baseline - deviation) / baseline
                < _NILM_STATE_MIN_DISPERSION_REDUCTION
            ):
                continue
            key = (
                deviation,
                [[item.evidence_id for item in group] for group in groups],
            )
            if best is None or key < (
                best[0],
                [[item.evidence_id for item in group] for group in best[1]],
            ):
                best = (deviation, groups)
    if best is None:
        spread = _weighted_mad([record.plateau_w for record in records], records)
        return None if spread >= 20.0 and len(records) >= 2 else [round(one_center, 3)]
    return [
        round(_weighted_median([item.plateau_w for item in group], group), 3)
        for group in best[1]
    ]


def _nilm_contiguous_groups(
    records: list[_NormalizedAssignmentEvidence], count: int
) -> Iterable[list[list[_NormalizedAssignmentEvidence]]]:
    for cuts in combinations(range(1, len(records)), count - 1):
        boundaries = (0, *cuts, len(records))
        yield [
            records[boundaries[index] : boundaries[index + 1]] for index in range(count)
        ]


def _weighted_absolute_deviation(
    records: list[_NormalizedAssignmentEvidence], center: float
) -> float:
    return sum(
        _evidence_weight(record) * abs((record.plateau_w or 0.0) - center)
        for record in records
    )


def _nilm_state_groups_valid(
    groups: list[list[_NormalizedAssignmentEvidence]], centers: list[float]
) -> bool:
    if any(
        _effective_support(group) < _NILM_STATE_MIN_EFFECTIVE_SUPPORT
        or _distinct_days(group) < _NILM_STATE_MIN_DISTINCT_DAYS
        for group in groups
    ):
        return False
    for left, right, left_group, right_group in zip(
        centers, centers[1:], groups, groups[1:], strict=False
    ):
        left_spread = _weighted_mad([item.plateau_w for item in left_group], left_group)
        right_spread = _weighted_mad(
            [item.plateau_w for item in right_group], right_group
        )
        pooled = (left_spread + right_spread) / 2
        if right - left <= max(50.0, 3.0 * pooled, 0.15 * right):
            return False
    return True


def _state_members(
    state_powers: list[float], records: list[_NormalizedAssignmentEvidence]
) -> list[tuple[float, list[_NormalizedAssignmentEvidence]]]:
    members = [[] for _ in state_powers]
    for record in records:
        index = min(
            range(len(state_powers)),
            key=lambda item: (
                abs((record.plateau_w or 0.0) - state_powers[item]),
                item,
            ),
        )
        members[index].append(record)
    return list(zip(state_powers, members, strict=True))


def _count_values(values: Iterable[str | None]) -> dict[str, int]:
    counts: defaultdict[str, int] = defaultdict(int)
    for value in values:
        if value:
            counts[value] += 1
    return dict(sorted(counts.items()))


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _weighted_percentile(
    values: list[float],
    records: list[_NormalizedAssignmentEvidence],
    fraction: float,
) -> float:
    pairs = sorted(
        (float(value), _evidence_weight(record))
        for value, record in zip(values, records, strict=False)
    )
    target = sum(weight for _, weight in pairs) * fraction
    cumulative = 0.0
    for value, weight in pairs:
        cumulative += weight
        if cumulative >= target:
            return value
    return pairs[-1][0]


def _rich_transition_prototype(
    assignment_id: str,
    direction: str,
    start: float,
    end: float,
    records: list[_NormalizedAssignmentEvidence],
    *,
    from_state_id: str | None = None,
    to_state_id: str | None = None,
) -> dict[str, Any]:
    values = [
        record.on_delta_w if direction == "on" else record.off_delta_w
        for record in records
    ]
    center = _weighted_median(values, records)
    inferred = direction == "off" and all(record.inferred_stop for record in records)
    from_state_id = from_state_id or ("off" if direction == "on" else "running")
    to_state_id = to_state_id or ("running" if direction == "on" else "off")
    kind = _semantic_transition_kind(
        direction,
        from_state_id,
        to_state_id,
        start,
        end,
    )
    prototype = {
        "id": _canonical_prototype_id(assignment_id, kind, from_state_id, to_state_id),
        "kind": kind,
        "direction": direction,
        "from_state_id": from_state_id,
        "to_state_id": to_state_id,
        "from_state_w": round(start, 3),
        "to_state_w": round(end, 3),
        "delta_w": round(center, 3),
        "spread_w": round(_weighted_mad(values, records), 3),
        "sample_count": len(records),
        "effective_support": round(
            _weighted_support(records) * (_LEGACY_STOP_WEIGHT if inferred else 1.0), 3
        ),
        "distinct_days": _distinct_days(records),
        "evidence_kind": "inferred_legacy_stop" if inferred else "observed",
    }
    vars_ = [
        record.on_delta_var if direction == "on" else record.off_delta_var
        for record in records
    ]
    var_records = [
        record
        for value, record in zip(vars_, records, strict=False)
        if value is not None
    ]
    if var_records:
        var_values = [value for value in vars_ if value is not None]
        var_center = _weighted_median(var_values, var_records)
        prototype.update(
            delta_var=round(var_center, 3),
            spread_var=round(_weighted_mad(var_values, var_records), 3),
        )
    return prototype


def _semantic_transition_kind(
    direction: str,
    from_state_id: str,
    to_state_id: str,
    from_state_w: float,
    to_state_w: float,
) -> str:
    """Return lifecycle semantics while retaining electrical direction separately."""
    if from_state_id == "off" and to_state_id != "off":
        return "start"
    if from_state_id != "off" and to_state_id == "off":
        return "stop"
    if to_state_w > from_state_w:
        return "state_up"
    if to_state_w < from_state_w:
        return "state_down"
    return "state_up" if direction == "on" else "state_down"


def _canonical_prototype_id(
    assignment_id: str,
    kind: str,
    from_state_id: str,
    to_state_id: str,
) -> str:
    """Return an assignment-scoped transition identity when ownership is known."""
    return (
        f"{assignment_id}:{kind}:{from_state_id}->{to_state_id}"
        if assignment_id
        else f"{kind}:{from_state_id}->{to_state_id}"
    )


def _evidence_weight(record: _NormalizedAssignmentEvidence) -> float:
    return max(record.quality, 0.05) * _SOURCE_TRUST[record.source_type]


def _effective_support(
    records: Iterable[_NormalizedAssignmentEvidence], multiplier: float = 1.0
) -> float:
    weights = [_evidence_weight(record) * multiplier for record in records]
    return (
        sum(weights) ** 2 / sum(weight * weight for weight in weights)
        if weights
        else 0.0
    )


def _weighted_support(records: Iterable[_NormalizedAssignmentEvidence]) -> float:
    return sum(_evidence_weight(record) for record in records)


def _distinct_days(records: Iterable[_NormalizedAssignmentEvidence]) -> int:
    return len({record.local_day for record in records})


def _close_rejected_conflicts(
    negatives: list[_NormalizedAssignmentEvidence],
    on: list[_NormalizedAssignmentEvidence],
    off: list[_NormalizedAssignmentEvidence],
) -> int:
    centers = [record.on_delta_w for record in on] + [
        abs(record.off_delta_w) for record in off
    ]
    return sum(
        1
        for record in negatives
        if any(
            value is not None and abs(abs(value) - center) <= max(10.0, center * 0.15)
            for value in (record.on_delta_w, record.off_delta_w)
            for center in centers
            if center is not None
        )
    )


def _evidence_confidence(
    records: list[_NormalizedAssignmentEvidence],
    on: list[_NormalizedAssignmentEvidence],
    off: list[_NormalizedAssignmentEvidence],
    conflicts: int,
    *,
    state_support: float,
) -> float:
    support = min(_effective_support(records) / 8, 1.0)
    days = min(_distinct_days(records) / 6, 1.0)
    directional = (bool(on) + bool(off)) / 2
    spreads = [
        _weighted_mad([record.on_delta_w for record in on], on)
        / max(abs(_weighted_median([record.on_delta_w for record in on], on)), 1.0)
        if on
        else 0.0,
        _weighted_mad([record.off_delta_w for record in off], off)
        / max(abs(_weighted_median([record.off_delta_w for record in off], off)), 1.0)
        if off
        else 0.0,
        _weighted_mad(
            [record.plateau_w for record in records if record.plateau_w is not None],
            [record for record in records if record.plateau_w is not None],
        )
        / max(
            _weighted_median(
                [
                    record.plateau_w
                    for record in records
                    if record.plateau_w is not None
                ],
                [record for record in records if record.plateau_w is not None],
            ),
            1.0,
        )
        if any(record.plateau_w is not None for record in records)
        else 0.0,
    ]
    if off:
        off_values = [abs(record.off_delta_w) for record in off]
        spreads.append(
            (_percentile(off_values, 0.9) - _percentile(off_values, 0.1))
            / max(_weighted_median(off_values, off), 1.0)
        )
    dispersion = min(max(spreads), 1.0)
    inferred_only = bool(records) and all(record.inferred_stop for record in records)
    quality = sum(record.quality for record in records) / len(records)
    score = (
        (0.1 + 0.35 * support + 0.15 * days + 0.2 * directional + 0.2 * state_support)
        * quality
        * (1 - 0.5 * dispersion)
        * (1 - min(conflicts * 0.1, 0.4))
    )
    confidence_cap = (
        0.25
        if inferred_only
        else _CONFIDENCE_CAP
        if state_support > 0
        else _TRANSITION_ONLY_CONFIDENCE_CAP
    )
    return round(min(score, confidence_cap), 3)


def _empty_assignment_model(normalized: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "model_schema_version": 2,
        "model_kind": "binary",
        "role": normalized["role"],
        "power_states_w": [],
        "states": [],
        "transition_prototypes": [],
        "run_profile": {},
        "evidence_summary": {
            "positive_count": 0,
            "negative_count": 0,
            "positive_distinct_days": 0,
            "effective_support": 0.0,
            "state_support": 0.0,
            "source_counts": {},
            "inferred_stop_count": 0,
            "close_rejected_conflicts": 0,
            "quality_issues": [],
        },
        "evidence_confidence": 0.0,
        "model_confidence": 0.0,
        "model_revision": normalized["model_revision"],
        "model_fingerprint": "",
    }


def _model_fingerprint(model: Mapping[str, Any]) -> str:
    parts = repr(
        (
            model.get("power_states_w"),
            model.get("model_kind"),
            model.get("states"),
            sorted(
                (
                    item.get("id"),
                    item.get("kind"),
                    item.get("direction"),
                    item.get("from_state_id"),
                    item.get("to_state_id"),
                    item.get("from_state_w"),
                    item.get("to_state_w"),
                    item.get("delta_w"),
                    item.get("spread_w"),
                    item.get("delta_var"),
                    item.get("spread_var"),
                    item.get("sample_count"),
                    item.get("effective_support"),
                    item.get("distinct_days"),
                )
                for item in model.get("transition_prototypes", [])
            ),
            model.get("run_profile"),
            model.get("state_dwell_profiles"),
            model.get("evidence_summary"),
            model.get("model_confidence"),
            model.get("evidence_confidence"),
        )
    )
    return sha256(parts.encode()).hexdigest()[:16]


def _is_schema_2_interval(interval: Mapping[str, Any]) -> bool:
    """Return whether an interval uses backend-derived directional evidence."""
    version = _model_number(interval.get("evidence_schema_version"))
    return version is not None and version >= 2


def _positive_number(value: Any) -> float | None:
    number = _model_number(value)
    return number if number is not None and number > 0 else None


def _duration_seconds(source: Mapping[str, Any]) -> float | None:
    duration = _positive_number(source.get("duration_s"))
    if duration is not None:
        return duration
    start = _nilm_datetime(source.get("start"))
    end = _nilm_datetime(source.get("end"))
    return (end - start).total_seconds() if start and end and end > start else None


def _quality(source: Mapping[str, Any]) -> float:
    value = next(
        (
            _model_number(source.get(key))
            for key in (
                "evidence_confidence",
                "power_confidence",
                "pairing_confidence",
                "confidence",
            )
            if _model_number(source.get(key)) is not None
        ),
        0.0,
    )
    coverage = _model_number(source.get("power_coverage"))
    return min(
        max(
            value * (min(max(coverage, 0.0), 1.0) if coverage is not None else 1.0), 0.0
        ),
        1.0,
    )


def _schema_2_interval_confidence(interval: Mapping[str, Any]) -> float:
    """Bound backend evidence confidence by its actual power coverage."""
    confidence = next(
        (
            value
            for key in ("evidence_confidence", "power_confidence", "confidence")
            if (value := _model_number(interval.get(key))) is not None
        ),
        0.0,
    )
    coverage = _model_number(interval.get("power_coverage"))
    if coverage is not None:
        confidence *= min(max(coverage, 0.0), 1.0)
    return min(max(confidence, 0.0), 1.0)


def _schema_2_interval_plateau(interval: Mapping[str, Any]) -> float | None:
    """Return complete, eligible schema-2 active-state evidence if available."""
    coverage = _model_number(interval.get("power_coverage"))
    if (
        interval.get("plateau_eligible") is not True
        or coverage is None
        or coverage < DEFAULT_THRESHOLDS.complete_energy_coverage
    ):
        return None
    for key in ("median_power_w", "average_power_w"):
        if (value := _model_number(interval.get(key))) is not None and value > 0:
            return value
    return None


def normalize_nilm_assignment_model(assignment: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize optional persisted assignment model fields conservatively."""
    assignment_id = str(assignment.get("assignment_id") or "").strip()
    role = assignment.get("role")
    states = assignment.get("power_states_w")
    confidence = _model_number(assignment.get("model_confidence"))
    valid_states = (
        [_model_number(value) for value in states] if isinstance(states, list) else []
    )
    prototypes: list[dict[str, Any]] = []
    stored_prototypes = assignment.get("transition_prototypes")
    for item in stored_prototypes if isinstance(stored_prototypes, list) else ():
        if not isinstance(item, Mapping) or item.get("direction") not in {"on", "off"}:
            continue
        values = [
            _model_number(item.get(key))
            for key in ("from_state_w", "to_state_w", "delta_w", "spread_w")
        ]
        if any(value is None for value in values):
            continue
        direction = str(item["direction"])
        from_state_id = str(item.get("from_state_id") or "").strip() or (
            "off" if direction == "on" else "running"
        )
        to_state_id = str(item.get("to_state_id") or "").strip() or (
            "running" if direction == "on" else "off"
        )
        kind = _semantic_transition_kind(
            direction,
            from_state_id,
            to_state_id,
            values[0],
            values[1],
        )
        stored_id = str(item.get("id") or "").strip()
        canonical_id = _canonical_prototype_id(
            assignment_id,
            kind,
            from_state_id,
            to_state_id,
        )
        prototype_id = canonical_id if assignment_id else stored_id or canonical_id
        stored_aliases = item.get("legacy_ids")
        aliases: list[str] = []
        for value in (
            stored_id,
            *(stored_aliases if isinstance(stored_aliases, list | tuple) else ()),
        ):
            alias = str(value or "").strip()
            if alias and alias != prototype_id and alias not in aliases:
                aliases.append(alias)
        spread_var = _model_number(item.get("spread_var"))
        prototype: dict[str, Any] = {
            "id": prototype_id,
            "kind": kind,
            "direction": direction,
            "from_state_w": values[0],
            "to_state_w": values[1],
            "delta_w": values[2],
            "spread_w": max(values[3], 0.0),
            "sample_count": _model_nonnegative_int(item.get("sample_count")),
            "effective_support": max(
                _model_number(item.get("effective_support"))
                or _model_nonnegative_int(item.get("sample_count")),
                0.0,
            ),
            "distinct_days": _model_nonnegative_int(item.get("distinct_days")),
            "evidence_kind": str(item.get("evidence_kind") or "observed"),
            "from_state_id": from_state_id,
            "to_state_id": to_state_id,
        }
        if aliases:
            prototype["legacy_ids"] = aliases
        if (delta_var := _model_number(item.get("delta_var"))) is not None:
            prototype["delta_var"] = delta_var
        if spread_var is not None:
            prototype["spread_var"] = max(spread_var, 0.0)
        prototypes.append(prototype)
    state_values = (
        valid_states if all(value is not None for value in valid_states) else []
    )
    active = state_values[1] if len(state_values) > 1 else None
    states = (
        [
            {"id": "off", "kind": "off", "power_w": 0.0, "spread_w": 0.0},
            {
                "id": "running",
                "kind": "running",
                "power_w": active,
                "spread_w": 0.0,
                "power_source": "legacy",
            },
        ]
        if active is not None
        else []
    )
    if isinstance(assignment.get("states"), list):
        rich_states = []
        for item in assignment["states"]:
            state_id = (
                str(item.get("id") or "").strip() if isinstance(item, Mapping) else ""
            )
            if (
                not state_id
                or (state_id != "off" and not state_id.startswith("active_"))
                and state_id != "running"
            ):
                continue
            if (power := _model_number(item.get("power_w"))) is None:
                continue
            state = {
                "id": state_id,
                "kind": "off"
                if state_id == "off"
                else ("active" if state_id.startswith("active_") else "running"),
                "power_w": power,
                "spread_w": max(_model_number(item.get("spread_w")) or 0.0, 0.0),
            }
            if state_id != "off" and isinstance(item.get("power_source"), str):
                state["power_source"] = item["power_source"]
            rich_states.append(state)
        if rich_states and sum(item["id"] == "off" for item in rich_states) == 1:
            states = sorted(
                rich_states,
                key=lambda item: (item["id"] != "off", item["power_w"], item["id"]),
            )
            if not state_values:
                state_values = [item["power_w"] for item in states]
    state_by_id = {item["id"]: item["power_w"] for item in states}
    if state_by_id:
        prototypes = [
            item
            for item in prototypes
            if _prototype_states_match_persisted_powers(item, state_by_id)
        ]
    prototypes.sort(key=lambda item: (item["direction"], item["delta_w"], item["id"]))
    normalized = {
        "model_schema_version": 2,
        "model_kind": str(assignment.get("model_kind") or "binary")
        if str(assignment.get("model_kind") or "binary")
        in {"binary", "multi_state", "variable_envelope"}
        else "binary",
        "role": role.strip() if isinstance(role, str) and role.strip() else "component",
        "power_states_w": state_values,
        "states": states,
        "transition_prototypes": prototypes,
        "model_confidence": min(max(confidence or 0.0, 0.0), 1.0),
        "evidence_confidence": min(
            max(
                _model_number(assignment.get("evidence_confidence"))
                or confidence
                or 0.0,
                0.0,
            ),
            1.0,
        ),
        "model_revision": _model_nonnegative_int(assignment.get("model_revision")),
        "model_fingerprint": str(assignment.get("model_fingerprint") or ""),
    }
    if isinstance(assignment.get("run_profile"), Mapping):
        normalized["run_profile"] = {
            name: _normalize_assignment_profile(profile)
            for name, profile in assignment["run_profile"].items()
            if isinstance(name, str) and isinstance(profile, Mapping)
        }
    if isinstance(assignment.get("state_dwell_profiles"), Mapping):
        active_state_ids = {
            str(state.get("id") or "") for state in states if state.get("id") != "off"
        }
        profiles = {
            str(state_id): _normalize_assignment_profile(profile)
            for state_id, profile in assignment["state_dwell_profiles"].items()
            if str(state_id) in active_state_ids and isinstance(profile, Mapping)
        }
        if profiles:
            normalized["state_dwell_profiles"] = profiles
    if isinstance(assignment.get("evidence_summary"), Mapping):
        summary = assignment["evidence_summary"]
        normalized["evidence_summary"] = {
            "positive_count": _model_nonnegative_int(summary.get("positive_count")),
            **{
                key: number
                for key in (
                    "negative_count",
                    "positive_distinct_days",
                    "effective_support",
                    "state_support",
                    "close_rejected_conflicts",
                    "inferred_stop_count",
                )
                if (number := _model_number(summary.get(key))) is not None
            },
            "quality_issues": [
                item
                for item in summary.get("quality_issues", ())
                if isinstance(item, str)
            ],
        }
        if isinstance(summary.get("source_counts"), Mapping):
            normalized["evidence_summary"]["source_counts"] = {
                str(key): _model_nonnegative_int(value)
                for key, value in summary["source_counts"].items()
                if isinstance(key, str)
            }
    if not normalized["model_fingerprint"] and state_values:
        normalized["model_fingerprint"] = _model_fingerprint(normalized)
    return normalized


def _prototype_states_match_persisted_powers(
    prototype: Mapping[str, Any], state_by_id: Mapping[str, float]
) -> bool:
    for id_key, power_key in (
        ("from_state_id", "from_state_w"),
        ("to_state_id", "to_state_w"),
    ):
        state_id = str(prototype.get(id_key) or "").strip()
        if state_id and state_id in state_by_id:
            power = _model_number(prototype.get(power_key))
            if power is None or not isclose(power, state_by_id[state_id], abs_tol=1e-6):
                return False
    return True


def _normalize_assignment_profile(profile: Mapping[str, Any]) -> dict[str, Any]:
    normalized = {
        field: number
        for field, raw in profile.items()
        if (number := _model_number(raw)) is not None
    }
    if profile.get("source") in {"measured", "estimated", "mixed", "unknown"}:
        normalized["source"] = profile["source"]
    if isinstance(profile.get("source_counts"), Mapping):
        normalized["source_counts"] = {
            str(key): _model_nonnegative_int(value)
            for key, value in profile["source_counts"].items()
            if isinstance(key, str)
        }
    return normalized


def nilm_assignment_model_is_compound_eligible(
    assignment: Mapping[str, Any],
    prototype: Mapping[str, Any] | None = None,
) -> bool:
    """Return whether a candidate transition has sufficient compound evidence."""
    prototypes = assignment.get("transition_prototypes")
    if not isinstance(prototypes, list):
        return False
    candidates = [prototype] if prototype is not None else prototypes
    learned = any(
        isinstance(item, Mapping)
        and _model_nonnegative_int(item.get("sample_count")) >= 3
        and _model_number(item.get("effective_support", item.get("sample_count")))
        is not None
        and _model_number(item.get("effective_support", item.get("sample_count")))
        >= 3.0
        for item in candidates
    )
    confidence = _model_number(assignment.get("model_confidence"))
    summary = assignment.get("evidence_summary")
    state_support = (
        _model_number(summary.get("state_support"))
        if isinstance(summary, Mapping)
        else None
    )
    return (
        learned
        and confidence is not None
        and confidence >= 0.70
        and state_support is not None
        and state_support > 0
    )


def _transition_prototype(
    direction: str,
    from_state_w: float,
    to_state_w: float,
    delta_w: float,
    values: list[float],
    var_values: list[float],
) -> dict[str, Any]:
    center = median(values)
    prototype = {
        "direction": direction,
        "from_state_w": round(from_state_w, 3),
        "to_state_w": round(to_state_w, 3),
        "delta_w": round(delta_w, 3),
        "spread_w": round(median(abs(value - center) for value in values), 3),
        "sample_count": len(values),
    }
    if var_values:
        var_center = median(var_values)
        prototype.update(
            {
                "delta_var": round(var_center, 3),
                "spread_var": round(
                    median(abs(value - var_center) for value in var_values), 3
                ),
            }
        )
    return prototype


def _model_number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def _model_nonnegative_int(value: Any) -> int:
    number = _model_number(value)
    return int(number) if number is not None and number >= 0 else 0


def _session_transition_values(
    session: Mapping[str, Any],
) -> tuple[float | None, float | None]:
    legacy = _model_number(session.get("median_power_w"))
    on_delta = _session_edge_metric(
        session,
        value_key="on_delta_w",
        edge_id_key="on_edge_id",
        metric="w",
    )
    off_delta = _session_edge_metric(
        session,
        value_key="off_delta_w",
        edge_id_key="off_edge_id",
        metric="w",
    )
    return (
        on_delta if on_delta is not None else legacy,
        off_delta
        if off_delta is not None
        else (-abs(legacy) if legacy is not None else None),
    )


def _session_edge_metric(
    session: Mapping[str, Any],
    *,
    value_key: str,
    edge_id_key: str,
    metric: str,
) -> float | None:
    if (value := _model_number(session.get(value_key))) is not None:
        return value
    prefix = f"{metric}="
    for token in str(session.get(edge_id_key) or "").split("|"):
        if token.startswith(prefix):
            return _model_number(token.removeprefix(prefix))
    return None


@dataclass(frozen=True, slots=True)
class NilmApplianceIdentity:
    """Stable logical identity for one NILM appliance assignment."""

    appliance_key: str
    assignment_id: str
    appliance_id: str
    display_name: str
    mains_circuit_id: str
    mains_source_entity_id: str | None
    appliance_profile: str


def nilm_display_name(
    display_name: str,
    configured_circuit_names: Iterable[str] = (),
) -> str:
    """Disambiguate an estimated appliance from configured circuit names."""
    name = str(display_name or "").strip()
    configured = {
        str(value or "").strip().casefold()
        for value in configured_circuit_names
        if str(value or "").strip()
    }
    return f"{name} (estimated)" if name.casefold() in configured else name


def build_nilm_appliance_identity(
    assignment: Mapping[str, Any],
    *,
    mains_source_entity_id: str | None = None,
    configured_circuit_names: Iterable[str] = (),
) -> NilmApplianceIdentity:
    """Build an appliance identity without conflating it with its mains source."""
    assignment_id = str(assignment.get("assignment_id") or "").strip()
    if not assignment_id:
        raise ValueError("Missing assignment_id.")
    appliance_id = str(assignment.get("appliance_id") or assignment_id).strip()
    display_name = str(
        assignment.get("display_name") or appliance_id or assignment_id
    ).strip()
    return NilmApplianceIdentity(
        appliance_key=f"nilm:{assignment_id}",
        assignment_id=assignment_id,
        appliance_id=appliance_id,
        display_name=nilm_display_name(display_name, configured_circuit_names),
        mains_circuit_id=str(assignment.get("mains_circuit_id") or "").strip(),
        mains_source_entity_id=(
            str(mains_source_entity_id).strip() if mains_source_entity_id else None
        ),
        appliance_profile=str(
            assignment.get("appliance_profile") or "nilm_virtual"
        ).strip(),
    )


def nilm_appliance_detail_path(
    identity: NilmApplianceIdentity, *, entry_id: str | None = None
) -> str:
    """Return the appliance-scoped detail route for a NILM identity."""
    return "/circuitsetup-energy-analyzer-evidence?" + urlencode(
        {
            "circuit_id": identity.mains_circuit_id,
            "assignment_id": identity.assignment_id,
            **({"entry_id": entry_id} if entry_id else {}),
            "nilm_workspace": "1",
            "appliance_detail": "1",
        }
    )


def build_nilm_appliance_alert_payload(
    identity: NilmApplianceIdentity,
    *,
    entry_id: str | None = None,
    session_id: str | None = None,
    signature_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Return explicit appliance target, mains source, and evidence context."""
    return {
        "primary_target": identity.appliance_key,
        "source_context": {
            "mains_circuit_id": identity.mains_circuit_id,
            "mains_source_entity_id": identity.mains_source_entity_id,
        },
        "evidence_context": {
            "assignment_id": identity.assignment_id,
            "session_id": session_id,
            "signature_fingerprint": signature_fingerprint,
        },
        "appliance_detail_path": nilm_appliance_detail_path(
            identity, entry_id=entry_id
        ),
    }


def summarize_nilm_assignment_sessions(
    assignment: Mapping[str, Any],
    sessions: Iterable[Mapping[str, Any]],
    *,
    now: datetime,
    time_zone: str = "UTC",
) -> dict[str, Any]:
    """Summarize only the sessions owned by one NILM assignment."""
    assignment_id = str(assignment.get("assignment_id") or "").strip()
    assigned_session_ids = {
        str(value).strip()
        for value in _nilm_list(assignment.get("session_ids"))
        if str(value).strip()
    }
    rejected_session_ids = {
        str(value).strip()
        for value in _nilm_list(assignment.get("rejected_session_ids"))
        if str(value).strip()
    }
    owned_sessions = [
        dict(session)
        for session in sessions
        if _nilm_session_owned_by_assignment(
            session,
            assignment_id=assignment_id,
            assigned_session_ids=assigned_session_ids,
        )
    ]
    zone = _nilm_zone(time_zone)
    local_today = _nilm_aware(now).astimezone(zone).date()
    day_start = datetime.combine(local_today, time.min, tzinfo=zone)
    day_end = day_start + timedelta(days=1)
    runtime_today = 0.0
    energy_today = 0.0
    run_count_today = 0
    open_session: Mapping[str, Any] | None = None
    latest_session: Mapping[str, Any] | None = None
    latest_seen: datetime | None = None
    for session in owned_sessions:
        if str(session.get("session_id") or "").strip() in rejected_session_ids:
            continue
        start = _nilm_datetime(session.get("start"))
        if start is None:
            continue
        end = _nilm_datetime(session.get("end"))
        if end is not None and (latest_seen is None or end > latest_seen):
            latest_seen = end
            latest_session = session
        if end is None:
            current_open_start = (
                _nilm_datetime(open_session.get("start"))
                if open_session is not None
                else None
            )
            if current_open_start is None or start > current_open_start:
                open_session = session
        session_end = end or now
        overlap_start = max(start, day_start)
        overlap_end = min(session_end, day_end)
        if overlap_end <= overlap_start:
            continue
        if start.astimezone(zone).date() == local_today:
            run_count_today += 1
        overlap_duration = max(
            0.0,
            (
                overlap_end.astimezone(UTC) - overlap_start.astimezone(UTC)
            ).total_seconds(),
        )
        runtime_today += overlap_duration
        total_duration = max(
            0.0,
            (session_end.astimezone(UTC) - start.astimezone(UTC)).total_seconds(),
        )
        session_energy = max(
            _nilm_number(session.get("estimated_energy_kwh")) or 0.0,
            0.0,
        )
        if end is None and session_energy == 0.0:
            session_energy = (
                max(_nilm_number(session.get("median_power_w")) or 0.0, 0.0)
                * total_duration
                / 3_600_000.0
            )
        day_energy = _nilm_number(session.get("energy_today_kwh"))
        if (
            session.get("energy_local_day") == local_today.isoformat()
            and session.get("energy_time_zone") == str(zone)
            and day_energy is not None
            and 0.0 <= day_energy <= session_energy
        ):
            energy_today += day_energy
        elif total_duration > 0:
            energy_today += session_energy * (overlap_duration / total_duration)
    current_duration = None
    if open_session is not None:
        open_start = _nilm_datetime(open_session.get("start"))
        if open_start is not None:
            current_duration = max(
                0.0,
                (now.astimezone(UTC) - open_start.astimezone(UTC)).total_seconds(),
            )
    return {
        "sessions": owned_sessions,
        "runtime_today_seconds": round(runtime_today, 3),
        "run_count_today": run_count_today,
        "estimated_energy_today_kwh": round(energy_today, 3),
        "current_session_duration_seconds": (
            round(current_duration, 3) if current_duration is not None else None
        ),
        "current_session_id": (
            str(open_session.get("session_id") or "") or None
            if open_session is not None
            else None
        ),
        "last_matched_session_id": (
            str(latest_session.get("session_id") or "") or None
            if latest_session is not None
            else None
        ),
    }


def evaluate_nilm_validation_readiness(
    assignment: Mapping[str, Any],
    sessions: Iterable[Mapping[str, Any]],
    *,
    min_confirmed_sessions: int = 5,
    min_distinct_days: int = 3,
    max_false_positive_rate: float = 0.2,
    min_confidence: float = 0.75,
    time_zone: str = "UTC",
) -> dict[str, Any]:
    """Gate NILM comparisons and publication with established validation rules.

    The top-level result is the long-standing today-vs-normal contract.  The
    nested ``publication_readiness`` result explains the same evidence in
    context-specific gates; it is not a second scoring or readiness engine.
    """
    session_records = tuple(
        session for session in sessions if isinstance(session, Mapping)
    )
    confirmed_ids = {
        str(value).strip()
        for value in _nilm_list(assignment.get("confirmed_session_ids"))
        if str(value).strip()
    }
    rejected_ids = {
        str(value).strip()
        for value in _nilm_list(assignment.get("rejected_session_ids"))
        if str(value).strip()
    }
    zone = _nilm_zone(time_zone)
    confirmed_days = {
        start.astimezone(zone).date()
        for session in session_records
        if str(session.get("session_id") or "").strip() in confirmed_ids
        and (start := _nilm_datetime(session.get("start"))) is not None
    }
    validation_total = len(confirmed_ids) + len(rejected_ids)
    stored_false_positive_rate = _nilm_number(assignment.get("false_positive_rate"))
    false_positive_rate = (
        stored_false_positive_rate
        if stored_false_positive_rate is not None
        else len(rejected_ids) / validation_total
        if validation_total
        else 0.0
    )
    feedback_evidence_score = _nilm_number(assignment.get("feedback_evidence_score"))
    validation_confidence = feedback_evidence_score or 0.0
    ready = (
        len(confirmed_ids) >= max(min_confirmed_sessions, 0)
        and len(confirmed_days) >= max(min_distinct_days, 0)
        and false_positive_rate <= max_false_positive_rate
        and feedback_evidence_score is not None
        and feedback_evidence_score >= min_confidence
    )
    assignment_id = str(assignment.get("assignment_id") or "").strip()
    assigned_session_ids = {
        str(value).strip()
        for value in _nilm_list(assignment.get("session_ids"))
        if str(value).strip()
    }
    matching_sessions = tuple(
        session
        for session in session_records
        if _nilm_session_owned_by_assignment(
            session,
            assignment_id=assignment_id,
            assigned_session_ids=assigned_session_ids,
        )
    )
    reasons: list[str] = []
    evidence_reasons: list[str] = []
    gates: dict[str, str] = {}

    lifecycle_state = str(assignment.get("lifecycle_state") or "").strip().lower()
    if assignment.get("conversion_state") == "direct_meter":
        evidence_reasons.append("direct_meter_conversion")
    if lifecycle_state in {"ignored", "retired", "deleted"}:
        evidence_reasons.append("lifecycle_not_publishable")
    elif lifecycle_state not in {
        "assigned",
        "validated",
        "ready_to_publish",
        "published",
    }:
        evidence_reasons.append("lifecycle_not_validated")
    fingerprints = {
        str(value).strip()
        for value in _nilm_list(assignment.get("signature_fingerprints"))
        if str(value).strip()
    }
    model = assignment.get("model")
    transition_prototypes = assignment.get("transition_prototypes")
    if not transition_prototypes and isinstance(model, Mapping):
        transition_prototypes = model.get("transition_prototypes")
    model_directions = {
        str(prototype.get("direction") or "").strip()
        for prototype in _nilm_list(transition_prototypes)
        if isinstance(prototype, Mapping)
        and str(prototype.get("direction") or "").strip()
    }
    if (
        fingerprints
        and not any(map(nilm_signature_is_assignable, fingerprints))
        and model_directions != {"on", "off"}
    ):
        evidence_reasons.append("incomplete_appliance_run")
    if (
        assignment.get("role") == "primary"
        or assignment_id.endswith("-configured-primary")
    ) and not fingerprints:
        evidence_reasons.append("primary_signature_unconfirmed")
    if not any(
        _nilm_list(assignment.get(key))
        for key in ("signature_fingerprints", "session_ids", "label_interval_ids")
    ):
        evidence_reasons.append("no_detected_load_assigned")
    if (
        assignment.get("helper_required") is True
        or assignment.get("requires_helper") is True
    ) and not _nilm_list(assignment.get("helper_links")):
        evidence_reasons.append("helper_confirmation_required")
    if len(confirmed_ids) < max(min_confirmed_sessions, 0):
        evidence_reasons.append("insufficient_independent_evidence")
    if len(confirmed_days) < max(min_distinct_days, 0):
        evidence_reasons.append("insufficient_unique_days")
    reasons.extend(evidence_reasons)
    gates["evidence"] = "fail" if evidence_reasons else "pass"

    if feedback_evidence_score is None:
        gates["feedback_evidence"] = "unavailable"
        reasons.append("feedback_evidence_unavailable")
    elif feedback_evidence_score < min_confidence:
        gates["feedback_evidence"] = "fail"
        reasons.append("insufficient_feedback_evidence")
    else:
        gates["feedback_evidence"] = "pass"

    model_fit = _nilm_number(
        assignment.get("model_fit", assignment.get("model_confidence"))
    )
    if model_fit is None or model_fit <= 0.0:
        gates["model_fit"] = "unavailable"
        reasons.append("model_fit_unavailable")
    else:
        gates["model_fit"] = "pass"

    validation_status = str(assignment.get("validation_status") or "").strip().lower()
    if validation_status == "conflict" or false_positive_rate > max_false_positive_rate:
        gates["validation"] = "fail"
        reasons.append("validation_false_positive_rate_exceeded")
    elif (
        _nilm_number(assignment.get("validation_evaluable_session_count")) is None
        or _nilm_number(assignment.get("validation_precision")) is None
    ):
        gates["validation"] = "unavailable"
        reasons.append("held_out_validation_unavailable")
    else:
        gates["validation"] = "pass"

    if any(bool(session.get("ambiguous")) for session in matching_sessions):
        gates["ambiguity"] = "fail"
        reasons.append("ambiguous_evidence_present")
    else:
        gates["ambiguity"] = "pass"

    poor_quality_values = {"blocked", "failed", "poor", "unavailable", "invalid"}
    poor_data_quality = any(
        str(assignment.get(key) or "").strip().lower() in poor_quality_values
        for key in ("data_quality", "data_quality_status", "source_quality")
    )
    # Persisted session rows retain these exact coverage and diagnostic values;
    # an unretained positive quality label is not enough to pass publication.
    quality_observed = False
    for session in matching_sessions:
        flags = {
            str(flag).strip().lower()
            for flag in _nilm_list(session.get("quality_flags"))
            if str(flag).strip()
        }
        if any(
            flag in poor_quality_values
            or any(
                fragment in flag
                for fragment in (
                    "stale",
                    "partial",
                    "negative_residual",
                    "missing_known_source",
                    "unavailable_known_source",
                )
            )
            for flag in flags
        ):
            poor_data_quality = True
        for key in (
            "known_source_coverage_min",
            "known_source_coverage_time_weighted",
        ):
            value = _nilm_number(session.get(key))
            if value is not None:
                quality_observed = True
                if value != 1.0:
                    poor_data_quality = True
        for key in (
            "stale_subtraction_prevented_count",
            "partial_residual_point_count",
            "negative_residual_point_count",
        ):
            value = _nilm_number(session.get(key))
            if value is not None:
                quality_observed = True
                if value != 0.0:
                    poor_data_quality = True
    if poor_data_quality:
        gates["data_quality"] = "fail"
        reasons.append("insufficient_source_quality")
    elif not quality_observed:
        gates["data_quality"] = "unavailable"
        reasons.append("source_quality_unavailable")
    else:
        gates["data_quality"] = "pass"

    completed_sessions = tuple(
        session for session in matching_sessions if session.get("end")
    )
    if not completed_sessions:
        gates["energy_quality"] = "not_required"
    elif any(
        str(session.get("energy_source") or "").strip().lower()
        in {"unavailable", "transition_fallback"}
        for session in completed_sessions
    ):
        gates["energy_quality"] = "fail"
        reasons.append("insufficient_energy_quality")
    else:
        gates["energy_quality"] = "pass"

    ordered_reasons = list(dict.fromkeys(reasons))
    ordered_gates = {
        name: gates[name]
        for name in (
            "evidence",
            "feedback_evidence",
            "model_fit",
            "validation",
            "ambiguity",
            "data_quality",
            "energy_quality",
        )
    }
    failed = {name for name, status in ordered_gates.items() if status == "fail"}
    unavailable = {
        name for name, status in ordered_gates.items() if status == "unavailable"
    }
    if failed & {"ambiguity", "data_quality", "energy_quality"}:
        publication_status = "blocked"
    elif unavailable:
        publication_status = "manual_review"
    elif failed:
        publication_status = "learning"
    else:
        publication_status = "ready"
    publication_readiness = {
        "status": publication_status,
        "reasons": ordered_reasons,
        "gates": ordered_gates,
        "semantics_version": NILM_CONFIDENCE_SEMANTICS_VERSION,
    }
    return {
        "ready": ready,
        "today_vs_normal_enabled": ready,
        "status": "ready" if ready else "needs_validation",
        "confirmed_sessions": len(confirmed_ids),
        "distinct_confirmed_days": len(confirmed_days),
        "false_positive_rate": round(false_positive_rate, 3),
        "confidence": round(validation_confidence, 3),
        "publication_readiness": publication_readiness,
    }


def _nilm_session_owned_by_assignment(
    session: Mapping[str, Any],
    *,
    assignment_id: str,
    assigned_session_ids: set[str],
) -> bool:
    session_id = str(session.get("session_id") or "").strip()
    owner = str(session.get("assignment_id") or "").strip()
    if owner:
        return owner == assignment_id
    return bool(session_id and session_id in assigned_session_ids)


def _nilm_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _nilm_aware(value)
    try:
        return _nilm_aware(datetime.fromisoformat(str(value)))
    except (TypeError, ValueError):
        return None


def _nilm_aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=ZoneInfo("UTC"))


def _nilm_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "UTC"))
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _nilm_local_day_key(time_zone: str | None) -> Callable[[datetime], str]:
    zone = _nilm_zone(time_zone or "UTC")
    return lambda value: value.astimezone(zone).date().isoformat()


def _nilm_number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _nilm_list(value: Any) -> tuple[Any, ...]:
    return tuple(value) if isinstance(value, list | tuple | set) else ()


@dataclass(frozen=True, slots=True)
class NilmEdge:
    """Aggregate mains power transition candidate."""

    timestamp: datetime
    delta_w: float
    delta_var: float | None = None
    delta_va: float | None = None
    delta_pf: float | None = None
    direction: str = "on"
    leg_a_delta_w: float | None = None
    leg_b_delta_w: float | None = None
    leg_balance_ratio: float | None = None
    dominant_leg: str | None = "unknown"
    split_phase_type: str = "unknown"
    origin: str = "aggregate"
    parent_edge_id: str | None = None
    explained_known_circuit_ids: tuple[str, ...] = ()
    transition_kind: str = "step"
    electrical_evidence_version: int = dataclass_field(default=0, compare=False)
    electrical_dimension_statuses: tuple[tuple[str, str], ...] = dataclass_field(
        default=(), compare=False
    )
    # Keep identity stable when an optional sensor is added or temporarily missing.
    refinement_deltas: tuple[tuple[str, float], ...] = dataclass_field(
        default=(), compare=False
    )


def _same_learning_pattern(
    left: Mapping[str, Any], right: Mapping[str, Any], policy: NilmClusteringPolicy
) -> bool:
    """Use the clustering limits for shared evidence, even at low wattage."""
    if left.get("feedback_fingerprint") == right.get("feedback_fingerprint"):
        return True
    if any(left.get(k) != right.get(k) for k in ("dominant_leg", "split_phase_type")):
        return False
    for _, attr, ratio, floor in _CLUSTER_FEATURES:
        key = attr if attr == "leg_balance_ratio" else f"median_{attr}"
        a, b = _nilm_number(left.get(key)), _nilm_number(right.get(key))
        if a is None or b is None:
            if attr == "delta_w":
                return False
            continue
        if attr == "delta_w" and (a > 0) != (b > 0):
            return False
        if _nilm_normalized_feature_distance(
            a, b, ratio=getattr(policy, ratio), floor=getattr(policy, floor)
        ) > policy.max_centroid_distance:
            return False
    return True


def retain_established_patterns(
    previous: Iterable[Mapping[str, Any]],
    current: Iterable[Mapping[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    """Carry forward distinct recurring states without evicting recent edges.

    Each size class has eight slots per direction. Never extend its lifetime
    because it was carried forward. Reviewed entries have their own lifecycle.
    """
    policy = NilmClusteringPolicy()
    present = list(current)
    retained: list[dict[str, Any]] = []
    slots = {(large, start): 8 for large in (False, True) for start in (False, True)}
    eligible = []
    for item in previous:
        stamp = _nilm_datetime(item.get("last_observed_at"))
        watts = _nilm_number(item.get("median_delta_w"))
        if (
            stamp is None
            or not timedelta(0) <= now - stamp <= timedelta(days=7)
            or watts is None
            or not isfinite(watts)
            or (_nilm_number(item.get("occurrence_count")) or 0) < 3
            or not item.get("feedback_fingerprint")
            or any(
                item.get(k)
                for k in (
                    "ignored",
                    "merged_into",
                    "user_label",
                    "review_state",
                    "assignment_id",
                    "migration_status",
                )
            )
        ):
            continue
        eligible.append((stamp, watts, item))
    for _, watts, item in sorted(eligible, key=lambda row: row[0], reverse=True):
        band = (abs(watts) >= 1000, watts > 0)
        if not slots[band]:
            continue
        key = str(item["feedback_fingerprint"])
        if any(_same_learning_pattern(row, item, policy) for row in present):
            continue
        direction = "on" if watts > 0 else "off"
        saved = dict(
            item,
            retained_pattern=True,
            signature_id=f"{direction}-retained-{sha256(key.encode()).hexdigest()[:16]}",
        )
        # Helper matches are time-local, not a persistent label.
        saved.pop("helper_candidates", None)
        retained.append(saved)
        present.append(saved)
        slots[band] -= 1
    return retained


# Minimum useful change in A, degrees or W. No extra dimensions participate
# in clustering, fingerprint identity, or the initial candidate filters.
_REFINEMENT_FLOORS = {
    prefix + metric: floor
    for prefix in ("", "a_", "b_")
    for metric, floor in (
        ("current", 0.15),
        ("phase_angle", 2.0),
        ("harmonic_active_power", 1.0),
    )
}


def _refinement_deltas(
    previous: CircuitSample, current: CircuitSample, window: timedelta | None
) -> tuple[tuple[str, float], ...]:
    """Compare only fresh observations of the same channel across the watt step."""

    def channels(sample: CircuitSample) -> dict[str, tuple[str, float, datetime]]:
        # Direct single-channel samples already carry normalized measurements.
        # Aggregated samples must use the per-source readings below.
        if not getattr(sample, "source_entity_ids", ()) and not getattr(
            sample, "refinement_readings", ()
        ):
            return {
                role.value: ("", value, _source_updated_at(sample, role))
                for role in (
                    SensorRole.CURRENT,
                    SensorRole.PHASE_ANGLE,
                    SensorRole.HARMONIC_ACTIVE_POWER,
                )
                if (value := getattr(sample, role.value, None)) is not None
                and isfinite(value)
            }
        readings = {}
        seen = set()
        for key, entity_id, value, stamp in getattr(sample, "refinement_readings", ()):
            if key in seen:
                # Multiple unlabelled sensors cannot be safely paired.
                readings.pop(key, None)
                continue
            seen.add(key)
            readings[key] = (entity_id, value, stamp)
        return readings

    after = channels(current)
    if not after:
        return ()
    before = channels(previous)

    def watt_times(sample: CircuitSample) -> dict[str, datetime]:
        times = {"": _source_updated_at(sample, SensorRole.REAL_POWER)}
        for role, left, right in getattr(sample, "dual_source_times", ()):
            if role is SensorRole.REAL_POWER:
                times.update(a=left, b=right)
                break
        return times

    previous_watts = watt_times(previous)
    current_watts = watt_times(current)
    result = []
    for key, (entity_id, value, stamp) in after.items():
        if key not in before:
            continue
        prior_id, prior, prior_stamp = before[key]
        if entity_id != prior_id or stamp <= prior_stamp:
            continue
        leg = key.partition("_")[0]
        status = _electrical_dimension_status(
            value,
            prior,
            stamp,
            prior_stamp,
            current_watts.get(leg, current_watts[""]),
            previous_watts.get(leg, previous_watts[""]),
            current.timestamp,
            previous.timestamp,
            window or timedelta(seconds=15),
        )
        if status != "measured":
            continue
        delta = value - prior
        if key.endswith("phase_angle"):
            delta = (delta + 180.0) % 360.0 - 180.0
        if isfinite(delta):
            result.append((key, round(delta, 3)))
    return tuple(sorted(result))


def nilm_stored_deltas(raw: Any) -> tuple[tuple[str, float], ...]:
    if not isinstance(raw, Mapping):
        return ()
    return tuple(
        sorted(
            (key, value)
            for key in _REFINEMENT_FLOORS
            if (value := _nilm_number(raw.get(key))) is not None and isfinite(value)
        )
    )


def _learn_refinement_profile(
    members: tuple[NilmEdge, ...],
) -> tuple[tuple[str, float, float], ...]:
    """Summarize recurring measurements once after the existing clusters settle."""
    observed = defaultdict(list)
    for edge in members:
        for key, value in edge.refinement_deltas:
            observed[key].append(value)
    result = []
    for key, values in observed.items():
        if len(values) < 3 or len(values) * 2 < len(members):
            continue
        center = median(values)
        spread = median(abs(value - center) for value in values)
        result.append((key, round(center, 3), round(spread, 3)))
    return tuple(sorted(result))


def nilm_refinement_profile(raw: Any) -> tuple[tuple[str, float, float], ...]:
    """Accept only known, finite stored channel medians and absolute deviations."""
    if not isinstance(raw, Mapping):
        return ()
    result = []
    for key in _REFINEMENT_FLOORS:
        pair = raw.get(key)
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            continue
        center, spread = map(_nilm_number, pair)
        if (
            center is not None
            and spread is not None
            and isfinite(center)
            and isfinite(spread)
            and spread >= 0
        ):
            result.append((key, center, spread))
    return tuple(result)


def refine_nilm_score(
    score: float,
    profile: tuple[tuple[str, float, float], ...],
    observed: tuple[tuple[str, float], ...],
    *,
    reward_agreement: bool = True,
) -> float:
    """Refine surviving candidates, leaving missing or noisy evidence neutral."""
    if not profile or not observed:
        return score
    readings = dict(observed)
    penalties = []
    agreement: set[str] = set()
    for key, center, spread in profile:
        if key not in readings or abs(center) < max(
            _REFINEMENT_FLOORS[key], 3 * spread
        ):
            continue
        error = readings[key] - center
        if key.endswith("phase_angle"):
            error = (error + 180.0) % 360.0 - 180.0
        tolerance = max(_REFINEMENT_FLOORS[key], 3 * spread, 0.25 * abs(center))
        penalties.append(min(1.0, max(0.0, abs(error) / tolerance - 1.0)))
        if abs(error) <= 0.5 * tolerance:
            agreement.add(key.removeprefix("a_").removeprefix("b_"))
    # Correlated current readings on two legs are only one vote. Never
    # outweigh a contradiction or promote a weak match by more than 0.05.
    if reward_agreement and len(agreement) >= 2 and not any(penalties):
        return score + min(0.05, 0.25 * (1.0 - score))
    # The maximum discount narrowly exceeds the runtime ambiguity margin (0.15).
    # It can break an otherwise exact tie but cannot rescue a rejected load.
    return (
        score * (1.0 - 0.16 * sum(penalties) / len(penalties)) if penalties else score
    )


class NilmComponentStatus(StrEnum):
    """Runtime state confidence for one reconciled component."""

    UNKNOWN = "unknown"
    OFF = "off"
    ON = "on"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class NilmTransitionPrototype:
    """Learned transition between two assignment power states."""

    assignment_id: str
    direction: str
    from_state_w: float
    to_state_w: float
    delta_w: float
    spread_w: float
    sample_count: int
    delta_var: float | None = None
    spread_var: float | None = None
    prototype_id: str = ""
    transition_kind: str = ""
    from_state_id: str = ""
    to_state_id: str = ""
    prototype_aliases: tuple[str, ...] = ()
    effective_support: float | None = None
    refinement_profile: tuple[tuple[str, float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class NilmAssignmentModel:
    """Bounded transition model for one NILM assignment."""

    assignment_id: str
    power_states_w: tuple[float, ...]
    transition_prototypes: tuple[NilmTransitionPrototype, ...]
    model_confidence: float
    lifecycle_state: str
    last_observed: datetime | None
    state_powers_by_id: Mapping[str, float] = dataclass_field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NilmScoreBreakdown:
    """Immutable components of one renormalized transition score."""

    total: float
    electrical_fit: float
    helper_score: float | None
    duration_state_score: float | None
    validation_score: float | None
    available_weight: float
    prototype_id: str = ""
    assignment_id: str = ""

    @property
    def electrical_contribution(self) -> float:
        """Return the renormalized electrical contribution to ``total``."""
        return 0.55 * self.electrical_fit / self.available_weight

    @property
    def helper_contribution(self) -> float | None:
        """Return the optional renormalized helper contribution."""
        return (
            0.25 * self.helper_score / self.available_weight
            if self.helper_score is not None
            else None
        )

    @property
    def duration_contribution(self) -> float | None:
        """Return the optional renormalized duration contribution."""
        return (
            0.10 * self.duration_state_score / self.available_weight
            if self.duration_state_score is not None
            else None
        )

    @property
    def validation_contribution(self) -> float | None:
        """Return the optional renormalized validation contribution."""
        return (
            0.10 * self.validation_score / self.available_weight
            if self.validation_score is not None
            else None
        )


@dataclass(frozen=True, slots=True)
class NilmReconciliationResult:
    """Pure result of matching one source edge to assignment transitions."""

    accepted: bool
    transitions: tuple[NilmTransitionPrototype, ...]
    residual_w: float
    tolerance_w: float
    compound: bool
    consistent: bool
    energy_allocation_allowed: bool
    reason: str
    accepted_score: float | None = None
    runner_up_score: float | None = None
    score_margin: float | None = None
    accepted_prototype_ids: tuple[str, ...] = ()
    score_breakdowns: tuple[NilmScoreBreakdown, ...] = ()
    component_breakdowns: tuple[NilmScoreBreakdown, ...] = ()
    unavailable_channels: tuple[str, ...] = ()


def nilm_transition_tolerance_w(prototype: NilmTransitionPrototype) -> float:
    """Return the learned real-power tolerance for a transition."""
    return max(15.0, 3.0 * prototype.spread_w, 0.20 * abs(prototype.delta_w))


def conservation_tolerance_w(source_power_w: float, noise_spread_w: float) -> float:
    """Return the permitted source/component conservation error."""
    return max(25.0, 3.0 * noise_spread_w, 0.10 * abs(source_power_w))


def duration_state_score_for_transition(
    prototype: NilmTransitionPrototype,
    assignment: Mapping[str, Any],
    runtime: Mapping[str, Any],
    timestamp: datetime,
) -> float | None:
    """Return soft run or supported active-state dwell evidence."""
    kind = prototype.transition_kind.strip().lower()
    if kind == "start":
        return None
    if kind in {"state_up", "state_down"}:
        if (
            not prototype.from_state_id
            or not prototype.to_state_id
            or prototype.from_state_id == "off"
            or prototype.to_state_id == "off"
            or prototype.from_state_id == prototype.to_state_id
            or not isfinite(prototype.from_state_w)
            or not isfinite(prototype.to_state_w)
            or (
                kind == "state_up"
                and not (
                    prototype.direction == "on"
                    and prototype.delta_w > 0
                    and prototype.to_state_w > prototype.from_state_w
                )
            )
            or (
                kind == "state_down"
                and not (
                    prototype.direction == "off"
                    and prototype.delta_w < 0
                    and prototype.to_state_w < prototype.from_state_w
                )
            )
        ):
            return None
        profiles = assignment.get("state_dwell_profiles")
        profile = (
            profiles.get(prototype.from_state_id)
            if isinstance(profiles, Mapping)
            else None
        )
        started_at = _nilm_datetime(runtime.get("state_since"))
    else:
        if kind and kind != "stop":
            return None
        if prototype.direction != "off" or prototype.delta_w >= 0:
            return None
        if (
            not isfinite(prototype.from_state_w)
            or prototype.from_state_w <= 0
            or not isfinite(prototype.to_state_w)
            or not isclose(prototype.to_state_w, 0.0, abs_tol=1e-6)
        ):
            return None
        if prototype.to_state_id and prototype.to_state_id != "off":
            return None
        if prototype.from_state_id == "off":
            return None
        run_profile = assignment.get("run_profile")
        profile = (
            run_profile.get("duration_s") if isinstance(run_profile, Mapping) else None
        )
        started_at = _nilm_runtime_started_at(runtime)
    if not isinstance(profile, Mapping) or started_at is None:
        return None
    support = _nilm_finite_number(profile.get("effective_support"))
    distinct_days = _nilm_finite_number(profile.get("distinct_days"))
    p10 = _nilm_positive_finite(profile.get("p10_seconds", profile.get("p10")))
    p90 = _nilm_positive_finite(profile.get("p90_seconds", profile.get("p90")))
    median_seconds = _nilm_positive_finite(
        profile.get("median_seconds", profile.get("median"))
    )
    if (
        support is None
        or support < NILM_DURATION_MIN_EFFECTIVE_SUPPORT
        or distinct_days is None
        or distinct_days < NILM_DURATION_MIN_DISTINCT_DAYS
        or p10 is None
        or p90 is None
        or median_seconds is None
        or not p10 <= median_seconds <= p90
        or p90 / p10 > NILM_DURATION_MAX_CENTRAL_RATIO
    ):
        return None

    observed_at = _nilm_datetime(timestamp)
    if observed_at is None:
        return None
    duration_seconds = (observed_at - started_at).total_seconds()
    if not isfinite(duration_seconds) or duration_seconds <= 0:
        return None
    if p10 <= duration_seconds <= p90:
        return 1.0

    median_log = _nilm_finite_number(profile.get("median_log_seconds"))
    mad_log = _nilm_finite_number(profile.get("mad_log_seconds"))
    center_log = median_log if median_log is not None else log(median_seconds)
    dispersion = max(mad_log or 0.0, 0.0)
    lower_log = log(p10)
    upper_log = log(p90)
    taper = max(
        3.0 * dispersion,
        center_log - lower_log,
        upper_log - center_log,
        NILM_DURATION_MIN_LOG_TAPER,
    )
    distance = (
        lower_log - log(duration_seconds)
        if duration_seconds < p10
        else log(duration_seconds) - upper_log
    )
    position = min(max(distance / taper, 0.0), 1.0)
    return _nilm_unit(1.0 - (3.0 * position**2 - 2.0 * position**3))


def build_nilm_validation_profile(
    assignment: Mapping[str, Any],
    *,
    session_outcomes: Iterable[Mapping[str, Any]] = (),
    held_out_replay: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build a deterministic, revision-matched validation reliability profile."""
    trusted = [
        item
        for record in (*tuple(session_outcomes), *tuple(held_out_replay))
        if (
            item := _nilm_trusted_validation_outcome(
                assignment, record, allow_ground_truth=False
            )
        )
        is not None
    ]

    schema = _nilm_finite_number(assignment.get("validation_schema_version"))
    method = str(assignment.get("validation_method") or "").strip().lower()
    if schema is not None and schema >= 2 and method == "one_to_one_iou":
        stored = assignment.get("validation_outcomes")
        if isinstance(stored, list | tuple):
            trusted.extend(
                item
                for record in stored
                if isinstance(record, Mapping)
                and (
                    item := _nilm_trusted_validation_outcome(
                        assignment, record, allow_ground_truth=True
                    )
                )
                is not None
            )

    deduplicated = _nilm_deduplicate_validation_outcomes(trusted)

    correct_count = sum(outcome for _, _, outcome, _ in deduplicated)
    wrong_count = len(deduplicated) - correct_count
    days = {day for _, _, _, day in deduplicated if day is not None}
    reliability = (correct_count + NILM_VALIDATION_PRIOR_CORRECT) / (
        len(deduplicated) + NILM_VALIDATION_PRIOR_CORRECT + NILM_VALIDATION_PRIOR_WRONG
    )
    eligible = (
        len(deduplicated) >= NILM_VALIDATION_MIN_OUTCOMES
        and len(days) >= NILM_VALIDATION_MIN_DISTINCT_DAYS
    )
    source_counts = {
        source: sum(item_source == source for _, item_source, _, _ in deduplicated)
        for source in sorted({item_source for _, item_source, _, _ in deduplicated})
    }
    return {
        "sample_count": len(deduplicated),
        "effective_support": float(len(deduplicated)),
        "distinct_days": len(days),
        "correct_count": correct_count,
        "wrong_count": wrong_count,
        "reliability": reliability,
        "runtime_eligible": eligible,
        "runtime_score": reliability if eligible else None,
        "source_counts": source_counts,
    }


def _nilm_trusted_validation_outcome(
    assignment: Mapping[str, Any],
    record: Mapping[str, Any],
    *,
    allow_ground_truth: bool,
) -> tuple[str, str, bool, str | None] | None:
    source = _nilm_validation_source(record)
    if source is None or (source == "ground_truth" and not allow_ground_truth):
        return None
    outcome_id = str(
        record.get("outcome_id")
        or record.get("replay_id")
        or (record.get("session_id") if source != "held_out_replay" else "")
        or record.get("validation_outcome_id")
        or ""
    ).strip()
    if not outcome_id:
        return None
    outcome = str(record.get("outcome") or record.get("result") or "").strip().lower()
    if outcome not in {"correct", "wrong"}:
        return None
    if source == "held_out_replay" and not _nilm_valid_held_out_replay(
        assignment, record
    ):
        return None
    if not _nilm_validation_revision_matches(assignment, record):
        return None
    timestamp = _nilm_datetime(record.get("timestamp") or record.get("created_at"))
    day = timestamp.date().isoformat() if timestamp else None
    return outcome_id, source, outcome == "correct", day


def _nilm_valid_held_out_replay(
    assignment: Mapping[str, Any], record: Mapping[str, Any]
) -> bool:
    """Return whether replay provenance names one bounded prediction window."""
    expected_revision = _model_nonnegative_int(assignment.get("model_revision"))
    recorded_revision = _nilm_finite_number(
        record.get("model_revision", record.get("prediction_model_revision"))
    )
    if (
        expected_revision <= 0
        or recorded_revision is None
        or recorded_revision <= 0
        or not recorded_revision.is_integer()
        or int(recorded_revision) != expected_revision
    ):
        return False
    window_id = str(
        record.get("test_window_id")
        or record.get("replay_window_id")
        or record.get("window_id")
        or ""
    ).strip()
    window_start = _nilm_datetime(
        record.get("test_window_start")
        or record.get("replay_window_start")
        or record.get("window_start")
    )
    window_end = _nilm_datetime(
        record.get("test_window_end")
        or record.get("replay_window_end")
        or record.get("window_end")
    )
    observed_at = _nilm_datetime(record.get("timestamp") or record.get("created_at"))
    return bool(
        window_id
        and window_start is not None
        and window_end is not None
        and observed_at is not None
        and window_start <= observed_at <= window_end
        and timedelta(0)
        < window_end - window_start
        <= NILM_VALIDATION_MAX_REPLAY_WINDOW
    )


def _nilm_validation_source(record: Mapping[str, Any]) -> str | None:
    source = (
        str(
            record.get("source")
            or record.get("validation_source")
            or record.get("outcome_source")
            or record.get("source_type")
            or ""
        )
        .strip()
        .lower()
    )
    if source in {"feedback", "explicit_feedback", "session_feedback", "user_feedback"}:
        return "feedback"
    if source in {"held_out_replay", "heldout_replay", "held-out-replay"}:
        return "held_out_replay"
    if source in {"ground_truth", "assignment_ground_truth"}:
        return "ground_truth"
    return None


def _nilm_deduplicate_validation_outcomes(
    records: Iterable[tuple[str, str, bool, str | None]],
) -> list[tuple[str, str, bool, str | None]]:
    by_id: dict[str, list[tuple[str, str, bool, str | None]]] = defaultdict(list)
    for record in records:
        by_id[record[0]].append(record)
    deduplicated: list[tuple[str, str, bool, str | None]] = []
    source_order = {"feedback": 0, "held_out_replay": 1, "ground_truth": 2}
    for outcome_id in sorted(by_id):
        duplicates = by_id[outcome_id]
        outcomes = {item[2] for item in duplicates}
        if len(outcomes) != 1:
            continue
        source = min(
            (item[1] for item in duplicates),
            key=lambda item: (source_order[item], item),
        )
        days = sorted(item[3] for item in duplicates if item[3] is not None)
        deduplicated.append(
            (outcome_id, source, outcomes.pop(), days[0] if days else None)
        )
    return deduplicated


def _nilm_validation_revision_matches(
    assignment: Mapping[str, Any], record: Mapping[str, Any]
) -> bool:
    expected_revision = _model_nonnegative_int(assignment.get("model_revision"))
    recorded_revision = _nilm_finite_number(
        record.get("model_revision", record.get("prediction_model_revision"))
    )
    expected_fingerprint = str(assignment.get("model_fingerprint") or "").strip()
    recorded_fingerprint = str(
        record.get("model_fingerprint")
        or record.get("prediction_model_fingerprint")
        or ""
    ).strip()
    matches: list[bool] = []
    if recorded_revision is not None and expected_revision > 0:
        matches.append(recorded_revision == expected_revision)
    if recorded_fingerprint and expected_fingerprint:
        matches.append(recorded_fingerprint == expected_fingerprint)
    return bool(matches) and all(matches)


def _nilm_runtime_started_at(runtime: Mapping[str, Any]) -> datetime | None:
    for key in (
        "session_started_at",
        "current_session_started_at",
        "started_at",
        "start",
    ):
        if (value := _nilm_datetime(runtime.get(key))) is not None:
            return value
    current_session = runtime.get("current_session")
    return (
        _nilm_runtime_started_at(current_session)
        if isinstance(current_session, Mapping)
        else None
    )


def _nilm_finite_number(value: Any) -> float | None:
    number = _nilm_number(value)
    return number if number is not None and isfinite(number) else None


def _nilm_positive_finite(value: Any) -> float | None:
    number = _nilm_finite_number(value)
    return number if number is not None and number > 0 else None


def score_nilm_transition(
    edge: NilmEdge,
    prototype: NilmTransitionPrototype,
    *,
    helper_score: float | None,
    duration_state_score: float | None,
    validation_score: float | None,
    optional_electrical_fit: float | None = None,
) -> float:
    """Score a transition, omitting and renormalizing unavailable evidence."""
    return score_nilm_transition_breakdown(
        edge,
        prototype,
        helper_score=helper_score,
        duration_state_score=duration_state_score,
        validation_score=validation_score,
        optional_electrical_fit=optional_electrical_fit,
    ).total


def score_nilm_transition_breakdown(
    edge: NilmEdge,
    prototype: NilmTransitionPrototype,
    *,
    helper_score: float | None,
    duration_state_score: float | None,
    validation_score: float | None,
    optional_electrical_fit: float | None = None,
) -> NilmScoreBreakdown:
    """Return the immutable components of a transition score."""
    tolerance = nilm_transition_tolerance_w(prototype)
    real_fit = max(0.0, 1.0 - abs(edge.delta_w - prototype.delta_w) / tolerance)
    electrical_fit = real_fit
    if optional_electrical_fit is not None and isfinite(optional_electrical_fit):
        electrical_fit = 0.70 * real_fit + 0.30 * _nilm_unit(optional_electrical_fit)
    helper = _nilm_optional_unit(helper_score)
    duration = _nilm_optional_unit(duration_state_score)
    validation = _nilm_optional_unit(validation_score)
    terms = [(0.55, electrical_fit)] + [
        (weight, value)
        for weight, value in (
            (0.25, helper),
            (0.10, duration),
            (0.10, validation),
        )
        if value is not None
    ]
    available_weight = sum(weight for weight, _ in terms)
    total = sum(weight * value for weight, value in terms) / available_weight
    if prototype.refinement_profile and edge.refinement_deltas:
        # Attribute the adjustment only to the electrical term, keeping
        # both the breakdown and the total in their original ranges.
        refined = refine_nilm_score(
            total,
            prototype.refinement_profile,
            edge.refinement_deltas,
            reward_agreement=total >= 0.70,
        )
        adjusted = _nilm_unit(
            electrical_fit + (refined - total) * available_weight / 0.55
        )
        total += (adjusted - electrical_fit) * 0.55 / available_weight
        electrical_fit = adjusted
    return NilmScoreBreakdown(
        total=total,
        electrical_fit=electrical_fit,
        helper_score=helper,
        duration_state_score=duration,
        validation_score=validation,
        available_weight=available_weight,
        prototype_id=prototype.prototype_id or prototype.assignment_id,
        assignment_id=prototype.assignment_id,
    )


def reconcile_nilm_edge(
    edge: NilmEdge,
    models: Iterable[NilmAssignmentModel],
    current_states_w: Mapping[str, float | None],
    helper_scores: Mapping[str, float | None],
    duration_state_scores: Mapping[str, float | None],
    validation_scores: Mapping[str, float | None],
    *,
    current_state_ids: Mapping[str, str | None] | None = None,
    helper_conflict: bool = False,
) -> NilmReconciliationResult:
    """Match one edge to a bounded set of legal assignment transitions."""
    models = tuple(models)
    legal = [
        (model, prototype)
        for model in models
        for prototype in model.transition_prototypes
        if _nilm_transition_legal(model, prototype, current_states_w, current_state_ids)
    ]
    if helper_conflict:
        return _nilm_reconciliation(edge, (), reason="helper_conflict")

    singles = sorted(
        [
            (
                _nilm_candidate_breakdown(
                    edge,
                    prototype,
                    helper_scores,
                    duration_state_scores,
                    validation_scores,
                ),
                prototype,
            )
            for _, prototype in legal
            if abs(edge.delta_w - prototype.delta_w)
            <= nilm_transition_tolerance_w(prototype)
        ],
        key=lambda item: (-item[0].total, _nilm_transition_choice_key(edge, item[1])),
    )
    if singles and singles[0][0].total >= 0.70:
        if len(singles) == 1 or singles[0][0].total - singles[1][0].total >= 0.15:
            return _nilm_reconciliation(
                edge,
                (singles[0][1],),
                reason="single",
                accepted_breakdown=singles[0][0],
                runner_up_score=singles[1][0].total if len(singles) > 1 else None,
                score_breakdowns=tuple(item[0] for item in singles),
            )
        single_reason = "ambiguous"
    else:
        single_reason = "below_threshold"

    models_by_assignment_id = {model.assignment_id: model for model in models}
    per_assignment: dict[str, NilmTransitionPrototype] = {}
    for model, prototype in legal:
        if (
            model.lifecycle_state.strip().lower() != "retired"
            and prototype.sample_count >= 3
            and (
                prototype.effective_support
                if prototype.effective_support is not None
                else prototype.sample_count
            )
            >= 3.0
            and model.model_confidence >= 0.70
        ):
            previous = per_assignment.get(model.assignment_id)
            if previous is None or _nilm_transition_choice_key(
                edge, prototype
            ) < _nilm_transition_choice_key(edge, previous):
                per_assignment[model.assignment_id] = prototype
    best_single_residual = min(
        (abs(edge.delta_w - prototype.delta_w) for _, prototype in legal),
        default=abs(edge.delta_w),
    )
    compounds: list[
        tuple[
            NilmScoreBreakdown,
            tuple[NilmTransitionPrototype, ...],
            tuple[NilmScoreBreakdown, ...],
        ]
    ] = []
    ordered_transitions = tuple(
        prototype
        for assignment_id, prototype in sorted(
            per_assignment.items(),
            key=lambda item: (
                abs(edge.delta_w - item[1].delta_w),
                -_nilm_aware(
                    models_by_assignment_id[item[0]].last_observed
                ).timestamp()
                if models_by_assignment_id[item[0]].last_observed is not None
                else float("inf"),
                item[0],
            ),
        )[:_NILM_COMPOUND_CANDIDATE_MAX_ITEMS]
    )
    # ponytail: ten edge-relevant candidates and four simultaneous transitions
    # bound combinatorial work; already-active components remain unlimited.
    for size in range(2, min(4, len(ordered_transitions)) + 1):
        sized_compounds: list[
            tuple[
                NilmScoreBreakdown,
                tuple[NilmTransitionPrototype, ...],
                tuple[NilmScoreBreakdown, ...],
            ]
        ] = []
        for group in combinations(ordered_transitions, size):
            combined = _nilm_combined_transition(group)
            residual = abs(edge.delta_w - combined.delta_w)
            if residual > nilm_transition_tolerance_w(combined):
                continue
            improvement = (
                1.0
                if best_single_residual == 0.0 and residual == 0.0
                else (best_single_residual - residual) / best_single_residual
                if best_single_residual
                else 0.0
            )
            duration_score = _nilm_mean_available(
                duration_state_scores, group, prototype_level=True
            )
            validation_score = _nilm_mean_available(
                validation_scores, group, prototype_level=True
            )
            breakdown = score_nilm_transition_breakdown(
                edge,
                combined,
                helper_score=_nilm_mean_available(helper_scores, group),
                duration_state_score=duration_score,
                validation_score=validation_score,
                optional_electrical_fit=_nilm_reactive_fit(edge, combined),
            )
            if breakdown.total >= 0.75 and improvement >= 0.30:
                component_breakdowns = tuple(
                    _nilm_component_breakdown(
                        prototype,
                        helper_scores.get(prototype.assignment_id),
                        _nilm_score_lookup(duration_state_scores, prototype),
                        _nilm_score_lookup(validation_scores, prototype),
                    )
                    for prototype in group
                )
                sized_compounds.append((breakdown, group, component_breakdowns))
        if sized_compounds:
            compounds = sized_compounds
            break
    compounds.sort(
        key=lambda item: (
            -item[0].total,
            tuple(_nilm_prototype_score_id(prototype) for prototype in item[1]),
        )
    )
    if compounds and (
        len(compounds) == 1 or compounds[0][0].total - compounds[1][0].total >= 0.15
    ):
        return _nilm_reconciliation(
            edge,
            compounds[0][1],
            reason="compound",
            accepted_breakdown=compounds[0][0],
            runner_up_score=compounds[1][0].total if len(compounds) > 1 else None,
            score_breakdowns=tuple(item[0] for item in compounds),
            component_breakdowns=compounds[0][2],
        )
    return _nilm_reconciliation(
        edge,
        (),
        reason=(
            "ambiguous" if compounds or single_reason == "ambiguous" else single_reason
        ),
        score_breakdowns=tuple(item[0] for item in singles),
    )


def _nilm_unit(value: float) -> float:
    return min(max(float(value), 0.0), 1.0)


def _nilm_optional_unit(value: float | None) -> float | None:
    return _nilm_unit(value) if value is not None and isfinite(value) else None


def _nilm_transition_legal(
    model: NilmAssignmentModel,
    prototype: NilmTransitionPrototype,
    current_states_w: Mapping[str, float | None],
    current_state_ids: Mapping[str, str | None] | None = None,
) -> bool:
    lifecycle = model.lifecycle_state.strip().lower()
    if lifecycle in {"hidden", "ignored", "rejected", "converted"}:
        return False
    current = current_states_w.get(model.assignment_id)
    if current is None or not isfinite(current):
        return False
    if current_state_ids is not None:
        expected_id = prototype.from_state_id
        current_id = str(current_state_ids.get(model.assignment_id) or "").strip()
        if not expected_id or current_id != expected_id:
            return False
    if model.state_powers_by_id:
        for state_id, expected_power in (
            (prototype.from_state_id, prototype.from_state_w),
            (prototype.to_state_id, prototype.to_state_w),
        ):
            state_power = model.state_powers_by_id.get(state_id)
            if state_power is None or not isclose(
                state_power, expected_power, abs_tol=1e-6
            ):
                return False
    if lifecycle == "retired" and prototype.to_state_id != "off":
        return False
    if prototype.direction != ("on" if prototype.delta_w > 0 else "off"):
        return False
    if not all(
        any(abs(state - expected) <= 1e-6 for state in model.power_states_w)
        for expected in (prototype.from_state_w, prototype.to_state_w)
    ):
        return False
    return abs(current - prototype.from_state_w) <= 1e-6


def _nilm_transition_choice_key(
    edge: NilmEdge, prototype: NilmTransitionPrototype
) -> tuple[float, str, float, float, float, float, int, str, str]:
    return (
        abs(edge.delta_w - prototype.delta_w),
        prototype.direction,
        prototype.from_state_w,
        prototype.to_state_w,
        prototype.delta_w,
        prototype.spread_w,
        prototype.sample_count,
        prototype.assignment_id,
        prototype.prototype_id,
    )


def _nilm_candidate_score(
    edge: NilmEdge,
    prototype: NilmTransitionPrototype,
    helpers: Mapping[str, float | None],
    durations: Mapping[str, float | None],
    validations: Mapping[str, float | None],
) -> float:
    return _nilm_candidate_breakdown(
        edge, prototype, helpers, durations, validations
    ).total


def _nilm_candidate_breakdown(
    edge: NilmEdge,
    prototype: NilmTransitionPrototype,
    helpers: Mapping[str, float | None],
    durations: Mapping[str, float | None],
    validations: Mapping[str, float | None],
) -> NilmScoreBreakdown:
    return score_nilm_transition_breakdown(
        edge,
        prototype,
        helper_score=helpers.get(prototype.assignment_id),
        duration_state_score=_nilm_score_lookup(durations, prototype),
        validation_score=_nilm_score_lookup(validations, prototype),
        optional_electrical_fit=_nilm_reactive_fit(edge, prototype),
    )


def _nilm_score_lookup(
    scores: Mapping[str, float | None], prototype: NilmTransitionPrototype
) -> float | None:
    if prototype.prototype_id and prototype.prototype_id in scores:
        return scores[prototype.prototype_id]
    for alias in prototype.prototype_aliases:
        if alias in scores:
            return scores[alias]
    return scores.get(prototype.assignment_id)


def _nilm_prototype_score_id(prototype: NilmTransitionPrototype) -> str:
    return prototype.prototype_id or prototype.assignment_id


def _nilm_component_breakdown(
    prototype: NilmTransitionPrototype,
    helper_score: float | None,
    duration_state_score: float | None,
    validation_score: float | None,
) -> NilmScoreBreakdown:
    component_edge = NilmEdge(
        timestamp=datetime.min.replace(tzinfo=UTC),
        delta_w=prototype.delta_w,
        delta_var=prototype.delta_var,
        direction=prototype.direction,
    )
    return score_nilm_transition_breakdown(
        component_edge,
        prototype,
        helper_score=helper_score,
        duration_state_score=duration_state_score,
        validation_score=validation_score,
        optional_electrical_fit=(1.0 if prototype.delta_var is not None else None),
    )


def _nilm_reactive_fit(
    edge: NilmEdge,
    prototype: NilmTransitionPrototype,
) -> float | None:
    if edge.delta_var is None or prototype.delta_var is None:
        return None
    tolerance = max(
        25.0,
        3.0 * (prototype.spread_var or 0.0),
        0.40 * abs(prototype.delta_var),
    )
    return max(0.0, 1.0 - abs(edge.delta_var - prototype.delta_var) / tolerance)


def _nilm_combined_transition(
    transitions: Iterable[NilmTransitionPrototype],
) -> NilmTransitionPrototype:
    transitions = tuple(transitions)
    return NilmTransitionPrototype(
        assignment_id="+".join(item.assignment_id for item in transitions),
        direction="on" if sum(item.delta_w for item in transitions) > 0 else "off",
        from_state_w=sum(item.from_state_w for item in transitions),
        to_state_w=sum(item.to_state_w for item in transitions),
        delta_w=sum(item.delta_w for item in transitions),
        spread_w=sum(item.spread_w for item in transitions),
        sample_count=min(item.sample_count for item in transitions),
        delta_var=(
            sum(item.delta_var for item in transitions if item.delta_var is not None)
            if all(item.delta_var is not None for item in transitions)
            else None
        ),
        spread_var=(
            sum(item.spread_var or 0.0 for item in transitions)
            if all(item.spread_var is not None for item in transitions)
            else None
        ),
    )


def _nilm_mean_available(
    scores: Mapping[str, float | None],
    transitions: Iterable[NilmTransitionPrototype],
    *,
    prototype_level: bool = False,
) -> float | None:
    values = [
        value
        for item in transitions
        if (
            value := (
                _nilm_score_lookup(scores, item)
                if prototype_level
                else scores.get(item.assignment_id)
            )
        )
        is not None
        and isfinite(value)
    ]
    return sum(values) / len(values) if values else None


def _nilm_reconciliation(
    edge: NilmEdge,
    transitions: tuple[NilmTransitionPrototype, ...],
    *,
    reason: str,
    accepted_breakdown: NilmScoreBreakdown | None = None,
    runner_up_score: float | None = None,
    score_breakdowns: tuple[NilmScoreBreakdown, ...] = (),
    component_breakdowns: tuple[NilmScoreBreakdown, ...] = (),
) -> NilmReconciliationResult:
    residual = edge.delta_w - sum(item.delta_w for item in transitions)
    tolerance = (
        nilm_transition_tolerance_w(
            transitions[0]
            if len(transitions) == 1
            else _nilm_combined_transition(transitions)
        )
        if transitions
        else conservation_tolerance_w(edge.delta_w, 0.0)
    )
    accepted = bool(transitions)
    consistent = abs(residual) <= tolerance
    if accepted and not consistent:
        reason = "conservation_conflict"
        accepted = False
        accepted_breakdown = None
        component_breakdowns = ()
    accepted_score = (
        accepted_breakdown.total if accepted_breakdown is not None else None
    )
    return NilmReconciliationResult(
        accepted=accepted,
        transitions=transitions if accepted else (),
        residual_w=residual,
        tolerance_w=tolerance,
        compound=len(transitions) > 1 and accepted,
        consistent=consistent,
        energy_allocation_allowed=accepted and consistent,
        reason=reason,
        accepted_score=accepted_score,
        runner_up_score=runner_up_score,
        score_margin=(
            accepted_score - runner_up_score
            if accepted_score is not None and runner_up_score is not None
            else None
        ),
        accepted_prototype_ids=(
            tuple(_nilm_prototype_score_id(item) for item in transitions)
            if accepted
            else ()
        ),
        score_breakdowns=score_breakdowns[:_NILM_MAX_SCORE_BREAKDOWNS],
        component_breakdowns=component_breakdowns[:4],
        unavailable_channels=(
            tuple(
                name
                for name, value in (
                    ("helper", accepted_breakdown.helper_score),
                    ("duration", accepted_breakdown.duration_state_score),
                    ("validation", accepted_breakdown.validation_score),
                )
                if value is None
            )
            if accepted_breakdown is not None
            else ()
        ),
    )


class NilmHelperRelationship(StrEnum):
    """How a circuit's events may support a NILM load."""

    CORROBORATES = "corroborates"
    DIRECT_COMPONENT = "direct_component"


@dataclass(frozen=True, slots=True)
class NilmHelperCandidate:
    """Bounded evidence that a circuit tracks NILM transitions."""

    helper_circuit_id: str
    matched_on_count: int
    matched_off_count: int
    unmatched_source_count: int
    unmatched_helper_count: int
    source_event_count: int
    helper_event_count: int
    source_coverage: float
    start_coverage: float
    stop_coverage: float
    helper_precision: float
    start_lag_seconds: float | None
    stop_lag_seconds: float | None
    start_lag_mad_seconds: float | None
    stop_lag_mad_seconds: float | None
    confidence: float
    last_observed: datetime | None


def score_nilm_helper_candidate(
    source_coverage: float,
    helper_precision: float,
    lag_mad_seconds: float,
) -> float:
    """Score helper evidence from coverage, precision, and timing stability."""
    stability = 1.0 - min(max(float(lag_mad_seconds), 0.0) / 120.0, 1.0)
    return (0.45 * source_coverage) + (0.35 * helper_precision) + (0.20 * stability)


def discover_nilm_helper_candidates(
    source_edges: Iterable[NilmEdge],
    helper_events_by_circuit: Mapping[str, Iterable[CircuitEvent]],
    *,
    max_lag: timedelta = timedelta(minutes=10),
) -> tuple[NilmHelperCandidate, ...]:
    """Return the eight strongest same-direction circuit-event matches."""
    source_edges = tuple(source_edges)
    source_by_type = {
        EventType.START: tuple(edge for edge in source_edges if edge.direction == "on"),
        EventType.STOP: tuple(edge for edge in source_edges if edge.direction == "off"),
    }
    source_event_count = sum(len(edges) for edges in source_by_type.values())
    candidates: list[NilmHelperCandidate] = []
    for circuit_id, iterable in helper_events_by_circuit.items():
        helper_events = tuple(
            event
            for event in iterable
            if event.event_type in {EventType.START, EventType.STOP}
        )
        matched_by_type = {
            event_type: _pair_nilm_helper_events(
                source_by_type[event_type],
                tuple(
                    event for event in helper_events if event.event_type == event_type
                ),
                max_lag=max_lag,
            )
            for event_type in (EventType.START, EventType.STOP)
        }
        matched_on = matched_by_type[EventType.START]
        matched_off = matched_by_type[EventType.STOP]
        matched_count = len(matched_on) + len(matched_off)
        helper_event_count = len(helper_events)
        start_lags = [lag for _, _, lag in matched_on]
        stop_lags = [lag for _, _, lag in matched_off]
        start_lag = _median_or_none(start_lags)
        stop_lag = _median_or_none(stop_lags)
        start_mad = _lag_mad(start_lags, start_lag)
        stop_mad = _lag_mad(stop_lags, stop_lag)
        source_coverage = (
            matched_count / source_event_count if source_event_count else 0.0
        )
        helper_precision = (
            matched_count / helper_event_count if helper_event_count else 0.0
        )
        sufficient_matches = len(matched_on) >= 3 and len(matched_off) >= 3
        lag_mad = _median_or_none(
            value for value in (start_mad, stop_mad) if value is not None
        )
        confidence = (
            score_nilm_helper_candidate(
                source_coverage, helper_precision, lag_mad or 0.0
            )
            if sufficient_matches
            else 0.0
        )
        observed = [
            timestamp
            for edge, event, _ in (*matched_on, *matched_off)
            for timestamp in (edge.timestamp, event.timestamp)
        ]
        candidates.append(
            NilmHelperCandidate(
                helper_circuit_id=str(circuit_id),
                matched_on_count=len(matched_on),
                matched_off_count=len(matched_off),
                unmatched_source_count=source_event_count - matched_count,
                unmatched_helper_count=helper_event_count - matched_count,
                source_event_count=source_event_count,
                helper_event_count=helper_event_count,
                source_coverage=source_coverage,
                start_coverage=(
                    len(matched_on) / len(source_by_type[EventType.START])
                    if source_by_type[EventType.START]
                    else 0.0
                ),
                stop_coverage=(
                    len(matched_off) / len(source_by_type[EventType.STOP])
                    if source_by_type[EventType.STOP]
                    else 0.0
                ),
                helper_precision=helper_precision,
                start_lag_seconds=start_lag,
                stop_lag_seconds=stop_lag,
                start_lag_mad_seconds=start_mad,
                stop_lag_mad_seconds=stop_mad,
                confidence=confidence,
                last_observed=max(observed) if observed else None,
            )
        )
    return tuple(
        sorted(
            candidates,
            key=lambda candidate: (
                -candidate.confidence,
                -(
                    candidate.last_observed or datetime.min.replace(tzinfo=UTC)
                ).timestamp(),
                candidate.helper_circuit_id,
            ),
        )[:8]
    )


def nilm_helper_candidate_to_dict(candidate: NilmHelperCandidate) -> dict[str, Any]:
    """Return compact helper evidence with an explicit suggestion gate."""
    return {
        field: getattr(candidate, field) for field in candidate.__dataclass_fields__
    } | {
        "last_observed": (
            candidate.last_observed.isoformat() if candidate.last_observed else None
        ),
        "suggested": (
            candidate.matched_on_count >= 3
            and candidate.matched_off_count >= 3
            and candidate.confidence >= 0.75
        ),
    }


def _pair_nilm_helper_events(
    edges: tuple[NilmEdge, ...],
    events: tuple[CircuitEvent, ...],
    *,
    max_lag: timedelta,
) -> tuple[tuple[NilmEdge, CircuitEvent, float], ...]:
    candidates = sorted(
        (
            (
                abs((event.timestamp - edge.timestamp).total_seconds()),
                edge_index,
                event_index,
            )
            for edge_index, edge in enumerate(edges)
            for event_index, event in enumerate(events)
            if abs(event.timestamp - edge.timestamp) <= max_lag
        ),
    )
    used_edges: set[int] = set()
    used_events: set[int] = set()
    matches: list[tuple[NilmEdge, CircuitEvent, float]] = []
    for _, edge_index, event_index in candidates:
        if edge_index in used_edges or event_index in used_events:
            continue
        edge, event = edges[edge_index], events[event_index]
        matches.append(
            (edge, event, (event.timestamp - edge.timestamp).total_seconds())
        )
        used_edges.add(edge_index)
        used_events.add(event_index)
    return tuple(matches)


def _median_or_none(values: Iterable[float]) -> float | None:
    values = tuple(values)
    return float(median(values)) if values else None


def _lag_mad(values: Iterable[float], center: float | None) -> float | None:
    values = tuple(values)
    if not values or center is None:
        return None
    return float(median(abs(value - center) for value in values))


@dataclass(frozen=True, slots=True)
class KnownLoadTopology:
    """Configured topology expected for one known-load circuit."""

    expected_split_phase_types: tuple[str, ...] = ()
    configured_leg: str | None = None


KNOWN_LOAD_MAGNITUDE_WEIGHT = 0.65
KNOWN_LOAD_TIME_WEIGHT = 0.20
KNOWN_LOAD_TOPOLOGY_WEIGHT = 0.15
KNOWN_LOAD_ASSIGNMENT_AMBIGUITY_MARGIN = 0.05
KNOWN_LOAD_EXACT_ASSIGNMENT_MAX_BITMASK_NODES = 12
KNOWN_LOAD_GLOBAL_ASSIGNMENT_MAX_NODES = 32
NILM_KNOWN_LOAD_ATTRIBUTION_PROVENANCE_VERSION = 1
NILM_KNOWN_LOAD_ATTRIBUTION_MAX_REJECTED_CANDIDATES = 4
NILM_SESSION_GLOBAL_MATCHING_MAX_NODES = 64
NILM_SESSION_CANDIDATE_EDGE_MAX_ITEMS = 64
NILM_SESSION_CANDIDATE_PAIR_MAX_ITEMS = 512
NILM_SESSION_TRACE_PAIR_MAX_ITEMS = 64
NILM_ELECTRICAL_EVIDENCE_VERSION = 1
NILM_VAR_CONVENTION = "signed_var_v1"
NILM_LEG_W_CONVENTION = "signed_real_power_w_v1"

if not isclose(
    KNOWN_LOAD_MAGNITUDE_WEIGHT + KNOWN_LOAD_TIME_WEIGHT + KNOWN_LOAD_TOPOLOGY_WEIGHT,
    1.0,
):
    raise RuntimeError("Known-load candidate weights must sum to 1.0.")


@dataclass(frozen=True, slots=True)
class KnownLoadCandidateScore:
    """Weighted evidence for one aggregate-edge/known-event candidate."""

    total: float
    magnitude: float
    time: float
    topology: float
    time_offset_seconds: float
    topology_status: str


@dataclass(frozen=True, slots=True)
class KnownEventPowerEstimate:
    """Power estimate derived from a known circuit transition event."""

    magnitude_w: float
    signed_delta_w: float | None
    source: str
    transition_spread_w: float | None = None
    transition_timestamp: datetime | None = None
    transition_timing_uncertainty_s: float | None = None


@dataclass(frozen=True, slots=True)
class KnownLoadMatch:
    """NILM edge attributed to an already-known circuit event."""

    edge: NilmEdge
    known_circuit_id: str
    confidence: float
    known_power_w: float = 0.0
    event_type: EventType | None = None
    event_timestamp: datetime | None = None
    power_source: str | None = None
    time_distance_seconds: float | None = None
    magnitude_ratio: float | None = None
    topology_compatible: bool | None = None
    topology_score: float | None = None
    explained_delta_w: float = 0.0
    residual_delta_w: float = 0.0
    residual_edge: NilmEdge | None = None
    selection_method: str = "greedy"
    time_offset_seconds: float | None = None
    magnitude_score: float | None = None
    time_score: float | None = None
    topology_status: str | None = None
    known_power_source: str | None = None
    known_transition_delta_w: float | None = None
    known_transition_spread_w: float | None = None
    transition_timing_uncertainty_s: float | None = None
    power_match_confidence: float | None = None
    selection_status: str | None = None
    known_circuit_ids: tuple[str, ...] = ()
    time_offsets_seconds: tuple[float, ...] = ()
    topology_statuses: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class NilmMaskResult:
    """Known-load masking output."""

    matched_edges: tuple[KnownLoadMatch, ...]
    unmatched_edges: tuple[NilmEdge, ...]
    residual_edges: tuple[NilmEdge, ...] = ()
    ambiguous_edge_count: int = 0
    rejected_topology_candidates: tuple[KnownLoadMatch, ...] = ()
    ambiguous_edge_ids: tuple[str, ...] = ()

    @property
    def topology_rejections(self) -> tuple[KnownLoadMatch, ...]:
        """Compatibility alias for bounded topology-rejection diagnostics."""
        return self.rejected_topology_candidates


@dataclass(frozen=True, slots=True)
class NilmKnownLoadAttributionRecord:
    """Bounded, persistent provenance for one evaluated aggregate transition."""

    attribution_id: str
    timestamp: datetime
    aggregate_edge_id: str
    aggregate_delta_w: float
    explained_delta_w: float
    residual_delta_w: float
    known_circuit_ids: tuple[str, ...]
    selection_method: str
    compound: bool
    magnitude_score: float | None
    time_score: float | None
    topology_score: float | None
    total_score: float | None
    time_offsets_s: tuple[float, ...]
    topology_statuses: tuple[str, ...]
    residual_edge_id: str | None
    ambiguity_status: str
    rejected_candidate_summaries: tuple[Mapping[str, Any], ...]
    provenance_version: int
    electrical_dimension_statuses: tuple[tuple[str, str], ...] = ()


def known_load_topology_for_config(config: CircuitConfig) -> KnownLoadTopology:
    """Return NILM topology expectations derived from circuit configuration."""
    if config.mode is CircuitMode.SINGLE_PHASE:
        expected_types = ("single_leg_a", "single_leg_b")
    elif config.mode is CircuitMode.DUAL_PHASE:
        expected_types = ("balanced_240v",)
    else:
        expected_types = ()
    configured_legs = {
        normalized
        for sensor in config.sensors
        if (normalized := _normalize_known_load_leg(sensor.leg)) is not None
    }
    configured_leg = (
        next(iter(configured_legs))
        if config.mode is CircuitMode.SINGLE_PHASE and len(configured_legs) == 1
        else None
    )
    return KnownLoadTopology(expected_types, configured_leg)


def evaluate_known_load_topology(
    edge: NilmEdge,
    topology: KnownLoadTopology,
) -> str:
    """Evaluate one observed NILM edge against a known-load topology."""
    if not topology.expected_split_phase_types:
        return "not_evaluated"
    observed_type = str(edge.split_phase_type or "unknown")
    if observed_type in {"unknown", "missing_leg_data"}:
        return "unknown_topology"
    if observed_type not in topology.expected_split_phase_types:
        return "topology_mismatch"
    observed_leg = observed_known_load_leg(edge)
    if (
        topology.configured_leg is not None
        and observed_leg is not None
        and topology.configured_leg != observed_leg
    ):
        return "leg_mismatch"
    return "consistent"


def observed_known_load_leg(edge: NilmEdge) -> str | None:
    """Return the single-phase leg encoded by an observed NILM edge."""
    if edge.split_phase_type == "single_leg_a":
        return "a"
    if edge.split_phase_type == "single_leg_b":
        return "b"
    return None


def expected_known_load_dominant_legs(
    topology: KnownLoadTopology,
) -> tuple[str, ...]:
    """Return dominant-leg evidence expected by one topology."""
    if topology.expected_split_phase_types == ("balanced_240v",):
        return ("balanced",)
    if set(topology.expected_split_phase_types) == {"single_leg_a", "single_leg_b"}:
        return (topology.configured_leg,) if topology.configured_leg else ("a", "b")
    return ()


def _normalize_known_load_leg(leg: str | None) -> str | None:
    if leg is None:
        return None
    value = leg.strip().lower()
    if value in {"a", "left", "l1", "line1", "1"}:
        return "a"
    if value in {"b", "right", "l2", "line2", "2"}:
        return "b"
    return None


@dataclass(frozen=True, slots=True)
class NilmSignature:
    """Recurring unmatched edge signature for user review."""

    signature_id: str
    median_delta_w: float
    median_delta_var: float | None = None
    median_delta_va: float | None = None
    median_delta_pf: float | None = None
    occurrence_count: int = 0
    confidence: float = 0.0
    user_label: str | None = None
    median_leg_a_delta_w: float | None = None
    median_leg_b_delta_w: float | None = None
    leg_balance_ratio: float | None = None
    dominant_leg: str = "unknown"
    split_phase_type: str = "unknown"
    unique_day_count: int = 0
    observation_span_seconds: float = 0.0
    dispersion_w: float = 0.0
    dispersion_var: float | None = None
    dispersion_va: float | None = None
    dispersion_pf: float | None = None
    normalized_cluster_radius: float = 1.0
    feature_coverage: float = 0.0
    topology_consistency: float = 0.0
    paired_occurrence_count: int = 0
    on_off_support: float = 0.0
    evidence_strength: float = 0.0
    model_fit: float = 0.0
    intrinsic_confidence: float = 0.0
    validated_precision: float | None = None
    confidence_kind: str = "evidence_strength"
    confidence_semantics_version: int = NILM_CONFIDENCE_SEMANTICS_VERSION
    refinement_profile: tuple[tuple[str, float, float], ...] = ()
    last_observed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class NilmClusteringPolicy:
    """Bounded, deterministic tolerances for recurring edge signatures."""

    min_occurrences: int = 3
    max_refinement_passes: int = 3
    watts_ratio: float = 0.20
    watts_floor: float = 25.0
    var_ratio: float = 0.25
    var_floor: float = 25.0
    va_ratio: float = 0.20
    va_floor: float = 40.0
    pf_ratio: float = 0.25
    pf_floor: float = 0.05
    leg_watts_ratio: float = 0.20
    leg_watts_floor: float = 25.0
    balance_ratio: float = 0.25
    balance_floor: float = 0.10
    max_centroid_distance: float = 1.0
    max_complete_link_distance: float = 1.0
    ambiguous_best_fit_margin: float = 0.15


@dataclass(frozen=True, slots=True)
class _NilmFeatureStats:
    """Robust numeric descriptor for one cluster feature."""

    count: int
    median: float | None
    mad: float | None
    minimum: float | None
    maximum: float | None
    coverage: float


@dataclass(slots=True)
class _NilmEdgeCluster:
    """Mutable working cluster retaining members for diagnostics and pairing."""

    members: list[NilmEdge]
    direction: str
    split_phase_type: str
    dominant_leg: str
    feature_stats: dict[str, _NilmFeatureStats]
    feature_values: tuple[list[float], ...]
    first_edge_key: tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class NilmResidualPowerPoint:
    """One source-quality-bearing mains residual observation."""

    timestamp: datetime
    mains_power_w: float
    explained_known_power_w: float
    residual_power_w: float
    contributing_known_circuit_ids: tuple[str, ...]
    stale_known_circuit_ids: tuple[str, ...]
    unavailable_known_circuit_ids: tuple[str, ...]
    missing_known_circuit_ids: tuple[str, ...]
    expected_known_circuit_count: int
    fresh_known_circuit_count: int
    known_source_coverage: float
    subtraction_complete: bool
    quality_flags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _NilmTraceIndex:
    """One-refresh timestamp index for bounded residual-trace windows."""

    points: tuple[NilmResidualPowerPoint, ...]
    timestamps: tuple[datetime, ...]

    def window(
        self,
        start: datetime,
        end: datetime,
    ) -> tuple[NilmResidualPowerPoint, ...]:
        """Return the evidence interval with its required context."""
        left = bisect_left(
            self.timestamps,
            start - NILM_RESIDUAL_TRACE_PRE_CONTEXT,
        )
        right = bisect_right(
            self.timestamps,
            end + NILM_RESIDUAL_TRACE_POST_CONTEXT,
        )
        return self.points[left:right]


@dataclass(frozen=True, slots=True)
class NilmResidualTraceMetadata:
    """Retention state plus bounded lifetime diagnostics for one trace."""

    configured_horizon_seconds: float
    point_cap: int
    point_cap_truncated: bool = False
    oldest_point_at: datetime | None = None
    newest_point_at: datetime | None = None
    stale_subtraction_prevented_count: int = 0
    partial_residual_point_count: int = 0
    negative_residual_point_count: int = 0
    trace_point_cap_truncation_count: int = 0


@dataclass(frozen=True, slots=True)
class NilmAmbiguityCandidateSummary:
    """One bounded, durable explanation for an ambiguous NILM session."""

    candidate_id: str
    candidate_kind: str
    signature_fingerprint: str | None
    assignment_id: str | None
    edge_id: str | None
    total_score: float | None
    score_margin_from_best: float | None
    reason_code: str


@dataclass(frozen=True, slots=True)
class NilmSession:
    """Probable appliance run reconstructed from compatible NILM edges."""

    session_id: str
    mains_circuit_id: str
    signature_fingerprint: str
    on_edge_id: str
    off_edge_id: str | None
    start: datetime
    end: datetime | None
    duration_seconds: float | None
    median_power_w: float
    estimated_energy_kwh: float
    confidence: float
    pairing_confidence: float | None = None
    confidence_kind: str = "pairing_confidence"
    confidence_semantics_version: int = NILM_CONFIDENCE_SEMANTICS_VERSION
    overlap_count: int = 0
    ambiguous: bool = False
    alternate_match_count: int = 0
    ambiguity_candidates: tuple[NilmAmbiguityCandidateSummary, ...] = ()
    known_load_masked: bool = False
    known_load_confidence: float | None = None
    assignment_id: str | None = None
    on_delta_w: float | None = None
    off_delta_w: float | None = None
    on_delta_var: float | None = None
    off_delta_var: float | None = None
    plateau_power_w: float | None = None
    measured_energy_kwh: float | None = None
    power_coverage: float | None = None
    intermediate_transition_count: int = 0
    partial_energy_kwh: float | None = None
    energy_source: str = "unavailable"
    energy_estimate_confidence: float | None = None
    covered_duration_seconds: float | None = None
    longest_trace_gap_seconds: float | None = None
    pre_context_coverage: bool | None = None
    post_context_coverage: bool | None = None
    known_source_coverage_min: float | None = None
    known_source_coverage_time_weighted: float | None = None
    trace_point_cap_truncated: bool = False
    trace_started_at: datetime | None = None
    trace_ended_at: datetime | None = None
    stale_subtraction_prevented_count: int = 0
    partial_residual_point_count: int = 0
    negative_residual_point_count: int = 0
    trace_point_cap_truncation_count: int = 0


def nilm_session_to_dict(session: NilmSession) -> dict[str, Any]:
    """Return compact, storage-safe NILM session metadata."""
    payload = {
        "session_id": session.session_id,
        "mains_circuit_id": session.mains_circuit_id,
        "signature_fingerprint": session.signature_fingerprint,
        "on_edge_id": session.on_edge_id,
        "off_edge_id": session.off_edge_id,
        "start": session.start.isoformat(),
        "end": session.end.isoformat() if session.end is not None else None,
        "duration_seconds": session.duration_seconds,
        "median_power_w": session.median_power_w,
        "estimated_energy_kwh": session.estimated_energy_kwh,
        "pairing_confidence": (
            session.pairing_confidence
            if session.pairing_confidence is not None
            else session.confidence
        ),
        "confidence_kind": session.confidence_kind,
        "confidence_semantics_version": session.confidence_semantics_version,
        "overlap_count": session.overlap_count,
        "ambiguous": session.ambiguous,
        "alternate_match_count": session.alternate_match_count,
        "known_load_masked": session.known_load_masked,
        "known_load_confidence": session.known_load_confidence,
        "assignment_id": session.assignment_id,
        "on_delta_w": session.on_delta_w,
        "off_delta_w": session.off_delta_w,
        "on_delta_var": session.on_delta_var,
        "off_delta_var": session.off_delta_var,
        "plateau_power_w": session.plateau_power_w,
        "measured_energy_kwh": session.measured_energy_kwh,
        "power_coverage": session.power_coverage,
        "intermediate_transition_count": session.intermediate_transition_count,
        "partial_energy_kwh": session.partial_energy_kwh,
        "energy_source": session.energy_source,
        "energy_estimate_confidence": session.energy_estimate_confidence,
        "covered_duration_seconds": session.covered_duration_seconds,
        "longest_trace_gap_seconds": session.longest_trace_gap_seconds,
        "pre_context_coverage": session.pre_context_coverage,
        "post_context_coverage": session.post_context_coverage,
        "known_source_coverage_min": session.known_source_coverage_min,
        "known_source_coverage_time_weighted": (
            session.known_source_coverage_time_weighted
        ),
        "trace_point_cap_truncated": session.trace_point_cap_truncated,
        "trace_started_at": (
            session.trace_started_at.isoformat()
            if session.trace_started_at is not None
            else None
        ),
        "trace_ended_at": (
            session.trace_ended_at.isoformat()
            if session.trace_ended_at is not None
            else None
        ),
        "stale_subtraction_prevented_count": (
            session.stale_subtraction_prevented_count
        ),
        "partial_residual_point_count": session.partial_residual_point_count,
        "negative_residual_point_count": session.negative_residual_point_count,
        "trace_point_cap_truncation_count": (
            session.trace_point_cap_truncation_count
        ),
    }
    if session.ambiguity_candidates:
        payload["ambiguity_candidates"] = _nilm_ambiguity_candidates_to_dict(
            session.ambiguity_candidates
        )
    return payload


def _nilm_ambiguity_candidates_to_dict(
    candidates: Iterable[NilmAmbiguityCandidateSummary],
) -> list[dict[str, Any]]:
    """Serialize only the best bounded ambiguity evidence deterministically."""

    def sort_key(candidate: NilmAmbiguityCandidateSummary) -> tuple[float, str]:
        score = candidate.total_score
        return (
            -(
                float(score)
                if isinstance(score, (int, float)) and isfinite(score)
                else -1.0
            ),
            candidate.candidate_id,
        )

    bounded: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for candidate in sorted(candidates, key=sort_key):
        candidate_id = str(candidate.candidate_id or "").strip()
        if not candidate_id or candidate_id in seen_ids:
            continue
        seen_ids.add(candidate_id)
        bounded.append(
            {
                "candidate_id": candidate_id,
                "candidate_kind": candidate.candidate_kind,
                "signature_fingerprint": candidate.signature_fingerprint,
                "assignment_id": candidate.assignment_id,
                "edge_id": candidate.edge_id,
                "total_score": candidate.total_score,
                "score_margin_from_best": candidate.score_margin_from_best,
                "reason_code": candidate.reason_code,
            }
        )
        if len(bounded) >= NILM_AMBIGUITY_CANDIDATE_MAX_ITEMS:
            break
    return bounded


def nilm_signature_fingerprint_v1(signature: NilmSignature) -> str:
    """Return the pre-v2 review key retained only as a migration alias."""
    return "|".join(
        (
            f"direction={_signature_direction(signature.signature_id)}",
            f"watts={_abs_value_bucket(signature.median_delta_w, 100.0)}",
            f"var={_optional_value_bucket(signature.median_delta_var, 100.0)}",
            f"va={_optional_value_bucket(signature.median_delta_va, 100.0)}",
            f"pf={_optional_value_bucket(signature.median_delta_pf, 0.05)}",
            f"split={signature.split_phase_type or 'unknown'}",
            f"leg={signature.dominant_leg or 'unknown'}",
            f"balance={_optional_ratio_bucket(signature.leg_balance_ratio)}",
        )
    )


def nilm_signature_fingerprint(signature: NilmSignature) -> str:
    """Return the versioned durable review key for one signature shape."""
    return "|".join(
        (
            "revision=2",
            f"direction={_signature_direction(signature.signature_id)}",
            f"watts={_abs_value_bucket(signature.median_delta_w, 50.0)}",
            f"var={_optional_value_bucket_v2(signature.median_delta_var, 25.0)}",
            f"va={_optional_value_bucket_v2(signature.median_delta_va, 50.0)}",
            f"pf={_optional_value_bucket_v2(signature.median_delta_pf, 0.025)}",
            f"split={signature.split_phase_type or 'unknown'}",
            f"leg={signature.dominant_leg or 'unknown'}",
            f"leg_a={_optional_value_bucket_v2(signature.median_leg_a_delta_w, 50.0)}",
            f"leg_b={_optional_value_bucket_v2(signature.median_leg_b_delta_w, 50.0)}",
            f"balance={_optional_value_bucket_v2(signature.leg_balance_ratio, 0.10)}",
        )
    )


def nilm_signature_is_off_direction(value: Any) -> bool:
    """Return whether a signature direction or fingerprint is OFF-only."""
    text = str(value or "").strip().casefold()
    return (
        text == "off"
        or text.startswith(("off-", "direction=off|"))
        or "direction=off" in text.split("|")
    )


def nilm_signature_is_assignable(value: Any) -> bool:
    """Return whether a signature can own a detected appliance component."""
    text = str(value or "").strip()
    return (
        bool(text)
        and text.casefold() != "unassigned"
        and not nilm_signature_is_off_direction(text)
    )


def resolve_nilm_signature_fingerprint(
    saved_fingerprint: str,
    signatures: Iterable[Mapping[str, Any]],
) -> str | None:
    """Resolve v2 keys or a uniquely represented legacy review key."""
    saved = str(saved_fingerprint or "").strip()
    current_by_value: dict[str, Mapping[str, Any]] = {}
    legacy_aliases: dict[str, list[str]] = defaultdict(list)
    for signature in signatures:
        primary = str(
            signature.get("feedback_fingerprint")
            or signature.get("signature_fingerprint")
            or signature.get("signature_id")
            or ""
        ).strip()
        if not primary:
            continue
        current_by_value.setdefault(primary, signature)
        for alias in _nilm_signature_legacy_aliases(signature):
            legacy_aliases[alias].append(primary)
    saved_parts = _nilm_fingerprint_parts(saved)
    if saved in current_by_value and (
        "=" not in saved or saved_parts.get("revision") == "2"
    ):
        return saved
    aliases = tuple(dict.fromkeys(legacy_aliases.get(saved, ())))
    if len(aliases) == 1:
        return aliases[0]
    if not saved_parts.get("direction") or not saved_parts.get("watts"):
        return saved or None
    candidates = [
        value
        for value in current_by_value
        if (parts := _nilm_fingerprint_parts(value)).get("direction")
        == saved_parts["direction"]
        and _nilm_fingerprint_bucket_compatible(
            saved_parts.get("watts"),
            parts.get("watts"),
        )
        and _nilm_fingerprint_topology_compatible(saved_parts, parts)
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) < 2:
        return None
    ranked = sorted(
        (
            sum(
                saved_parts.get(key) not in {None, "unknown"}
                and saved_parts.get(key) == parts.get(key)
                for key in ("var", "va", "pf", "split", "leg", "balance")
            ),
            value,
        )
        for value in candidates
        for parts in (_nilm_fingerprint_parts(value),)
    )
    return ranked[-1][1] if ranked[-1][0] > ranked[-2][0] else None


def _nilm_fingerprint_parts(value: str) -> dict[str, str]:
    return {
        key: item
        for token in str(value or "").split("|")
        if "=" in token
        for key, item in (token.split("=", 1),)
    }


def _nilm_signature_legacy_aliases(signature: Mapping[str, Any]) -> tuple[str, ...]:
    """Return stored or reconstructable v1 aliases without broad matching."""
    aliases = [
        str(signature.get("legacy_feedback_fingerprint") or "").strip(),
    ]
    fingerprint = str(signature.get("feedback_fingerprint") or "").strip()
    if fingerprint and not _nilm_fingerprint_parts(fingerprint).get("revision"):
        aliases.append(fingerprint)
    try:
        aliases.append(
            nilm_signature_fingerprint_v1(
                NilmSignature(
                    signature_id=str(signature.get("signature_id") or ""),
                    median_delta_w=float(signature.get("median_delta_w") or 0.0),
                    median_delta_var=_nilm_number(signature.get("median_delta_var")),
                    median_delta_va=_nilm_number(signature.get("median_delta_va")),
                    median_delta_pf=_nilm_number(signature.get("median_delta_pf")),
                    median_leg_a_delta_w=_nilm_number(
                        signature.get("median_leg_a_delta_w")
                    ),
                    median_leg_b_delta_w=_nilm_number(
                        signature.get("median_leg_b_delta_w")
                    ),
                    leg_balance_ratio=_nilm_number(signature.get("leg_balance_ratio")),
                    dominant_leg=str(signature.get("dominant_leg") or "unknown"),
                    split_phase_type=str(
                        signature.get("split_phase_type") or "unknown"
                    ),
                )
            )
        )
    except (TypeError, ValueError):
        pass
    return tuple(alias for alias in dict.fromkeys(aliases) if alias)


def _nilm_fingerprint_bucket_compatible(
    saved: str | None,
    current: str | None,
) -> bool:
    if saved == current:
        return True
    if not saved or not current or "unknown" in {saved, current}:
        return False
    try:
        saved_start, saved_end = (float(value) for value in saved.split("-", 1))
        current_start, current_end = (float(value) for value in current.split("-", 1))
    except (TypeError, ValueError):
        return False
    return max(saved_start, current_start) < min(saved_end, current_end)


def _nilm_fingerprint_topology_compatible(
    saved: Mapping[str, str], current: Mapping[str, str]
) -> bool:
    return all(
        saved.get(key) in {None, "unknown"} or saved.get(key) == current.get(key)
        for key in ("split", "leg")
    )


@dataclass(slots=True)
class _SmallLoadCycles:
    """Per-source evidence below the configured step threshold."""

    pending: tuple[CircuitSample, CircuitSample] | None = None
    start: tuple[datetime, float, float] | None = None
    last_stop: datetime | None = None
    watts: float = 0.0
    cycles: int = 0
    active: bool = False

    def interrupt(self) -> None:
        """Drop unconfirmed evidence, keeping an already emitted start."""
        self.pending = None
        if not self.active:
            self.start = None

    def matches(self, watts: float, when: datetime) -> bool:
        return (
            self.last_stop is not None
            and when - self.last_stop <= timedelta(days=7)
            and abs(watts - self.watts) <= max(4.0, self.watts * 0.1)
        )


def common_gain_change(previous: CircuitSample, current: CircuitSample) -> float | None:
    """Recognize a simultaneous 2:1 gain step on two dissimilar loaded legs.

    A balanced 240 V transition can look proportional on both legs. Require
    independent current, apparent and substantial reactive evidence as well.
    """
    if (
        not timedelta(0)
        < current.timestamp - previous.timestamp
        <= timedelta(seconds=30)
    ):
        return None
    a = getattr(previous, "leg_a_real_power", None)
    b = getattr(previous, "leg_b_real_power", None)
    if (
        a is None
        or b is None
        or min(abs(a), abs(b)) < 200
        or abs(a - b) < 0.12 * max(abs(a), abs(b))
    ):
        return None
    new_a = getattr(current, "leg_a_real_power", None)
    if new_a is None:
        return None
    factor = 0.5 if abs(new_a) < abs(a) else 2.0
    if not isclose(new_a, a * factor, rel_tol=0.02):
        return None

    def measurement(sample, field):
        value = getattr(sample, field, None)
        if value is not None or not field.endswith("_current"):
            return value
        # Mains aggregate samples keep per-leg amps in the timestamped
        # refinement readings. Require a recent observation for each leg.
        for key, _, reading, stamp in getattr(sample, "refinement_readings", ()):
            if key == field.removeprefix("leg_") and abs(
                sample.timestamp - stamp
            ) <= timedelta(seconds=6):
                return reading
        return None

    for field, minimum, tolerance in (
        ("leg_a_real_power", 200, 0.02),
        ("leg_b_real_power", 200, 0.02),
        ("leg_a_current", 1, 0.02),
        ("leg_b_current", 1, 0.02),
        ("apparent_power", 400, 0.02),
        ("reactive_power", 100, 0.04),
    ):
        old = measurement(previous, field)
        new = measurement(current, field)
        if (
            old is None
            or new is None
            or abs(old) < minimum
            or not isclose(new, old * factor, rel_tol=tolerance)
        ):
            return None
    return factor


class NilmEdgeDetector:
    """Detect significant mains real-power transitions."""

    def __init__(
        self,
        min_delta_w: float = 100.0,
        *,
        absolute_min_delta_w: float = 25.0,
        noise_multiplier: float = 3.0,
        confirmation_samples: int = 1,
        confirmation_tolerance_ratio: float = 0.15,
        confirmation_max_interval: timedelta | None = None,
    ) -> None:
        self.min_delta_w = max(float(min_delta_w), 0.0)
        self.absolute_min_delta_w = max(float(absolute_min_delta_w), 0.0)
        self.noise_multiplier = max(float(noise_multiplier), 0.0)
        self.confirmation_samples = max(int(confirmation_samples), 1)
        self.confirmation_tolerance_ratio = max(
            float(confirmation_tolerance_ratio),
            0.0,
        )
        self.confirmation_max_interval = confirmation_max_interval
        self._previous: CircuitSample | None = None
        self.last_gain_change_at: datetime | None = None
        self._pending: tuple[CircuitSample, CircuitSample, int, str] | None = None
        self._ramp_baseline: CircuitSample | None = None
        self._ramp_direction = 0
        self._stable_changes_w: deque[float] = deque(maxlen=64)
        self._sample_intervals_seconds: deque[float] = deque(maxlen=64)
        self._noise_spread_w: float | None = None
        self._small = _SmallLoadCycles()
        self._middle_step: CircuitSample | None = None
        self._adjacent_starts: tuple[NilmEdge, NilmEdge, NilmEdge] | None = None

    @property
    def has_pending_transition(self) -> bool:
        """Return whether a transition still needs confirmation."""
        return self._pending is not None or (
            self._small.pending is not None and self._small.cycles >= 2
        )

    @property
    def noise_spread_w(self) -> float:
        """Return the MAD of the last 64 changes that were below threshold."""
        if not self._stable_changes_w:
            return 0.0
        if self._noise_spread_w is None:
            center = median(self._stable_changes_w)
            self._noise_spread_w = float(
                median(abs(value - center) for value in self._stable_changes_w)
            )
        return self._noise_spread_w

    @property
    def effective_min_delta_w(self) -> float:
        """Return the configured floor raised to the observed noise level."""
        return max(
            self.min_delta_w,
            self.absolute_min_delta_w,
            self.noise_multiplier * self.noise_spread_w,
        )

    @property
    def effective_confirmation_max_interval(self) -> timedelta | None:
        """Return a confirmation allowance scaled to observed source cadence."""
        if self.confirmation_max_interval is None:
            return None
        if not self._sample_intervals_seconds:
            return self.confirmation_max_interval
        return max(
            self.confirmation_max_interval,
            timedelta(seconds=3.0 * median(self._sample_intervals_seconds)),
        )

    def process(self, sample: CircuitSample) -> list[NilmEdge]:
        if self._previous is not None:
            if sample.timestamp <= self._previous.timestamp:
                return []
            if (
                sample.real_power is not None
                and isfinite(sample.real_power)
                and not _real_power_observation_advanced(self._previous, sample)
            ):
                return []
        missing = sample.real_power is None or not isfinite(sample.real_power)
        if missing or (
            self._previous is not None
            and common_gain_change(self._previous, sample) is not None
        ):
            if not missing:
                self.last_gain_change_at = sample.timestamp
                self._stable_changes_w.clear()
                self._noise_spread_w = None
            self._previous = None if missing else sample
            self._pending = None
            self._small = _SmallLoadCycles()
            self._middle_step = None
            self._adjacent_starts = None
            self._ramp_baseline = None
            self._ramp_direction = 0
            return []

        if self._previous is None or self._previous.real_power is None:
            self._previous = sample
            self._ramp_baseline = None
            self._ramp_direction = 0
            return []

        previous = self._previous
        self._previous = sample
        sample_interval_seconds = (
            sample.timestamp - previous.timestamp
        ).total_seconds()
        change_w = float(sample.real_power) - float(previous.real_power)
        if abs(change_w) < self.effective_min_delta_w:
            self._stable_changes_w.append(change_w)
            self._noise_spread_w = None

        if self.confirmation_samples > 1:
            edges = self._process_confirmed(previous, sample)
        else:
            edge = self._edge_between(previous, sample)
            edges = [edge] if edge is not None else []
        # A gap cannot enlarge the allowance used to validate that same gap.
        if isfinite(sample_interval_seconds) and sample_interval_seconds > 0.0:
            self._sample_intervals_seconds.append(sample_interval_seconds)
        return edges

    def _process_confirmed(
        self,
        previous: CircuitSample,
        sample: CircuitSample,
    ) -> list[NilmEdge]:
        pending = self._pending
        middle, self._middle_step = self._middle_step, None
        effective_window = self.effective_confirmation_max_interval
        if (
            effective_window is not None
            and self._sample_intervals_seconds
            and sample.timestamp - previous.timestamp > effective_window
        ):
            self._small = _SmallLoadCycles()
            self._adjacent_starts = None
            self._pending = None
            self._ramp_baseline = None
            self._ramp_direction = 0
            if pending is not None:
                baseline, candidate, _count, transition_kind = pending
                if self._same_level(sample, candidate, baseline):
                    edge = self._edge_between(
                        baseline,
                        sample,
                        transition_kind=transition_kind,
                    )
                    if edge is not None:
                        edge = replace(edge, timestamp=candidate.timestamp)
                    return [edge] if edge is not None else []
                if self._same_level(sample, baseline, baseline):
                    return []
            edge = self._edge_between(previous, sample)
            return [edge] if edge is not None else []
        if pending is not None:
            baseline, candidate, count, transition_kind = pending
            if self._same_level(sample, candidate, baseline):
                count += 1
                if count >= self.confirmation_samples:
                    self._pending = None
                    edge = self._edge_between(
                        baseline,
                        sample,
                        transition_kind=transition_kind,
                    )
                    if edge is not None:
                        edge = replace(edge, timestamp=candidate.timestamp)
                        if middle is not None and edge.direction == "on":
                            first = self._edge_between(baseline, middle)
                            second = self._edge_between(middle, sample)
                            if first and second and second.direction == "on":
                                self._adjacent_starts = (
                                    edge,
                                    first,
                                    replace(second, timestamp=candidate.timestamp),
                                )
                    return [edge] if edge is not None else []
                self._pending = (baseline, candidate, count, transition_kind)
                return []
            if transition_kind == "ramp" and self._extends_ramp(
                baseline,
                candidate,
                sample,
            ):
                self._pending = (baseline, sample, 1, "ramp")
                return []
            if self._same_level(sample, baseline, baseline):
                self._pending = None
                return []
            if (
                transition_kind == "step"
                and self.confirmation_samples == 2
                and middle is None
                and candidate.real_power > baseline.real_power
                and sample.real_power - candidate.real_power
                >= self.effective_min_delta_w
            ):
                self._middle_step = candidate
            previous = baseline

        if (
            abs(float(sample.real_power) - float(previous.real_power))
            >= self.effective_min_delta_w
        ):
            self._small.interrupt()
            self._ramp_baseline = None
            self._ramp_direction = 0
            self._pending = (previous, sample, 1, "step")
        elif (ramp := self._ramp_candidate(previous, sample)) is not None:
            self._small.interrupt()
            self._pending = (*ramp, 1, "ramp")
        else:
            self._pending = None
            if pending is None and self.confirmation_samples == 2:
                return self._observe_small_cycle(previous, sample)
        return []

    def separate_adjacent_starts(
        self, edges: list[NilmEdge], signatures: tuple[Mapping[str, Any], ...]
    ) -> bool:
        """Revisit only the last unmatched compound start after two distinct stops."""
        if self._adjacent_starts is None:
            return False
        aggregate, first, second = self._adjacent_starts
        tail = edges[-3:]
        if tail and tail[-1] == aggregate:
            return False
        if len(tail) >= 2 and tail[-2] == aggregate and tail[-1].direction == "off":
            return False
        self._adjacent_starts = None
        if (
            len(tail) != 3
            or tail[0] != aggregate
            or any(
                e.direction != "off"
                or e.origin != "aggregate"
                or e.transition_kind != "step"
                for e in tail[1:]
            )
        ):
            return False
        # Avoid displacing an established aggregate (including a staged appliance).
        # On crowded circuits leave the original event alone rather than scan history.
        if len(signatures) > 32:
            return False
        known = [
            s for s in signatures if (_model_number(s.get("median_delta_w")) or 0) > 0
        ]
        if any(
            _nilm_signature_edge_score(aggregate, s, refine=False) is not None
            for s in known
        ):
            return False
        separate_legs = {first.dominant_leg, second.dominant_leg} == {"a", "b"}
        if not separate_legs:
            matches = [
                {
                    i
                    for i, s in enumerate(known)
                    if not s.get("ignored")
                    and (_nilm_signature_edge_score(e, s, refine=False) or 0) >= 0.8
                }
                for e in (first, second)
            ]
            if (
                any(len(indices) != 1 for indices in matches)
                or matches[0] == matches[1]
            ):
                return False
        for stop_a, stop_b in (tail[1:], tail[:0:-1]):
            if all(
                (not separate_legs or start.dominant_leg == stop.dominant_leg)
                and abs(start.delta_w + stop.delta_w) <= 0.1 * start.delta_w
                and (
                    _nilm_session_pair_score(
                        start,
                        stop,
                        min_duration=timedelta(seconds=30),
                        max_duration=NILM_SESSION_MAX_DURATION,
                    )
                    or 0.0
                )
                >= 0.75
                for start, stop in ((first, stop_a), (second, stop_b))
            ):
                edges[-3:-2] = [first, second]
                return True
        return False

    def _observe_small_cycle(
        self, previous: CircuitSample, sample: CircuitSample
    ) -> list[NilmEdge]:
        """Learn two clean, repeated round trips before admitting a small load."""
        tracker = self._small
        pending, tracker.pending = tracker.pending, None
        floor = max(self.absolute_min_delta_w, 40.0)
        change = float(sample.real_power) - float(previous.real_power)
        if not floor < self.min_delta_w <= 100.0:
            self._small = _SmallLoadCycles()
            return []
        if not pending and abs(change) < floor:
            return []
        if len(self._stable_changes_w) < 8 or self.noise_spread_w > 5.0:
            tracker.interrupt()
            return []
        if (
            tracker.start
            and sample.timestamp - tracker.start[0] > NILM_SESSION_MAX_DURATION
        ):
            tracker.active = False
            tracker.start = None
        if pending is None:
            if tracker.active and (
                change > 0 or not tracker.matches(-change, sample.timestamp)
            ):
                return []
            if abs(change) < self.min_delta_w and (change > 0 or tracker.start):
                tracker.pending = (previous, sample)
            return []

        baseline, candidate = pending
        delta = float(sample.real_power) - float(baseline.real_power)
        if not (
            floor <= abs(delta) < self.min_delta_w
            and self._same_level(sample, candidate, baseline)
        ):
            tracker.interrupt()
            return []
        when = candidate.timestamp
        if delta > 0:
            tracker.start = (when, delta, float(baseline.real_power))
            if tracker.cycles < 2 or not tracker.matches(delta, when):
                return []
            tracker.active = True
        else:
            start = tracker.start
            if not start:
                return []
            started, watts, idle = start
            tolerance = max(4.0, watts * 0.1)
            if abs(delta + watts) > tolerance:
                tracker.interrupt()
                return []
            tracker.start = None
            if not tracker.active:
                if (
                    when - started < timedelta(seconds=30)
                    or abs(float(sample.real_power) - idle) > tolerance
                ):
                    return []
                if not tracker.matches(watts, started):
                    tracker.cycles = 0
                    tracker.watts = watts
                tracker.last_stop = when
                tracker.cycles += 1
                return []
            tracker.active = False
            tracker.last_stop = when
        edge = self._edge_between(baseline, sample, learned_small_load=True)
        return [replace(edge, timestamp=when)] if edge else []

    def _ramp_candidate(
        self,
        previous: CircuitSample,
        sample: CircuitSample,
    ) -> tuple[CircuitSample, CircuitSample] | None:
        change_w = float(sample.real_power) - float(previous.real_power)
        direction = 1 if change_w > 0 else -1 if change_w < 0 else 0
        if direction == 0:
            self._ramp_baseline = None
            self._ramp_direction = 0
            return None
        if self._ramp_baseline is None or direction != self._ramp_direction:
            self._ramp_baseline = previous
            self._ramp_direction = direction
        baseline = self._ramp_baseline
        total_change_w = float(sample.real_power) - float(baseline.real_power)
        if direction * total_change_w < self.effective_min_delta_w:
            return None
        self._ramp_baseline = None
        self._ramp_direction = 0
        return baseline, sample

    @staticmethod
    def _extends_ramp(
        baseline: CircuitSample,
        candidate: CircuitSample,
        sample: CircuitSample,
    ) -> bool:
        current_change = float(candidate.real_power) - float(baseline.real_power)
        next_change = float(sample.real_power) - float(candidate.real_power)
        return current_change * next_change > 0.0

    def _same_level(
        self,
        sample: CircuitSample,
        reference: CircuitSample,
        baseline: CircuitSample,
    ) -> bool:
        transition = abs(float(reference.real_power) - float(baseline.real_power))
        tolerance = transition * self.confirmation_tolerance_ratio
        return abs(float(sample.real_power) - float(reference.real_power)) <= tolerance

    def _edge_between(
        self,
        previous: CircuitSample,
        sample: CircuitSample,
        *,
        transition_kind: str = "step",
        learned_small_load: bool = False,
    ) -> NilmEdge | None:
        delta_w = float(sample.real_power) - float(previous.real_power)
        if not learned_small_load and abs(delta_w) < self.effective_min_delta_w:
            return None

        confirmation_window = self.confirmation_max_interval
        previous_real_time = _source_updated_at(previous, SensorRole.REAL_POWER)
        sample_real_time = _source_updated_at(sample, SensorRole.REAL_POWER)
        previous_var_time = _source_updated_at(previous, SensorRole.REACTIVE_POWER)
        sample_var_time = _source_updated_at(sample, SensorRole.REACTIVE_POWER)
        leg_a_delta = _optional_delta(
            getattr(sample, "leg_a_real_power", None),
            getattr(previous, "leg_a_real_power", None),
        )
        leg_b_delta = _optional_delta(
            getattr(sample, "leg_b_real_power", None),
            getattr(previous, "leg_b_real_power", None),
        )
        topology = _split_phase_topology(leg_a_delta, leg_b_delta)
        previous_va, previous_pf = _nilm_electrical_features(
            previous,
            previous_real_time,
            confirmation_window,
        )
        sample_va, sample_pf = _nilm_electrical_features(
            sample,
            sample_real_time,
            confirmation_window,
        )
        previous_evidence_real_time = _recorded_source_updated_at(
            previous, SensorRole.REAL_POWER
        )
        sample_evidence_real_time = _recorded_source_updated_at(
            sample, SensorRole.REAL_POWER
        )
        var_status = _electrical_dimension_status(
            sample.reactive_power,
            previous.reactive_power,
            _recorded_source_updated_at(sample, SensorRole.REACTIVE_POWER),
            _recorded_source_updated_at(previous, SensorRole.REACTIVE_POWER),
            sample_evidence_real_time,
            previous_evidence_real_time,
            sample.timestamp,
            previous.timestamp,
            confirmation_window,
        )
        leg_a_status = _electrical_dimension_status(
            getattr(sample, "leg_a_real_power", None),
            getattr(previous, "leg_a_real_power", None),
            sample_evidence_real_time,
            previous_evidence_real_time,
            sample_evidence_real_time,
            previous_evidence_real_time,
            sample.timestamp,
            previous.timestamp,
            confirmation_window,
        )
        leg_b_status = _electrical_dimension_status(
            getattr(sample, "leg_b_real_power", None),
            getattr(previous, "leg_b_real_power", None),
            sample_evidence_real_time,
            previous_evidence_real_time,
            sample_evidence_real_time,
            previous_evidence_real_time,
            sample.timestamp,
            previous.timestamp,
            confirmation_window,
        )
        electrical_dimension_statuses = (
            ("var", var_status),
            ("leg_a_w", leg_a_status),
            ("leg_b_w", leg_b_status),
        )
        has_electrical_evidence = any(
            status != "missing" for _dimension, status in electrical_dimension_statuses
        )
        return NilmEdge(
            timestamp=sample.timestamp,
            delta_w=delta_w,
            delta_var=_aligned_optional_delta(
                sample.reactive_power,
                previous.reactive_power,
                sample_var_time,
                previous_var_time,
                sample_real_time,
                previous_real_time,
                confirmation_window,
            ),
            delta_va=_aligned_optional_delta(
                sample_va[0],
                previous_va[0],
                sample_va[1],
                previous_va[1],
                sample_real_time,
                previous_real_time,
                confirmation_window,
            ),
            delta_pf=_aligned_optional_delta(
                sample_pf[0],
                previous_pf[0],
                sample_pf[1],
                previous_pf[1],
                sample_real_time,
                previous_real_time,
                confirmation_window,
            ),
            direction="on" if delta_w > 0 else "off",
            leg_a_delta_w=_round_optional(leg_a_delta),
            leg_b_delta_w=_round_optional(leg_b_delta),
            leg_balance_ratio=topology["leg_balance_ratio"],
            dominant_leg=topology["dominant_leg"],
            split_phase_type=topology["split_phase_type"],
            transition_kind=transition_kind,
            electrical_evidence_version=(
                NILM_ELECTRICAL_EVIDENCE_VERSION if has_electrical_evidence else 0
            ),
            electrical_dimension_statuses=(
                electrical_dimension_statuses if has_electrical_evidence else ()
            ),
            refinement_deltas=_refinement_deltas(previous, sample, confirmation_window),
        )

    def process_many(self, samples: Iterable[CircuitSample]) -> list[NilmEdge]:
        edges: list[NilmEdge] = []
        for sample in samples:
            edges.extend(self.process(sample))
        return edges


def _nilm_electrical_features(
    sample: CircuitSample,
    real_power_updated_at: datetime,
    max_interval: timedelta | None,
) -> tuple[tuple[float | None, datetime | None], tuple[float | None, datetime | None]]:
    consistency = evaluate_metric_consistency(
        real_power_w=getattr(sample, "real_power", None),
        apparent_power_va=getattr(sample, "apparent_power", None),
        power_factor=getattr(sample, "power_factor", None),
        voltage_v=getattr(sample, "voltage", None),
        current_a=getattr(sample, "current", None),
        leg_a_voltage_v=getattr(sample, "leg_a_voltage", None),
        leg_a_current_a=getattr(sample, "leg_a_current", None),
        leg_b_voltage_v=getattr(sample, "leg_b_voltage", None),
        leg_b_current_a=getattr(sample, "leg_b_current", None),
    )
    if consistency.status in {
        "metric_mismatch",
        "apparent_power_mismatch",
        "power_factor_mismatch",
    }:
        return (None, None), (None, None)

    apparent_power = consistency.reported_apparent_power_va
    apparent_power_role = SensorRole.APPARENT_POWER
    if apparent_power is None:
        apparent_power = consistency.expected_apparent_power_va
        apparent_power_role = SensorRole.VOLTAGE
    apparent_power_timestamp = (
        (
            _aligned_source_updated_at(
                sample,
                (SensorRole.VOLTAGE, SensorRole.CURRENT),
                real_power_updated_at,
                max_interval,
            )
            if apparent_power_role is SensorRole.VOLTAGE
            else _source_updated_at(sample, apparent_power_role)
        )
        if apparent_power is not None
        else None
    )

    power_factor = consistency.reported_power_factor
    power_factor_timestamp = (
        _source_updated_at(sample, SensorRole.POWER_FACTOR)
        if power_factor is not None
        else apparent_power_timestamp
    )
    if power_factor is None:
        power_factor = consistency.expected_power_factor
    return (
        (apparent_power, apparent_power_timestamp),
        (power_factor, power_factor_timestamp),
    )


def _source_updated_at(sample: CircuitSample, role: SensorRole) -> datetime:
    for source_role, timestamp in getattr(sample, "source_updated_at_by_role", ()):
        if source_role is role or str(source_role) == role.value:
            return timestamp
    return sample.timestamp


def _real_power_observation_advanced(
    previous: CircuitSample, sample: CircuitSample
) -> bool:
    prior_legs = getattr(previous, "real_power_source_timestamps", ())
    current_legs = getattr(sample, "real_power_source_timestamps", ())
    if current_legs and len(prior_legs) == len(current_legs):
        return any(new > old for old, new in zip(prior_legs, current_legs, strict=True))
    prior = _recorded_source_updated_at(previous, SensorRole.REAL_POWER)
    current = _recorded_source_updated_at(sample, SensorRole.REAL_POWER)
    return prior is None or current is None or current > prior


def _recorded_source_updated_at(
    sample: CircuitSample,
    role: SensorRole,
) -> datetime | None:
    """Return only a source timestamp actually carried by the sample."""

    for source_role, timestamp in getattr(sample, "source_updated_at_by_role", ()):
        if source_role is role or str(source_role) == role.value:
            return timestamp if isinstance(timestamp, datetime) else None
    return None


def _aligned_source_updated_at(
    sample: CircuitSample,
    roles: tuple[SensorRole, ...],
    real_power_updated_at: datetime,
    max_interval: timedelta | None,
) -> datetime | None:
    timestamps = tuple(_source_updated_at(sample, role) for role in roles)
    if max_interval is not None and any(
        abs(timestamp - real_power_updated_at) > max_interval
        for timestamp in timestamps
    ):
        return None
    return max(timestamps)


def _aligned_optional_delta(
    current: float | None,
    previous: float | None,
    current_updated_at: datetime | None,
    previous_updated_at: datetime | None,
    current_real_updated_at: datetime,
    previous_real_updated_at: datetime,
    max_interval: timedelta | None,
) -> float | None:
    if current is None or previous is None:
        return None
    if max_interval is not None:
        if current_updated_at is None or previous_updated_at is None:
            return None
        if (
            abs(current_updated_at - current_real_updated_at) > max_interval
            or abs(previous_updated_at - previous_real_updated_at) > max_interval
        ):
            return None
    return float(current) - float(previous)


def _electrical_dimension_status(
    current: float | None,
    previous: float | None,
    current_updated_at: datetime | None,
    previous_updated_at: datetime | None,
    current_real_updated_at: datetime | None,
    previous_real_updated_at: datetime | None,
    current_timestamp: datetime,
    previous_timestamp: datetime,
    max_interval: timedelta | None,
) -> str:
    """Classify explicit per-dimension evidence without changing edge values."""

    if (
        current is None
        or previous is None
        or current_updated_at is None
        or previous_updated_at is None
        or current_real_updated_at is None
        or previous_real_updated_at is None
    ):
        return "missing"
    if max_interval is not None:
        if (
            abs(current_updated_at - current_timestamp) > max_interval
            or abs(previous_updated_at - previous_timestamp) > max_interval
            or abs(current_real_updated_at - current_timestamp) > max_interval
            or abs(previous_real_updated_at - previous_timestamp) > max_interval
        ):
            return "stale"
        if (
            abs(current_updated_at - current_real_updated_at) > max_interval
            or abs(previous_updated_at - previous_real_updated_at) > max_interval
        ):
            return "misaligned"
    return "measured"


@dataclass(frozen=True, slots=True)
class _KnownLoadCandidate:
    edge_index: int
    event_index: int
    match: KnownLoadMatch
    score: KnownLoadCandidateScore


@dataclass(frozen=True, slots=True)
class _KnownLoadAttributionCandidate:
    """One bounded single- or multi-event explanation for an aggregate edge."""

    edge_index: int
    event_indices: tuple[int, ...]
    match: KnownLoadMatch
    score: float
    time_offset_seconds: float


@dataclass(frozen=True, slots=True)
class _KnownLoadAssignment:
    candidate_indices: tuple[int, ...] = ()
    total_score: float = 0.0
    total_offset_seconds: float = 0.0


def _known_load_topology_score(status: str) -> float:
    if status == "consistent":
        return 1.0
    if status in {"unknown_topology", "not_evaluated"}:
        return 0.5
    return 0.0


def _select_known_load_attribution_candidates(
    candidates: Iterable[_KnownLoadAttributionCandidate],
) -> tuple[set[int], set[int]]:
    """Select bounded competing single and compound known-load explanations."""
    values = list(candidates)
    if not values:
        return set(), set()

    by_edge: dict[int, list[int]] = defaultdict(list)
    by_event: dict[int, list[int]] = defaultdict(list)
    for index, candidate in enumerate(values):
        by_edge[candidate.edge_index].append(index)
        for event_index in candidate.event_indices:
            by_event[event_index].append(index)

    selected: set[int] = set()
    ambiguous_edges: set[int] = set()
    remaining = set(range(len(values)))

    def assignment_key(
        assignment: tuple[float, tuple[int, ...]],
    ) -> tuple[float, int, float, tuple[tuple[int, tuple[int, ...]], ...]]:
        score, indices = assignment
        return (
            -score,
            -len(indices),
            sum(abs(values[index].time_offset_seconds) for index in indices),
            tuple(
                (values[index].edge_index, values[index].event_indices)
                for index in indices
            ),
        )

    while remaining:
        start = min(
            remaining,
            key=lambda index: (values[index].edge_index, values[index].event_indices),
        )
        pending = [start]
        component: set[int] = set()
        while pending:
            index = pending.pop()
            if index in component:
                continue
            component.add(index)
            candidate = values[index]
            pending.extend(by_edge[candidate.edge_index])
            for event_index in candidate.event_indices:
                pending.extend(by_event[event_index])
        remaining.difference_update(component)

        edge_nodes = {values[index].edge_index for index in component}
        event_nodes = {
            event_index
            for index in component
            for event_index in values[index].event_indices
        }
        ordered_component = tuple(
            sorted(
                component,
                key=lambda index: (
                    values[index].edge_index,
                    values[index].event_indices,
                ),
            )
        )
        if (
            max(len(edge_nodes), len(event_nodes))
            > KNOWN_LOAD_EXACT_ASSIGNMENT_MAX_BITMASK_NODES
        ):
            # Multi-event attribution is a set-packing problem.  Do not make
            # a greedy, irreversible attribution when it exceeds the bounded
            # exact solver; retain the edge as ambiguous instead.
            ambiguous_edges.update(edge_nodes)
            continue

        candidates_by_edge: dict[int, list[int]] = defaultdict(list)
        for index in ordered_component:
            candidates_by_edge[values[index].edge_index].append(index)
        event_position = {
            event: position for position, event in enumerate(sorted(event_nodes))
        }
        states: dict[int, list[tuple[float, tuple[int, ...]]]] = {0: [(0.0, ())]}
        for edge_index in sorted(edge_nodes):
            next_states: dict[int, list[tuple[float, tuple[int, ...]]]] = defaultdict(
                list
            )
            for mask, assignments in states.items():
                for assignment in assignments:
                    next_states[mask].append(assignment)
                    for candidate_index in candidates_by_edge[edge_index]:
                        candidate = values[candidate_index]
                        event_mask = sum(
                            1 << event_position[event]
                            for event in candidate.event_indices
                        )
                        if mask & event_mask:
                            continue
                        next_states[mask | event_mask].append(
                            (
                                assignment[0] + candidate.score,
                                (*assignment[1], candidate_index),
                            )
                        )
            states = {}
            for mask, assignments in next_states.items():
                distinct = {assignment[1]: assignment for assignment in assignments}
                states[mask] = sorted(distinct.values(), key=assignment_key)[:2]

        ranked = sorted(
            (
                assignment
                for assignments in states.values()
                for assignment in assignments
            ),
            key=assignment_key,
        )
        best = ranked[0]
        second = next(
            (assignment for assignment in ranked[1:] if assignment[1] != best[1]),
            None,
        )
        best_indices = set(best[1])
        if (
            second is not None
            and best[0] - second[0] <= KNOWN_LOAD_ASSIGNMENT_AMBIGUITY_MARGIN
        ):
            second_indices = set(second[1])
            selected.update(best_indices & second_indices)
            ambiguous_edges.update(
                values[index].edge_index for index in best_indices ^ second_indices
            )
        else:
            selected.update(best_indices)
    return selected, ambiguous_edges


def _select_known_load_candidates(
    candidates: list[_KnownLoadCandidate],
) -> tuple[set[int], set[int]]:
    selected: set[int] = set()
    ambiguous_edges: set[int] = set()
    for component in _known_load_candidate_components(candidates):
        edge_nodes = {candidates[index].edge_index for index in component}
        event_nodes = {candidates[index].event_index for index in component}
        if min(len(edge_nodes), len(event_nodes)) > (
            KNOWN_LOAD_EXACT_ASSIGNMENT_MAX_BITMASK_NODES
        ):
            if max(len(edge_nodes), len(event_nodes)) > (
                KNOWN_LOAD_GLOBAL_ASSIGNMENT_MAX_NODES
            ):
                # The processor is synchronous on Home Assistant's update
                # path.  Keep the exact optimizer bounded and retain
                # over-limit evidence for a later, smaller component rather
                # than committing a non-optimal greedy match.
                ambiguous_edges.update(edge_nodes)
                continue
            assignments = _global_known_load_component(candidates, component)
            if not assignments:
                continue
            best = assignments[0]
            second = assignments[1] if len(assignments) > 1 else None
            best_indices = set(best.candidate_indices)
            if (
                second is not None
                and best.candidate_indices != second.candidate_indices
                and best.total_score - second.total_score
                <= KNOWN_LOAD_ASSIGNMENT_AMBIGUITY_MARGIN
            ):
                second_indices = set(second.candidate_indices)
                selected.update(best_indices & second_indices)
                ambiguous_edges.update(
                    candidates[index].edge_index
                    for index in best_indices ^ second_indices
                )
            else:
                selected.update(best_indices)
            continue

        assignments = _exact_known_load_component(candidates, component)
        if not assignments:
            continue
        best = assignments[0]
        second = assignments[1] if len(assignments) > 1 else None
        best_indices = set(best.candidate_indices)
        if (
            second is not None
            and best.candidate_indices != second.candidate_indices
            and best.total_score - second.total_score
            <= KNOWN_LOAD_ASSIGNMENT_AMBIGUITY_MARGIN
        ):
            second_indices = set(second.candidate_indices)
            selected.update(best_indices & second_indices)
            ambiguous_edges.update(
                candidates[index].edge_index for index in best_indices ^ second_indices
            )
        else:
            selected.update(best_indices)
    return selected, ambiguous_edges


def _known_load_candidate_components(
    candidates: list[_KnownLoadCandidate],
) -> tuple[tuple[int, ...], ...]:
    by_edge: dict[int, list[int]] = defaultdict(list)
    by_event: dict[int, list[int]] = defaultdict(list)
    for index, candidate in enumerate(candidates):
        by_edge[candidate.edge_index].append(index)
        by_event[candidate.event_index].append(index)

    components: list[tuple[int, ...]] = []
    remaining = set(range(len(candidates)))
    while remaining:
        start = min(
            remaining,
            key=lambda index: _candidate_stable_key(candidates[index]),
        )
        pending = [start]
        component: set[int] = set()
        while pending:
            index = pending.pop()
            if index in component:
                continue
            component.add(index)
            candidate = candidates[index]
            pending.extend(by_edge[candidate.edge_index])
            pending.extend(by_event[candidate.event_index])
        remaining.difference_update(component)
        components.append(
            tuple(
                sorted(
                    component,
                    key=lambda index: _candidate_stable_key(candidates[index]),
                )
            )
        )
    return tuple(components)


def _exact_known_load_component(
    candidates: list[_KnownLoadCandidate],
    component: tuple[int, ...],
) -> tuple[_KnownLoadAssignment, ...]:
    edge_nodes = sorted({candidates[index].edge_index for index in component})
    event_nodes = sorted({candidates[index].event_index for index in component})
    bitmask_is_edge = len(edge_nodes) <= len(event_nodes)
    bit_nodes = edge_nodes if bitmask_is_edge else event_nodes
    other_nodes = event_nodes if bitmask_is_edge else edge_nodes
    bit_position = {node: position for position, node in enumerate(bit_nodes)}
    candidates_by_other: dict[int, list[int]] = defaultdict(list)
    for index in component:
        candidate = candidates[index]
        other_node = candidate.event_index if bitmask_is_edge else candidate.edge_index
        candidates_by_other[other_node].append(index)
    for values in candidates_by_other.values():
        values.sort(key=lambda index: _candidate_selection_key(candidates[index]))

    states: dict[int, tuple[_KnownLoadAssignment, ...]] = {0: (_KnownLoadAssignment(),)}
    for other_node in other_nodes:
        next_states: dict[int, list[_KnownLoadAssignment]] = defaultdict(list)
        for mask, assignments in states.items():
            for assignment in assignments:
                next_states[mask].append(assignment)
                for candidate_index in candidates_by_other.get(other_node, ()):
                    candidate = candidates[candidate_index]
                    bit_node = (
                        candidate.edge_index
                        if bitmask_is_edge
                        else candidate.event_index
                    )
                    bit = 1 << bit_position[bit_node]
                    if mask & bit:
                        continue
                    next_states[mask | bit].append(
                        _extend_known_load_assignment(
                            assignment,
                            candidate_index,
                            candidates,
                        )
                    )
        states = {
            mask: _best_known_load_assignments(values, candidates)
            for mask, values in next_states.items()
        }
    return _best_known_load_assignments(
        [assignment for values in states.values() for assignment in values],
        candidates,
    )


def _global_known_load_component(
    candidates: list[_KnownLoadCandidate],
    component: tuple[int, ...],
) -> tuple[_KnownLoadAssignment, ...]:
    """Solve a bounded single-event component with maximum-weight matching."""
    edge_nodes = sorted({candidates[index].edge_index for index in component})
    event_nodes = sorted({candidates[index].event_index for index in component})
    size = max(len(edge_nodes), len(event_nodes))
    edge_position = {node: position for position, node in enumerate(edge_nodes)}
    event_position = {node: position for position, node in enumerate(event_nodes)}
    candidate_by_pair: dict[tuple[int, int], int] = {}
    weights = [[0.0] * size for _ in range(size)]
    for index in component:
        candidate = candidates[index]
        row = edge_position[candidate.edge_index]
        column = event_position[candidate.event_index]
        pair = (row, column)
        existing = candidate_by_pair.get(pair)
        if existing is None or _candidate_selection_key(candidate) < (
            _candidate_selection_key(candidates[existing])
        ):
            candidate_by_pair[pair] = index
            weights[row][column] = candidate.score.total

    def assignment_for(matrix: list[list[float]]) -> _KnownLoadAssignment:
        selected_indices = tuple(
            sorted(
                (
                    candidate_by_pair[(row, column)]
                    for row, column in enumerate(_maximum_weight_assignment(matrix))
                    if (row, column) in candidate_by_pair
                    and matrix[row][column] > 0.0
                ),
                key=lambda index: _candidate_stable_key(candidates[index]),
            )
        )
        return _KnownLoadAssignment(
            candidate_indices=selected_indices,
            total_score=sum(
                candidates[index].score.total for index in selected_indices
            ),
            total_offset_seconds=sum(
                abs(candidates[index].score.time_offset_seconds)
                for index in selected_indices
            ),
        )

    best = assignment_for(weights)
    alternatives = [best]
    for index in best.candidate_indices:
        candidate = candidates[index]
        matrix = [list(row) for row in weights]
        row = edge_position[candidate.edge_index]
        column = event_position[candidate.event_index]
        matrix[row][column] = 0.0
        alternatives.append(assignment_for(matrix))
    return _best_known_load_assignments(alternatives, candidates)


def _maximum_weight_assignment(weights: list[list[float]]) -> list[int]:
    """Solve a square maximum-weight assignment with deterministic ordering."""
    size = len(weights)
    if not size:
        return []
    maximum = max(max(row) for row in weights)
    costs = [[maximum - weight for weight in row] for row in weights]
    u = [0.0] * (size + 1)
    v = [0.0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    for row in range(1, size + 1):
        p[0] = row
        column = 0
        min_cost = [float("inf")] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[column] = True
            assigned_row = p[column]
            delta = float("inf")
            next_column = 0
            for candidate_column in range(1, size + 1):
                if used[candidate_column]:
                    continue
                reduced_cost = (
                    costs[assigned_row - 1][candidate_column - 1]
                    - u[assigned_row]
                    - v[candidate_column]
                )
                if reduced_cost < min_cost[candidate_column]:
                    min_cost[candidate_column] = reduced_cost
                    way[candidate_column] = column
                if min_cost[candidate_column] < delta:
                    delta = min_cost[candidate_column]
                    next_column = candidate_column
            for candidate_column in range(size + 1):
                if used[candidate_column]:
                    u[p[candidate_column]] += delta
                    v[candidate_column] -= delta
                else:
                    min_cost[candidate_column] -= delta
            column = next_column
            if p[column] == 0:
                break
        while True:
            previous_column = way[column]
            p[column] = p[previous_column]
            column = previous_column
            if column == 0:
                break
    assignment = [0] * size
    for column in range(1, size + 1):
        assignment[p[column] - 1] = column - 1
    return assignment


def _extend_known_load_assignment(
    assignment: _KnownLoadAssignment,
    candidate_index: int,
    candidates: list[_KnownLoadCandidate],
) -> _KnownLoadAssignment:
    indices = tuple(
        sorted(
            (*assignment.candidate_indices, candidate_index),
            key=lambda index: _candidate_stable_key(candidates[index]),
        )
    )
    candidate = candidates[candidate_index]
    return _KnownLoadAssignment(
        indices,
        assignment.total_score + candidate.score.total,
        assignment.total_offset_seconds + abs(candidate.score.time_offset_seconds),
    )


def _best_known_load_assignments(
    assignments: Iterable[_KnownLoadAssignment],
    candidates: list[_KnownLoadCandidate],
) -> tuple[_KnownLoadAssignment, ...]:
    unique = {assignment.candidate_indices: assignment for assignment in assignments}
    return tuple(
        sorted(
            unique.values(),
            key=lambda assignment: _known_load_assignment_sort_key(
                assignment, candidates
            ),
        )[:2]
    )


def _known_load_assignment_sort_key(
    assignment: _KnownLoadAssignment,
    candidates: list[_KnownLoadCandidate],
) -> tuple[float, int, float, tuple[tuple[int, int], ...]]:
    stable_pairs = tuple(
        _candidate_stable_key(candidates[index])
        for index in assignment.candidate_indices
    )
    return (
        -assignment.total_score,
        -len(assignment.candidate_indices),
        assignment.total_offset_seconds,
        stable_pairs,
    )


def _candidate_selection_key(
    candidate: _KnownLoadCandidate,
) -> tuple[float, float, int, int]:
    return (
        -candidate.score.total,
        abs(candidate.score.time_offset_seconds),
        candidate.edge_index,
        candidate.event_index,
    )


def _candidate_stable_key(candidate: _KnownLoadCandidate) -> tuple[int, int]:
    return candidate.edge_index, candidate.event_index


def _compound_known_load_matches(
    edges: Iterable[NilmEdge],
    events: Iterable[CircuitEvent],
    *,
    excluded_edge_indices: set[int],
    excluded_event_indices: set[int],
    time_window_seconds: float,
    magnitude_tolerance: float,
    residual_min_delta_w: float,
    topology_by_circuit: Mapping[str, KnownLoadTopology],
) -> list[tuple[int, tuple[int, ...], KnownLoadMatch]]:
    """Return the best unambiguous two/three-event explanation per edge."""
    events = tuple(events)
    matches: list[tuple[int, tuple[int, ...], KnownLoadMatch]] = []
    for edge_index, edge in enumerate(edges):
        if edge_index in excluded_edge_indices or edge.origin != "aggregate":
            continue
        compatible: list[
            tuple[int, CircuitEvent, KnownEventPowerEstimate, float, float, str]
        ] = []
        for event_index, event in enumerate(events):
            if event_index in excluded_event_indices or event.event_type not in {
                EventType.START,
                EventType.STOP,
                EventType.POWER_TRANSITION,
            }:
                continue
            estimate = _event_power_estimate(event)
            if estimate is None:
                continue
            direction = (
                "on"
                if event.event_type is EventType.START
                or estimate.signed_delta_w is not None
                and estimate.signed_delta_w > 0.0
                else "off"
            )
            if edge.direction != direction:
                continue
            time_distance, time_offset = _known_event_time_distance(
                event,
                edge.timestamp,
            )
            if time_distance > time_window_seconds:
                continue
            topology_status = evaluate_known_load_topology(
                edge,
                topology_by_circuit.get(event.circuit_id, KnownLoadTopology()),
            )
            if topology_status in {"topology_mismatch", "leg_mismatch"}:
                continue
            compatible.append(
                (
                    event_index,
                    event,
                    estimate,
                    time_distance,
                    time_offset,
                    topology_status,
                )
            )
        compatible.sort(key=lambda item: (item[3], item[0]))
        compatible = compatible[:8]
        choices: list[tuple[float, tuple[Any, ...]]] = []
        for group_size in (2, 3):
            for group in combinations(compatible, group_size):
                known_circuit_ids = tuple(item[1].circuit_id for item in group)
                if len(set(known_circuit_ids)) != len(known_circuit_ids):
                    continue
                signed_delta_w = sum(
                    item[2].signed_delta_w
                    if item[2].signed_delta_w is not None
                    else item[2].magnitude_w
                    if item[1].event_type is EventType.START
                    else -item[2].magnitude_w
                    for item in group
                )
                known_power_w = abs(signed_delta_w)
                if known_power_w <= 0.0:
                    continue
                magnitude_ratio = (
                    abs(abs(edge.delta_w) - known_power_w) / known_power_w
                )
                if magnitude_ratio > magnitude_tolerance:
                    continue
                magnitude_score = (
                    1.0
                    if magnitude_tolerance == 0.0 and magnitude_ratio == 0.0
                    else max(0.0, 1.0 - magnitude_ratio / magnitude_tolerance)
                    if magnitude_tolerance > 0.0
                    else 0.0
                )
                time_score = sum(
                    1.0
                    if time_window_seconds == 0.0 and item[3] == 0.0
                    else max(0.0, 1.0 - item[3] / time_window_seconds)
                    if time_window_seconds > 0.0
                    else 0.0
                    for item in group
                ) / len(group)
                topology_score = sum(
                    _known_load_topology_score(item[5]) for item in group
                ) / len(group)
                score = (
                    KNOWN_LOAD_MAGNITUDE_WEIGHT * magnitude_score
                    + KNOWN_LOAD_TIME_WEIGHT * time_score
                    + KNOWN_LOAD_TOPOLOGY_WEIGHT * topology_score
                )
                choices.append((score, group))
        if not choices:
            continue
        choices.sort(
            key=lambda item: (
                -item[0],
                tuple(candidate[0] for candidate in item[1]),
            )
        )
        if (
            len(choices) > 1
            and choices[0][0] - choices[1][0]
            <= KNOWN_LOAD_ASSIGNMENT_AMBIGUITY_MARGIN
        ):
            continue
        score, group = choices[0]
        known_circuit_ids = tuple(item[1].circuit_id for item in group)
        signed_delta_w = sum(
            item[2].signed_delta_w
            if item[2].signed_delta_w is not None
            else item[2].magnitude_w
            if item[1].event_type is EventType.START
            else -item[2].magnitude_w
            for item in group
        )
        residual_delta_w = edge.delta_w - signed_delta_w
        residual_edge = _known_load_residual_edge(
            edge,
            residual_delta_w,
            known_circuit_ids=known_circuit_ids,
            known_events=tuple(item[1] for item in group),
            residual_min_delta_w=residual_min_delta_w,
        )
        topology_statuses = tuple(item[5] for item in group)
        match = KnownLoadMatch(
            edge=edge,
            known_circuit_id=known_circuit_ids[0],
            known_circuit_ids=known_circuit_ids,
            confidence=score,
            known_power_w=abs(signed_delta_w),
            event_type=group[0][1].event_type,
            event_timestamp=min(item[1].timestamp for item in group),
            power_source="compound",
            time_distance_seconds=max(item[3] for item in group),
            magnitude_ratio=abs(abs(edge.delta_w) - abs(signed_delta_w))
            / abs(signed_delta_w),
            topology_compatible=(
                True
                if all(status == "consistent" for status in topology_statuses)
                else None
            ),
            topology_score=sum(
                _known_load_topology_score(status) for status in topology_statuses
            ) / len(topology_statuses),
            explained_delta_w=signed_delta_w,
            residual_delta_w=residual_delta_w,
            residual_edge=residual_edge,
            selection_method="compound",
            time_offset_seconds=sum(item[4] for item in group) / len(group),
            magnitude_score=(
                1.0
                if abs(edge.delta_w) == abs(signed_delta_w)
                else max(
                    0.0,
                    1.0
                    - (
                        abs(abs(edge.delta_w) - abs(signed_delta_w))
                        / abs(signed_delta_w)
                    )
                    / magnitude_tolerance,
                )
            ),
            time_score=sum(
                1.0
                if time_window_seconds == 0.0 and item[3] == 0.0
                else max(0.0, 1.0 - item[3] / time_window_seconds)
                if time_window_seconds > 0.0
                else 0.0
                for item in group
            ) / len(group),
            topology_status=(
                "consistent"
                if all(status == "consistent" for status in topology_statuses)
                else "compound_unknown_topology"
            ),
            known_power_source="compound",
            known_transition_delta_w=signed_delta_w,
            power_match_confidence=(
                1.0
                if abs(edge.delta_w) == abs(signed_delta_w)
                else max(
                    0.0,
                    1.0
                    - (
                        abs(abs(edge.delta_w) - abs(signed_delta_w))
                        / abs(signed_delta_w)
                    )
                    / magnitude_tolerance,
                )
            ),
            selection_status="candidate",
            time_offsets_seconds=tuple(float(item[4]) for item in group),
            topology_statuses=topology_statuses,
        )
        event_indices = tuple(item[0] for item in group)
        matches.append((edge_index, event_indices, match))
    return matches


def attribute_known_loads(
    aggregate_edges: Iterable[NilmEdge],
    known_events: Iterable[CircuitEvent],
    time_window: timedelta = timedelta(seconds=15),
    watt_tolerance_ratio: float = 0.25,
    residual_min_delta_w: float = 100.0,
    topology_by_circuit: Mapping[str, KnownLoadTopology] | None = None,
) -> NilmMaskResult:
    """Attribute aggregate edges to known circuit events and retain residuals."""

    edges = list(aggregate_edges)
    events = list(known_events)
    candidates: list[_KnownLoadCandidate] = []
    rejected_topology_candidates: list[tuple[int, int, KnownLoadMatch]] = []
    time_window_seconds = max(time_window.total_seconds(), 0.0)
    magnitude_tolerance = max(float(watt_tolerance_ratio), 0.0)
    topology_by_circuit = topology_by_circuit or {}

    for edge_index, edge in enumerate(edges):
        if edge.origin != "aggregate":
            continue
        for event_index, event in enumerate(events):
            if event.event_type not in {
                EventType.START,
                EventType.STOP,
                EventType.POWER_TRANSITION,
            }:
                continue
            estimate = _event_power_estimate(event)
            if estimate is None:
                continue
            event_direction = (
                "on"
                if event.event_type is EventType.START
                or estimate.signed_delta_w is not None
                and estimate.signed_delta_w > 0.0
                else "off"
            )
            if edge.direction != event_direction:
                continue
            time_distance_seconds, time_offset_seconds = _known_event_time_distance(
                event, edge.timestamp
            )
            if time_distance_seconds > time_window_seconds:
                continue
            known_watts = estimate.magnitude_w
            power_source = estimate.source

            ratio = abs(abs(edge.delta_w) - known_watts) / known_watts
            if ratio > magnitude_tolerance:
                continue

            magnitude_score = (
                1.0
                if magnitude_tolerance == 0.0 and ratio == 0.0
                else max(0.0, 1.0 - (ratio / magnitude_tolerance))
                if magnitude_tolerance > 0.0
                else 0.0
            )
            time_score = (
                1.0
                if time_window_seconds == 0.0 and time_distance_seconds == 0.0
                else max(0.0, 1.0 - (time_distance_seconds / time_window_seconds))
                if time_window_seconds > 0.0
                else 0.0
            )
            topology_status = evaluate_known_load_topology(
                edge,
                topology_by_circuit.get(event.circuit_id, KnownLoadTopology()),
            )
            topology_score = _known_load_topology_score(topology_status)
            score = KnownLoadCandidateScore(
                total=(
                    KNOWN_LOAD_MAGNITUDE_WEIGHT * magnitude_score
                    + KNOWN_LOAD_TIME_WEIGHT * time_score
                    + KNOWN_LOAD_TOPOLOGY_WEIGHT * topology_score
                ),
                magnitude=magnitude_score,
                time=time_score,
                topology=topology_score,
                time_offset_seconds=time_offset_seconds,
                topology_status=topology_status,
            )
            signed_known_watts = (
                estimate.signed_delta_w
                if estimate.signed_delta_w is not None
                else known_watts
                if event.event_type is EventType.START
                else -known_watts
            )
            residual_delta_w = edge.delta_w - signed_known_watts
            if not isclose(
                edge.delta_w,
                signed_known_watts + residual_delta_w,
                rel_tol=0.0,
                abs_tol=1e-6,
            ):
                raise ValueError("Known-load attribution must conserve real power.")
            eligible = topology_status not in {"topology_mismatch", "leg_mismatch"}
            residual_edge = (
                _known_load_residual_edge(
                    edge,
                    residual_delta_w,
                    known_circuit_ids=(event.circuit_id,),
                    known_events=(event,),
                    residual_min_delta_w=residual_min_delta_w,
                )
                if eligible
                else None
            )
            match = KnownLoadMatch(
                edge=edge,
                known_circuit_id=event.circuit_id,
                confidence=score.total,
                known_power_w=known_watts,
                event_type=event.event_type,
                event_timestamp=event.timestamp,
                power_source=power_source,
                time_distance_seconds=time_distance_seconds,
                magnitude_ratio=ratio,
                topology_compatible=(
                    True
                    if topology_status == "consistent"
                    else False
                    if not eligible
                    else None
                ),
                topology_score=score.topology,
                explained_delta_w=signed_known_watts,
                residual_delta_w=residual_delta_w,
                residual_edge=residual_edge,
                selection_method=(
                    "global_assignment" if eligible else "topology_rejected"
                ),
                time_offset_seconds=score.time_offset_seconds,
                magnitude_score=score.magnitude,
                time_score=score.time,
                topology_status=score.topology_status,
                known_power_source=estimate.source,
                known_transition_delta_w=estimate.signed_delta_w,
                known_transition_spread_w=estimate.transition_spread_w,
                transition_timing_uncertainty_s=(
                    estimate.transition_timing_uncertainty_s
                ),
                power_match_confidence=score.magnitude,
                selection_status=("candidate" if eligible else "rejected_topology"),
                known_circuit_ids=(event.circuit_id,),
            )
            if eligible:
                candidates.append(
                    _KnownLoadCandidate(edge_index, event_index, match, score)
                )
            else:
                rejected_topology_candidates.append((edge_index, event_index, match))

    compound_matches = _compound_known_load_matches(
        edges,
        events,
        excluded_edge_indices=set(),
        excluded_event_indices=set(),
        time_window_seconds=time_window_seconds,
        magnitude_tolerance=magnitude_tolerance,
        residual_min_delta_w=residual_min_delta_w,
        topology_by_circuit=topology_by_circuit,
    )
    if compound_matches:
        attribution_candidates = [
            _KnownLoadAttributionCandidate(
                edge_index=candidate.edge_index,
                event_indices=(candidate.event_index,),
                match=candidate.match,
                score=candidate.score.total,
                time_offset_seconds=candidate.score.time_offset_seconds,
            )
            for candidate in candidates
        ]
        attribution_candidates.extend(
            _KnownLoadAttributionCandidate(
                edge_index=edge_index,
                event_indices=event_indices,
                match=match,
                score=match.confidence,
                time_offset_seconds=float(match.time_offset_seconds or 0.0),
            )
            for edge_index, event_indices, match in compound_matches
        )
        selected_attribution_indices, ambiguous_edge_indices = (
            _select_known_load_attribution_candidates(attribution_candidates)
        )
        selected_attributions = sorted(
            (attribution_candidates[index] for index in selected_attribution_indices),
            key=lambda candidate: (candidate.edge_index, candidate.event_indices),
        )
    else:
        selected_candidate_indices, ambiguous_edge_indices = (
            _select_known_load_candidates(candidates)
        )
        selected_attributions = [
            _KnownLoadAttributionCandidate(
                edge_index=candidate.edge_index,
                event_indices=(candidate.event_index,),
                match=candidate.match,
                score=candidate.score.total,
                time_offset_seconds=candidate.score.time_offset_seconds,
            )
            for candidate in sorted(
                (candidates[index] for index in selected_candidate_indices),
                key=lambda candidate: (candidate.edge_index, candidate.event_index),
            )
        ]
    matched_edge_indices = {
        candidate.edge_index for candidate in selected_attributions
    }
    matched_event_indices = {
        event_index
        for candidate in selected_attributions
        for event_index in candidate.event_indices
    }
    matches_by_edge_index = {
        candidate.edge_index: replace(candidate.match, selection_status="matched")
        for candidate in selected_attributions
    }
    matched_edges = tuple(
        matches_by_edge_index[index] for index in sorted(matches_by_edge_index)
    )
    accepted_unmatched_edges = tuple(
        edge for index, edge in enumerate(edges) if index not in matched_edge_indices
    )
    residual_edges = tuple(
        match.residual_edge
        for match in matched_edges
        if match.residual_edge is not None
    )
    strongest_rejections_by_event: dict[int, tuple[int, int, KnownLoadMatch]] = {}
    for edge_index, event_index, match in rejected_topology_candidates:
        if edge_index in matched_edge_indices or event_index in matched_event_indices:
            continue
        existing = strongest_rejections_by_event.get(event_index)
        candidate_key = (
            -float(match.power_match_confidence or 0.0),
            float(match.time_distance_seconds or 0.0),
            edge_index,
            event_index,
        )
        if existing is None or candidate_key < (
            -float(existing[2].power_match_confidence or 0.0),
            float(existing[2].time_distance_seconds or 0.0),
            existing[0],
            existing[1],
        ):
            strongest_rejections_by_event[event_index] = (
                edge_index,
                event_index,
                match,
            )

    return NilmMaskResult(
        matched_edges,
        accepted_unmatched_edges + residual_edges,
        residual_edges,
        len(ambiguous_edge_indices),
        tuple(
            match
            for _edge_index, _event_index, match in sorted(
                strongest_rejections_by_event.values(),
                key=lambda item: (item[1], item[0]),
            )
        ),
        tuple(
            _nilm_edge_id(edges[index])
            for index in sorted(ambiguous_edge_indices)
        ),
    )


def mask_known_loads(
    aggregate_edges: Iterable[NilmEdge],
    known_events: Iterable[CircuitEvent],
    time_window: timedelta = timedelta(seconds=15),
    watt_tolerance_ratio: float = 0.25,
) -> NilmMaskResult:
    """Compatibility wrapper for direct known-load attribution."""

    return attribute_known_loads(
        aggregate_edges,
        known_events,
        time_window=time_window,
        watt_tolerance_ratio=watt_tolerance_ratio,
    )


def known_load_attribution_records(
    aggregate_edges: Iterable[NilmEdge],
    result: NilmMaskResult,
) -> tuple[NilmKnownLoadAttributionRecord, ...]:
    """Build immutable provenance rows for aggregate edges actually evaluated.

    This is intentionally a pure projection of an existing masking decision. It
    never participates in candidate selection, so persisted explanations cannot
    alter pairing, scoring, or residual behavior.
    """

    edges_by_id = {
        _nilm_edge_id(edge): edge
        for edge in aggregate_edges
        if edge.origin == "aggregate"
    }
    matches_by_edge_id = {
        _nilm_edge_id(match.edge): match for match in result.matched_edges
    }
    rejections_by_edge_id: dict[str, list[KnownLoadMatch]] = defaultdict(list)
    for match in result.rejected_topology_candidates:
        rejections_by_edge_id[_nilm_edge_id(match.edge)].append(match)
    ambiguous_edge_ids = set(result.ambiguous_edge_ids)
    records: list[NilmKnownLoadAttributionRecord] = []
    for aggregate_edge_id, edge in sorted(
        edges_by_id.items(),
        key=lambda item: (item[1].timestamp, item[0]),
        reverse=True,
    ):
        match = matches_by_edge_id.get(aggregate_edge_id)
        rejections = _known_load_rejection_summaries(
            rejections_by_edge_id.get(aggregate_edge_id, ())
        )
        if match is not None:
            try:
                explained_delta_w = float(match.explained_delta_w)
                residual_delta_w = float(match.residual_delta_w)
            except (TypeError, ValueError):
                match = None
            else:
                if not isclose(
                    edge.delta_w,
                    explained_delta_w + residual_delta_w,
                    rel_tol=0.0,
                    abs_tol=1e-6,
                ):
                    # Never turn incomplete compatibility data into a false
                    # attribution. The conservative record below retains the
                    # aggregate edge as unexplained instead.
                    match = None
        if match is not None:
            known_circuit_ids = tuple(
                dict.fromkeys(match.known_circuit_ids or (match.known_circuit_id,))
            )
            record = NilmKnownLoadAttributionRecord(
                attribution_id=_nilm_known_load_attribution_id(aggregate_edge_id),
                timestamp=edge.timestamp,
                aggregate_edge_id=aggregate_edge_id,
                aggregate_delta_w=float(edge.delta_w),
                explained_delta_w=explained_delta_w,
                residual_delta_w=residual_delta_w,
                known_circuit_ids=known_circuit_ids,
                selection_method=match.selection_method,
                compound=(
                    len(known_circuit_ids) > 1
                    or match.selection_method == "compound"
                ),
                magnitude_score=match.magnitude_score,
                time_score=match.time_score,
                topology_score=match.topology_score,
                total_score=match.confidence,
                time_offsets_s=_known_load_attribution_time_offsets(match),
                topology_statuses=_known_load_attribution_topology_statuses(match),
                residual_edge_id=(
                    _nilm_edge_id(match.residual_edge)
                    if match.residual_edge is not None
                    else None
                ),
                ambiguity_status="matched",
                rejected_candidate_summaries=rejections,
                provenance_version=NILM_KNOWN_LOAD_ATTRIBUTION_PROVENANCE_VERSION,
                electrical_dimension_statuses=(
                    match.residual_edge.electrical_dimension_statuses
                    if match.residual_edge is not None
                    else ()
                ),
            )
        else:
            ambiguity_status = (
                "ambiguous"
                if aggregate_edge_id in ambiguous_edge_ids
                else "topology_rejected"
                if rejections
                else "unmatched"
            )
            topology_statuses = tuple(
                str(summary["topology_status"])
                for summary in rejections
                if summary.get("topology_status")
            ) or ("not_attributed",)
            record = NilmKnownLoadAttributionRecord(
                attribution_id=_nilm_known_load_attribution_id(aggregate_edge_id),
                timestamp=edge.timestamp,
                aggregate_edge_id=aggregate_edge_id,
                aggregate_delta_w=float(edge.delta_w),
                explained_delta_w=0.0,
                residual_delta_w=float(edge.delta_w),
                known_circuit_ids=(),
                selection_method="unattributed",
                compound=False,
                magnitude_score=None,
                time_score=None,
                topology_score=None,
                total_score=None,
                time_offsets_s=(),
                topology_statuses=topology_statuses,
                residual_edge_id=None,
                ambiguity_status=ambiguity_status,
                rejected_candidate_summaries=rejections,
                provenance_version=NILM_KNOWN_LOAD_ATTRIBUTION_PROVENANCE_VERSION,
            )
        records.append(record)
    return tuple(records)


def nilm_known_load_attribution_to_dict(
    record: NilmKnownLoadAttributionRecord,
) -> dict[str, Any]:
    """Return the JSON-safe persistence/read-model representation of a record."""

    payload = {
        "attribution_id": record.attribution_id,
        "timestamp": record.timestamp.isoformat(),
        "aggregate_edge_id": record.aggregate_edge_id,
        "aggregate_delta_w": record.aggregate_delta_w,
        "explained_delta_w": record.explained_delta_w,
        "residual_delta_w": record.residual_delta_w,
        "known_circuit_ids": list(record.known_circuit_ids),
        "selection_method": record.selection_method,
        "compound": record.compound,
        "magnitude_score": record.magnitude_score,
        "time_score": record.time_score,
        "topology_score": record.topology_score,
        "total_score": record.total_score,
        "time_offsets_s": list(record.time_offsets_s),
        "topology_statuses": list(record.topology_statuses),
        "residual_edge_id": record.residual_edge_id,
        "ambiguity_status": record.ambiguity_status,
        "rejected_candidate_summaries": [
            dict(summary) for summary in record.rejected_candidate_summaries
        ],
        "provenance_version": record.provenance_version,
    }
    if record.electrical_dimension_statuses:
        payload["electrical_dimension_statuses"] = dict(
            record.electrical_dimension_statuses
        )
    return payload


def _nilm_known_load_attribution_id(aggregate_edge_id: str) -> str:
    """Return a stable, opaque ID scoped to a deterministic aggregate edge."""

    fingerprint = sha256(aggregate_edge_id.encode("utf-8")).hexdigest()[:24]
    return f"nilm-known-load-attribution:v1|{fingerprint}"


def _known_load_attribution_time_offsets(
    match: KnownLoadMatch,
) -> tuple[float, ...]:
    """Return per-contributor offsets when a compound match retained them."""

    offsets: list[float] = []
    for value in match.time_offsets_seconds:
        try:
            offset = float(value)
        except (TypeError, ValueError):
            continue
        if isfinite(offset):
            offsets.append(offset)
    if offsets:
        return tuple(offsets)
    if match.time_offset_seconds is None:
        return ()
    try:
        offset = float(match.time_offset_seconds)
    except (TypeError, ValueError):
        return ()
    return (offset,) if isfinite(offset) else ()


def _known_load_attribution_topology_statuses(
    match: KnownLoadMatch,
) -> tuple[str, ...]:
    """Return individual topology outcomes, retaining legacy match support."""

    statuses = tuple(
        status
        for value in match.topology_statuses
        if (status := str(value or "").strip())
    )
    return statuses or (str(match.topology_status or "not_evaluated"),)


def _known_load_rejection_summaries(
    matches: Iterable[KnownLoadMatch],
) -> tuple[Mapping[str, Any], ...]:
    """Expose bounded rejection facts without presenting them as attribution."""

    ordered = sorted(
        matches,
        key=lambda match: (
            -float(match.confidence),
            float(match.time_distance_seconds or 0.0),
            match.known_circuit_id,
        ),
    )[:NILM_KNOWN_LOAD_ATTRIBUTION_MAX_REJECTED_CANDIDATES]
    return tuple(
        {
            "known_circuit_id": match.known_circuit_id,
            "topology_status": match.topology_status or "not_evaluated",
            "selection_status": match.selection_status or "rejected_topology",
        }
        for match in ordered
    )


def _known_load_residual_dimension(
    edge: NilmEdge,
    known_events: tuple[CircuitEvent, ...],
    *,
    dimension: str,
    attribute: str,
    convention: str,
) -> tuple[float | None, str]:
    """Subtract one optional additive dimension only from complete evidence."""

    aggregate_value = _nilm_number(getattr(edge, attribute))
    if aggregate_value is None:
        return None, "missing_aggregate"
    aggregate_status = _aggregate_electrical_dimension_status(edge, dimension)
    if aggregate_status != "measured":
        return None, aggregate_status

    known_values: list[float] = []
    known_statuses: list[str] = []
    for event in known_events:
        value, status = _known_event_electrical_dimension(
            event,
            edge.timestamp,
            dimension=dimension,
            convention=convention,
        )
        if value is not None and status == "measured":
            known_values.append(value)
        known_statuses.append(status)
    if len(known_values) != len(known_events):
        if len(known_events) > 1:
            return None, "partial_compound"
        return None, known_statuses[0] if known_statuses else "missing_known"
    return aggregate_value - sum(known_values), "measured_subtraction"


def _aggregate_electrical_dimension_status(edge: NilmEdge, dimension: str) -> str:
    """Return whether current aggregate evidence proves one dimension."""

    if edge.electrical_evidence_version != NILM_ELECTRICAL_EVIDENCE_VERSION:
        return "unsupported"
    status = dict(edge.electrical_dimension_statuses).get(dimension)
    if status == "measured":
        return "measured"
    if status == "missing":
        return "missing_aggregate"
    if status == "stale":
        return "stale_aggregate"
    if status == "misaligned":
        return "misaligned_aggregate"
    return "unsupported"


def _known_event_electrical_dimension(
    event: CircuitEvent,
    aggregate_timestamp: datetime,
    *,
    dimension: str,
    convention: str,
) -> tuple[float | None, str]:
    """Read one explicit direct-transition dimension without legacy fallback."""

    if _finite_event_feature_number(
        event, "transition_electrical_evidence_version"
    ) != float(NILM_ELECTRICAL_EVIDENCE_VERSION):
        return None, "missing_known"
    alignment_status = str(
        event.features.get(f"transition_{dimension}_alignment_status") or ""
    ).strip()
    if alignment_status == "stale":
        return None, "stale_known"
    if alignment_status == "misaligned":
        return None, "misaligned_known"
    if alignment_status != "aligned":
        return None, "missing_known"
    if (
        str(event.features.get(f"transition_{dimension}_convention") or "")
        != convention
    ):
        return None, "convention_incompatible"
    coverage = _finite_event_feature_number(event, f"transition_{dimension}_coverage")
    if coverage is None or coverage < 1.0:
        return None, "missing_known"
    value = _finite_event_feature_number(event, f"transition_delta_{dimension}")
    if value is None:
        return None, "missing_known"
    window_start = _event_feature_datetime(
        event, f"transition_{dimension}_window_start"
    )
    window_end = _event_feature_datetime(event, f"transition_{dimension}_window_end")
    support_oldest = _event_feature_datetime(
        event, f"transition_{dimension}_support_oldest"
    )
    support_newest = _event_feature_datetime(
        event, f"transition_{dimension}_support_newest"
    )
    if (
        window_start is None
        or window_end is None
        or support_oldest is None
        or support_newest is None
    ):
        return None, "missing_known"
    try:
        if (
            window_end < window_start
            or support_newest < support_oldest
            or not support_oldest <= window_start <= window_end <= support_newest
            or not window_start <= aggregate_timestamp <= window_end
        ):
            return None, "misaligned_known"
    except TypeError:
        return None, "misaligned_known"
    return value, "measured"


def _known_load_residual_edge(
    edge: NilmEdge,
    residual_delta_w: float,
    known_circuit_ids: tuple[str, ...],
    *,
    known_events: tuple[CircuitEvent, ...],
    residual_min_delta_w: float,
) -> NilmEdge | None:
    """Create a provenance-linked residual when it clears the configured floor."""

    threshold = (
        max(float(residual_min_delta_w), 0.0)
        if isfinite(float(residual_min_delta_w))
        else 100.0
    )
    if abs(residual_delta_w) < threshold:
        return None
    residual_var, var_status = _known_load_residual_dimension(
        edge,
        known_events,
        dimension="var",
        attribute="delta_var",
        convention=NILM_VAR_CONVENTION,
    )
    residual_leg_a, leg_a_status = _known_load_residual_dimension(
        edge,
        known_events,
        dimension="leg_a_w",
        attribute="leg_a_delta_w",
        convention=NILM_LEG_W_CONVENTION,
    )
    residual_leg_b, leg_b_status = _known_load_residual_dimension(
        edge,
        known_events,
        dimension="leg_b_w",
        attribute="leg_b_delta_w",
        convention=NILM_LEG_W_CONVENTION,
    )
    residual_va = (
        round(copysign(hypot(residual_delta_w, residual_var), residual_delta_w), 3)
        if residual_var is not None
        else None
    )
    residual_pf = (
        round(min(abs(residual_delta_w) / abs(residual_va), 1.0), 3)
        if residual_va not in {None, 0.0}
        else None
    )
    topology = (
        _split_phase_topology(residual_leg_a, residual_leg_b)
        if residual_leg_a is not None and residual_leg_b is not None
        else {
            "leg_balance_ratio": None,
            "dominant_leg": None,
            "split_phase_type": "unknown",
        }
    )
    statuses = [
        ("var", var_status),
        ("leg_a_w", leg_a_status),
        ("leg_b_w", leg_b_status),
    ]
    if residual_va is not None:
        statuses.append(("va", "recomputed"))
    if residual_pf is not None:
        statuses.append(("pf", "recomputed"))
    aggregate_statuses = dict(edge.electrical_dimension_statuses)
    has_measured_aggregate_dimension = any(
        aggregate_statuses.get(dimension) == "measured"
        for dimension in ("var", "leg_a_w", "leg_b_w")
    )
    return NilmEdge(
        timestamp=edge.timestamp,
        delta_w=residual_delta_w,
        delta_var=_round_optional(residual_var),
        delta_va=residual_va,
        delta_pf=residual_pf,
        direction="on" if residual_delta_w > 0 else "off",
        leg_a_delta_w=_round_optional(residual_leg_a),
        leg_b_delta_w=_round_optional(residual_leg_b),
        leg_balance_ratio=topology["leg_balance_ratio"],
        dominant_leg=topology["dominant_leg"],
        split_phase_type=topology["split_phase_type"],
        origin="known_load_residual",
        parent_edge_id=_nilm_edge_id(edge),
        explained_known_circuit_ids=known_circuit_ids,
        transition_kind=edge.transition_kind,
        electrical_evidence_version=(
            NILM_ELECTRICAL_EVIDENCE_VERSION
            if has_measured_aggregate_dimension
            else 0
        ),
        electrical_dimension_statuses=(
            tuple(statuses) if has_measured_aggregate_dimension else ()
        ),
    )


_CLUSTER_FEATURES: tuple[tuple[str, str, str, str], ...] = (
    ("delta_w", "delta_w", "watts_ratio", "watts_floor"),
    ("delta_var", "delta_var", "var_ratio", "var_floor"),
    ("delta_va", "delta_va", "va_ratio", "va_floor"),
    ("delta_pf", "delta_pf", "pf_ratio", "pf_floor"),
    ("leg_a", "leg_a_delta_w", "leg_watts_ratio", "leg_watts_floor"),
    ("leg_b", "leg_b_delta_w", "leg_watts_ratio", "leg_watts_floor"),
    ("balance", "leg_balance_ratio", "balance_ratio", "balance_floor"),
)
_MISSING_FEATURE_DISTANCE_PENALTY = 0.10


def cluster_recurring_signatures(edges: Iterable[NilmEdge]) -> list[NilmSignature]:
    """Cluster recurring edges without allowing transitive similarity bridges."""
    return [signature for signature, _ in recurring_signature_groups(edges)]


def recurring_signature_groups(
    edges: Iterable[NilmEdge],
) -> list[tuple[NilmSignature, tuple[NilmEdge, ...]]]:
    """Keep training membership available for independent history validation."""
    policy = NilmClusteringPolicy()
    clusters = _cluster_recurring_edges(
        edges,
        policy=policy,
        day_key=lambda value: value.astimezone(UTC).date(),
    )
    support = _cluster_on_off_support(clusters, policy=policy)
    signatures: list[tuple[NilmSignature, tuple[NilmEdge, ...]]] = []
    for cluster in clusters:
        if len(cluster.members) < policy.min_occurrences:
            continue
        signature = _signature_from_cluster(
            cluster,
            index=len(signatures) + 1,
            policy=policy,
            day_key=lambda value: value.astimezone(UTC).date(),
            paired_occurrence_count=support.get(id(cluster), (0, 0.0))[0],
            on_off_support=support.get(id(cluster), (0, 0.0))[1],
        )
        signatures.append((signature, tuple(cluster.members)))
    return signatures


def _cluster_recurring_edges(
    edges: Iterable[NilmEdge],
    *,
    policy: NilmClusteringPolicy,
    day_key: Callable[[datetime], date],
) -> tuple[_NilmEdgeCluster, ...]:
    """Return deterministic, topology-partitioned clusters for recurring edges."""
    del day_key  # The core remains timezone-free; callers use it when emitting data.
    ordered_edges = tuple(sorted(edges, key=_nilm_cluster_edge_key))
    edge_keys = {id(edge): _nilm_cluster_edge_key(edge) for edge in ordered_edges}
    edge_values = {
        id(edge): tuple(
            _nilm_cluster_feature_value(edge, attribute)
            for _name, attribute, _ratio_name, _floor_name in _CLUSTER_FEATURES
        )
        for edge in ordered_edges
    }
    edge_partitions = {
        id(edge): _nilm_cluster_partition(edge) for edge in ordered_edges
    }
    clusters = _assign_recurring_edges(
        ordered_edges,
        policy=policy,
        edge_values=edge_values,
        edge_partitions=edge_partitions,
        edge_keys=edge_keys,
    )
    previous_membership = _cluster_membership_key(clusters, edge_keys=edge_keys)
    for _ in range(policy.max_refinement_passes):
        refined = _refine_recurring_clusters(
            clusters,
            ordered_edges=ordered_edges,
            policy=policy,
            edge_values=edge_values,
            edge_partitions=edge_partitions,
            edge_keys=edge_keys,
        )
        membership = _cluster_membership_key(refined, edge_keys=edge_keys)
        clusters = refined
        if membership == previous_membership:
            break
        previous_membership = membership
    for cluster in clusters:
        cluster.feature_stats = _cluster_feature_stats_from_values(
            cluster.feature_values,
            total=len(cluster.members),
            include_mad=True,
        )
    return tuple(sorted(clusters, key=_nilm_cluster_sort_key))


def _assign_recurring_edges(
    edges: Iterable[NilmEdge],
    *,
    policy: NilmClusteringPolicy,
    edge_values: Mapping[int, tuple[float | None, ...]],
    edge_partitions: Mapping[int, tuple[str, str, str]],
    edge_keys: Mapping[int, tuple[Any, ...]],
) -> list[_NilmEdgeCluster]:
    by_partition: dict[tuple[str, str, str], list[_NilmEdgeCluster]] = {}
    for edge in edges:
        partition = edge_partitions[id(edge)]
        candidates = by_partition.setdefault(partition, [])
        fits = [
            (distance, cluster)
            for cluster in candidates
            if (
                distance := _cluster_fit_distance(
                    edge_values[id(edge)], cluster, policy=policy
                )
            )
            is not None
        ]
        fits.sort(key=lambda item: (item[0], _nilm_cluster_sort_key(item[1])))
        if not fits or _missing_feature_best_fit_is_ambiguous(
            edge_values[id(edge)],
            fits,
            policy=policy,
        ):
            candidates.append(
                _new_nilm_edge_cluster(
                    edge, edge_values=edge_values, edge_keys=edge_keys
                )
            )
            continue
        selected = fits[0][1]
        _add_edge_to_cluster(
            selected, edge, edge_values=edge_values, edge_keys=edge_keys
        )
    return [cluster for clusters in by_partition.values() for cluster in clusters]


def _refine_recurring_clusters(
    clusters: Iterable[_NilmEdgeCluster],
    *,
    ordered_edges: Iterable[NilmEdge],
    policy: NilmClusteringPolicy,
    edge_values: Mapping[int, tuple[float | None, ...]],
    edge_partitions: Mapping[int, tuple[str, str, str]],
    edge_keys: Mapping[int, tuple[Any, ...]],
) -> list[_NilmEdgeCluster]:
    """Reassign each edge once against the current robust descriptors.

    This intentionally works from the complete-link-safe initial assignment,
    rather than restarting first-fit clustering.  Removing an edge before its
    decision means it is judged against the descriptors established by the
    other observations, then added back only when it is a unique admissible
    fit.  The caller bounds how often this pass runs.
    """
    working: list[_NilmEdgeCluster] = []
    for cluster in clusters:
        feature_values = _cluster_feature_values(
            cluster.members, edge_values=edge_values
        )
        working.append(
            _NilmEdgeCluster(
                members=list(cluster.members),
                direction=cluster.direction,
                split_phase_type=cluster.split_phase_type,
                dominant_leg=cluster.dominant_leg,
                feature_stats={},
                feature_values=feature_values,
                first_edge_key=cluster.first_edge_key,
            )
        )
    cluster_by_edge = {
        id(edge): cluster for cluster in working for edge in cluster.members
    }
    for edge in ordered_edges:
        _remove_edge_from_cluster(
            working,
            cluster_by_edge.pop(id(edge)),
            edge,
            edge_values=edge_values,
            edge_keys=edge_keys,
        )
        partition = edge_partitions[id(edge)]
        candidates = [
            cluster
            for cluster in working
            if (
                cluster.direction,
                cluster.split_phase_type,
                cluster.dominant_leg,
            )
            == partition
        ]
        fits = [
            (distance, cluster)
            for cluster in candidates
            if (
                distance := _cluster_fit_distance(
                    edge_values[id(edge)], cluster, policy=policy
                )
            )
            is not None
        ]
        fits.sort(key=lambda item: (item[0], _nilm_cluster_sort_key(item[1])))
        if not fits or _missing_feature_best_fit_is_ambiguous(
            edge_values[id(edge)],
            fits,
            policy=policy,
        ):
            selected = _new_nilm_edge_cluster(
                edge, edge_values=edge_values, edge_keys=edge_keys
            )
            working.append(selected)
            cluster_by_edge[id(edge)] = selected
            continue
        selected = fits[0][1]
        _add_edge_to_cluster(
            selected, edge, edge_values=edge_values, edge_keys=edge_keys
        )
        cluster_by_edge[id(edge)] = selected
    return working


def _remove_edge_from_cluster(
    clusters: list[_NilmEdgeCluster],
    cluster: _NilmEdgeCluster,
    edge: NilmEdge,
    *,
    edge_values: Mapping[int, tuple[float | None, ...]],
    edge_keys: Mapping[int, tuple[Any, ...]],
) -> None:
    """Remove one exact working member and refresh only its cluster."""
    for member_index, member in enumerate(cluster.members):
        if member is not edge:
            continue
        del cluster.members[member_index]
        if cluster.members:
            for values, value in zip(
                cluster.feature_values, edge_values[id(edge)], strict=True
            ):
                if value is not None:
                    del values[bisect_left(values, value)]
            edge_key = edge_keys[id(edge)]
            if edge_key == cluster.first_edge_key:
                cluster.first_edge_key = min(
                    edge_keys[id(item)] for item in cluster.members
                )
        else:
            for index, candidate in enumerate(clusters):
                if candidate is cluster:
                    del clusters[index]
                    break
        return
    raise ValueError("NILM clustering refinement lost an edge")


def _new_nilm_edge_cluster(
    edge: NilmEdge,
    *,
    edge_values: Mapping[int, tuple[float | None, ...]],
    edge_keys: Mapping[int, tuple[Any, ...]],
) -> _NilmEdgeCluster:
    feature_values = _cluster_feature_values(
        (edge,), edge_values=edge_values
    )
    return _NilmEdgeCluster(
        members=[edge],
        direction=edge.direction,
        split_phase_type=_nilm_cluster_split_phase_type(edge),
        dominant_leg=_nilm_cluster_dominant_leg(edge),
        feature_stats={},
        feature_values=feature_values,
        first_edge_key=edge_keys[id(edge)],
    )


def _add_edge_to_cluster(
    cluster: _NilmEdgeCluster,
    edge: NilmEdge,
    *,
    edge_values: Mapping[int, tuple[float | None, ...]],
    edge_keys: Mapping[int, tuple[Any, ...]],
) -> None:
    cluster.members.append(edge)
    for values, value in zip(
        cluster.feature_values, edge_values[id(edge)], strict=True
    ):
        if value is not None:
            insort(values, value)
    cluster.first_edge_key = min(cluster.first_edge_key, edge_keys[id(edge)])


def _nilm_cluster_partition(edge: NilmEdge) -> tuple[str, str, str]:
    split_phase_type = _nilm_cluster_split_phase_type(edge)
    dominant_leg = _nilm_cluster_dominant_leg(edge)
    return edge.direction, split_phase_type, dominant_leg


def _nilm_cluster_split_phase_type(edge: NilmEdge) -> str:
    value = str(edge.split_phase_type or "unknown").strip().casefold()
    return value or "unknown"


def _nilm_cluster_dominant_leg(edge: NilmEdge) -> str:
    split_phase_type = _nilm_cluster_split_phase_type(edge)
    if split_phase_type in {"unknown", "missing_leg_data"}:
        return split_phase_type
    return str(edge.dominant_leg or "unknown").strip().casefold() or "unknown"


def _cluster_fit_distance(
    edge_values: tuple[float | None, ...],
    cluster: _NilmEdgeCluster,
    *,
    policy: NilmClusteringPolicy,
) -> float | None:
    distances: list[float] = []
    for value, cluster_values, (
        _name,
        _attribute,
        ratio_name,
        floor_name,
    ) in zip(
        edge_values, cluster.feature_values, _CLUSTER_FEATURES, strict=True
    ):
        if value is None:
            if cluster_values:
                distances.append(_MISSING_FEATURE_DISTANCE_PENALTY)
            continue
        if not cluster_values:
            distances.append(_MISSING_FEATURE_DISTANCE_PENALTY)
            continue
        center = _median_of_sorted(cluster_values)
        ratio = getattr(policy, ratio_name)
        floor = getattr(policy, floor_name)
        tolerance = max(floor, ratio * max(abs(value), abs(center)))
        distance = abs(value - center) / tolerance
        if distance > policy.max_centroid_distance:
            return None
        projected_minimum = min(cluster_values[0], value)
        projected_maximum = max(cluster_values[-1], value)
        complete_link_tolerance = max(
            floor,
            ratio * max(abs(projected_minimum), abs(projected_maximum)),
        )
        complete_link_distance = (
            abs(projected_minimum - projected_maximum) / complete_link_tolerance
        )
        if complete_link_distance > policy.max_complete_link_distance:
            return None
        distances.append(distance)
    return sum(distances) / len(distances) if distances else None


def _missing_feature_best_fit_is_ambiguous(
    edge_values: tuple[float | None, ...],
    fits: list[tuple[float, _NilmEdgeCluster]],
    *,
    policy: NilmClusteringPolicy,
) -> bool:
    if len(fits) < 2 or fits[1][0] - fits[0][0] > policy.ambiguous_best_fit_margin:
        return False
    first = fits[0][1]
    second = fits[1][1]
    for value, first_values, second_values, (
        _name,
        _attribute,
        ratio_name,
        floor_name,
    ) in zip(
        edge_values[1:],
        first.feature_values[1:],
        second.feature_values[1:],
        _CLUSTER_FEATURES[1:],
        strict=True,
    ):
        if value is not None:
            continue
        if not first_values or not second_values:
            continue
        first_value = _median_of_sorted(first_values)
        second_value = _median_of_sorted(second_values)
        tolerance = max(
            getattr(policy, floor_name),
            getattr(policy, ratio_name) * max(abs(first_value), abs(second_value)),
        )
        if abs(first_value - second_value) / tolerance > policy.max_centroid_distance:
            return True
    return False


def _cluster_feature_values(
    edges: Iterable[NilmEdge],
    *,
    edge_values: Mapping[int, tuple[float | None, ...]],
) -> tuple[list[float], ...]:
    members = tuple(edges)
    return tuple(
        sorted(
            value
            for edge in members
            if (value := edge_values[id(edge)][index]) is not None
        )
        for index in range(len(_CLUSTER_FEATURES))
    )


def _cluster_feature_stats_from_values(
    values_by_feature: tuple[list[float], ...],
    *,
    total: int,
    include_mad: bool = False,
) -> dict[str, _NilmFeatureStats]:
    stats: dict[str, _NilmFeatureStats] = {}
    for values, (name, _attribute, _ratio_name, _floor_name) in zip(
        values_by_feature, _CLUSTER_FEATURES, strict=True
    ):
        if not values:
            stats[name] = _NilmFeatureStats(0, None, None, None, None, 0.0)
            continue
        center = _median_of_sorted(values)
        stats[name] = _NilmFeatureStats(
            count=len(values),
            median=center,
            mad=(
                float(median(abs(value - center) for value in values))
                if include_mad
                else None
            ),
            minimum=values[0],
            maximum=values[-1],
            coverage=len(values) / total if total else 0.0,
        )
    return stats


def _median_of_sorted(values: list[float]) -> float:
    middle = len(values) // 2
    if len(values) % 2:
        return float(values[middle])
    return float((values[middle - 1] + values[middle]) / 2.0)


def _nilm_cluster_feature_value(edge: NilmEdge, attribute: str) -> float | None:
    value = _nilm_number(getattr(edge, attribute))
    return value if value is not None and isfinite(value) else None


def _nilm_normalized_feature_distance(
    first: float,
    second: float,
    *,
    ratio: float,
    floor: float,
) -> float:
    tolerance = max(floor, ratio * max(abs(first), abs(second)))
    return abs(first - second) / tolerance


def _nilm_cluster_edge_key(edge: NilmEdge) -> tuple[Any, ...]:
    return (
        *_nilm_cluster_partition(edge),
        abs(edge.delta_w),
        edge.delta_w,
        _optional_sort_key(edge.delta_var),
        _optional_sort_key(edge.delta_va),
        _optional_sort_key(edge.delta_pf),
        _optional_sort_key(edge.leg_a_delta_w),
        _optional_sort_key(edge.leg_b_delta_w),
        _optional_sort_key(edge.leg_balance_ratio),
        edge.timestamp,
        edge.origin,
        edge.parent_edge_id or "",
    )


def _nilm_cluster_sort_key(cluster: _NilmEdgeCluster) -> tuple[Any, ...]:
    return (
        cluster.direction,
        cluster.split_phase_type,
        cluster.dominant_leg,
        *(
            _optional_sort_key(_median_of_sorted(values) if values else None)
            for values in cluster.feature_values[:4]
        ),
        cluster.first_edge_key,
    )


def _cluster_membership_key(
    clusters: Iterable[_NilmEdgeCluster],
    *,
    edge_keys: Mapping[int, tuple[Any, ...]],
) -> tuple[tuple[tuple[Any, ...], ...], ...]:
    return tuple(
        tuple(
            edge_keys[id(edge)]
            for edge in sorted(cluster.members, key=lambda item: edge_keys[id(item)])
        )
        for cluster in sorted(clusters, key=_nilm_cluster_sort_key)
    )


def _cluster_on_off_support(
    clusters: tuple[_NilmEdgeCluster, ...],
    *,
    policy: NilmClusteringPolicy,
) -> dict[int, tuple[int, float]]:
    support: dict[int, tuple[int, float]] = {}
    available_stops: dict[int, list[datetime]] = {}
    min_duration = timedelta(seconds=30)
    off_clusters = [cluster for cluster in clusters if cluster.direction == "off"]
    for on_cluster in clusters:
        if on_cluster.direction != "on":
            continue
        candidates = [
            (distance, off_cluster)
            for off_cluster in off_clusters
            if (distance := _opposite_cluster_distance(on_cluster, off_cluster, policy))
            is not None
        ]
        candidates.sort(key=lambda item: (item[0], _nilm_cluster_sort_key(item[1])))
        if not candidates or (
            len(candidates) > 1
            and candidates[1][0] - candidates[0][0] <= policy.ambiguous_best_fit_margin
        ):
            continue
        _, off_cluster = candidates[0]
        # Support uses only timestamps. Match the oldest eligible start in
        # one pass, keeping unused stops for other compatible ON clusters.
        stops = available_stops.get(id(off_cluster))
        if stops is None:
            stops = sorted(edge.timestamp for edge in off_cluster.members)
        starts = iter(sorted(edge.timestamp for edge in on_cluster.members))
        start = next(starts, None)
        remaining: list[datetime] = []
        for stop in stops:
            while start is not None and stop - start > NILM_SESSION_MAX_DURATION:
                start = next(starts, None)
            if start is None or stop - start < min_duration:
                remaining.append(stop)
            else:
                start = next(starts, None)
        available_stops[id(off_cluster)] = remaining
        pairs = len(stops) - len(remaining)
        if not pairs:
            continue
        on_support = (2.0 * pairs) / (
            len(on_cluster.members) + len(off_cluster.members)
        )
        support[id(on_cluster)] = (pairs, on_support)
        support[id(off_cluster)] = (pairs, on_support)
    return support


def _opposite_cluster_distance(
    on_cluster: _NilmEdgeCluster,
    off_cluster: _NilmEdgeCluster,
    policy: NilmClusteringPolicy,
) -> float | None:
    if (
        on_cluster.split_phase_type != off_cluster.split_phase_type
        or on_cluster.dominant_leg != off_cluster.dominant_leg
    ):
        return None
    distances: list[float] = []
    for name, _attribute, ratio_name, floor_name in _CLUSTER_FEATURES:
        on_value = on_cluster.feature_stats[name].median
        off_value = off_cluster.feature_stats[name].median
        if on_value is None or off_value is None:
            if on_value is not None or off_value is not None:
                distances.append(_MISSING_FEATURE_DISTANCE_PENALTY)
            continue
        distance = _nilm_normalized_feature_distance(
            abs(on_value),
            abs(off_value),
            ratio=getattr(policy, ratio_name),
            floor=getattr(policy, floor_name),
        )
        if distance > policy.max_centroid_distance:
            return None
        distances.append(distance)
    return sum(distances) / len(distances) if distances else None


def _signature_from_cluster(
    cluster: _NilmEdgeCluster,
    *,
    index: int,
    policy: NilmClusteringPolicy,
    day_key: Callable[[datetime], date],
    paired_occurrence_count: int,
    on_off_support: float,
) -> NilmSignature:
    stats = cluster.feature_stats
    members = tuple(cluster.members)
    day_count = len({day_key(edge.timestamp) for edge in members})
    span_seconds = (
        (
            max(edge.timestamp for edge in members)
            - min(edge.timestamp for edge in members)
        ).total_seconds()
        if len(members) > 1
        else 0.0
    )
    radii = [
        _nilm_normalized_feature_distance(
            feature.minimum,
            feature.maximum,
            ratio=getattr(policy, ratio_name),
            floor=getattr(policy, floor_name),
        )
        for name, _attribute, ratio_name, floor_name in _CLUSTER_FEATURES
        if (feature := stats[name]).minimum is not None and feature.maximum is not None
    ]
    radius = max(radii, default=0.0)
    feature_coverage = (
        sum(
            stats[name].coverage
            for name in (
                "delta_var",
                "delta_va",
                "delta_pf",
                "leg_a",
                "leg_b",
                "balance",
            )
        )
        + _cluster_topology_coverage(members)
    ) / 7.0
    topology_consistency = _cluster_topology_consistency(members)
    count_score = min(1.0, len(members) / 8.0)
    day_score = min(1.0, day_count / 4.0)
    span_score = min(1.0, span_seconds / timedelta(days=7).total_seconds())
    dispersion_score = max(0.0, 1.0 - radius)
    data_quality_score = (feature_coverage + topology_consistency) / 2.0
    evidence_strength = (0.5 * count_score) + (0.4 * day_score) + (0.1 * span_score)
    model_fit = (0.7 * dispersion_score) + (0.3 * data_quality_score)
    intrinsic_confidence = (
        (0.25 * count_score)
        + (0.20 * day_score)
        + (0.05 * span_score)
        + (0.25 * dispersion_score)
        + (0.10 * data_quality_score)
        + (0.15 * on_off_support)
    )
    if day_count <= 1:
        intrinsic_confidence = min(intrinsic_confidence, 0.65)
    if on_off_support <= 0.0:
        intrinsic_confidence = min(intrinsic_confidence, 0.75)
    intrinsic_confidence = min(intrinsic_confidence, 0.95)
    return NilmSignature(
        signature_id=f"{cluster.direction}-{index}",
        median_delta_w=round(stats["delta_w"].median or 0.0, 3),
        refinement_profile=_learn_refinement_profile(members),
        median_delta_var=_round_optional(stats["delta_var"].median),
        median_delta_va=_round_optional(stats["delta_va"].median),
        median_delta_pf=_round_optional(stats["delta_pf"].median),
        occurrence_count=len(members),
        confidence=round(min(intrinsic_confidence, 0.90), 3),
        median_leg_a_delta_w=_round_optional(stats["leg_a"].median),
        median_leg_b_delta_w=_round_optional(stats["leg_b"].median),
        leg_balance_ratio=_round_optional(stats["balance"].median),
        dominant_leg=cluster.dominant_leg,
        split_phase_type=cluster.split_phase_type,
        unique_day_count=day_count,
        observation_span_seconds=round(span_seconds, 3),
        last_observed_at=max(edge.timestamp for edge in members),
        dispersion_w=round(stats["delta_w"].mad or 0.0, 3),
        dispersion_var=_round_optional(stats["delta_var"].mad),
        dispersion_va=_round_optional(stats["delta_va"].mad),
        dispersion_pf=_round_optional(stats["delta_pf"].mad),
        normalized_cluster_radius=round(radius, 3),
        feature_coverage=round(feature_coverage, 3),
        topology_consistency=round(topology_consistency, 3),
        paired_occurrence_count=paired_occurrence_count,
        on_off_support=round(on_off_support, 3),
        evidence_strength=round(evidence_strength, 3),
        model_fit=round(model_fit, 3),
        intrinsic_confidence=round(intrinsic_confidence, 3),
        confidence_kind="evidence_strength",
    )


def _cluster_topology_consistency(edges: Iterable[NilmEdge]) -> float:
    values = [
        (_nilm_cluster_split_phase_type(edge), _nilm_cluster_dominant_leg(edge))
        for edge in edges
    ]
    if not values:
        return 0.0
    return max(values.count(value) for value in set(values)) / len(values)


def _cluster_topology_coverage(edges: Iterable[NilmEdge]) -> float:
    values = tuple(edges)
    if not values:
        return 0.0
    return sum(
        _nilm_cluster_split_phase_type(edge) not in {"unknown", "missing_leg_data"}
        for edge in values
    ) / len(values)


def classify_signature(signature: NilmSignature) -> str:
    """Return a deliberately non-definitive label for a recurring signature."""

    return identify_estimated_load(
        median_delta_w=signature.median_delta_w,
        median_delta_var=signature.median_delta_var,
        median_delta_va=signature.median_delta_va,
        median_delta_pf=signature.median_delta_pf,
        split_phase_type=signature.split_phase_type,
        occurrence_count=signature.occurrence_count,
        confidence=signature.confidence,
        user_label=signature.user_label,
    ).review_label


@dataclass(frozen=True, slots=True)
class _NilmSessionTraceEvidence:
    """Bounded residual-trace evidence for one proposed ON/OFF session."""

    plateau_power_w: float | None
    measured_energy_kwh: float | None
    partial_energy_kwh: float | None
    power_coverage: float
    covered_duration_seconds: float
    longest_gap_seconds: float
    pre_context_coverage: bool
    post_context_coverage: bool
    known_source_coverage_min: float
    known_source_coverage_time_weighted: float
    point_cap_truncated: bool
    trace_started_at: datetime | None
    trace_ended_at: datetime | None
    intermediate_transition_count: int
    energy_source: str
    energy_estimate_confidence: float | None
    stale_subtraction_prevented_count: int
    partial_residual_point_count: int
    negative_residual_point_count: int
    trace_point_cap_truncation_count: int
    matching_eligible: bool


@dataclass(frozen=True, slots=True)
class _NilmSessionCandidate:
    on_index: int
    off_index: int
    on_edge: NilmEdge
    off_edge: NilmEdge
    signature_fingerprint: str
    assignment_id: str | None
    score: float
    trace_evidence: _NilmSessionTraceEvidence | None = None
    spec_index: int = 0


def _nilm_ambiguity_candidate_id(
    *,
    candidate_kind: str,
    signature_fingerprint: str | None,
    assignment_id: str | None,
    edge_id: str | None,
    reason_code: str,
) -> str:
    """Return a stable opaque ID from retained candidate evidence only."""

    parts = (
        candidate_kind,
        signature_fingerprint or "",
        assignment_id or "",
        edge_id or "",
        reason_code,
    )
    digest = sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"nilm-ambiguity:{digest}"


def _nilm_pair_ambiguity_reason_code(
    ranked: Iterable[_NilmSessionCandidate],
    *,
    ambiguity_margin: float,
) -> str | None:
    """Return the retained conflict category behind one ambiguous pair."""

    candidates = tuple(ranked)
    if not candidates:
        return None
    best = candidates[0]
    assignment_ids = {
        candidate.assignment_id
        for candidate in candidates
        if candidate.assignment_id
        and best.score - candidate.score <= ambiguity_margin
    }
    if len(assignment_ids) > 1:
        return "assignment_candidate_conflict"
    signature_fingerprints = {
        candidate.signature_fingerprint
        for candidate in candidates
        if best.score - candidate.score <= ambiguity_margin
    }
    if len(signature_fingerprints) > 1:
        return "signature_candidate_conflict"
    return None


def _nilm_session_ambiguity_candidates(
    candidate: _NilmSessionCandidate,
    *,
    pair_candidates: Iterable[_NilmSessionCandidate],
    pair_reason_code: str | None,
    close_alternates: Iterable[_NilmSessionCandidate],
    ambiguity_margin: float,
) -> tuple[NilmAmbiguityCandidateSummary, ...]:
    """Retain at most three actual pairing alternatives for an audit view."""

    summaries: list[NilmAmbiguityCandidateSummary] = []
    ranked_pair_candidates = sorted(
        pair_candidates,
        key=lambda item: (
            -item.score,
            item.signature_fingerprint,
            item.assignment_id or "",
            item.off_index,
        ),
    )
    if pair_reason_code and ranked_pair_candidates:
        best_score = ranked_pair_candidates[0].score
        for alternate in ranked_pair_candidates:
            if best_score - alternate.score > ambiguity_margin:
                continue
            candidate_kind = "assignment" if alternate.assignment_id else "signature"
            summaries.append(
                NilmAmbiguityCandidateSummary(
                    candidate_id=_nilm_ambiguity_candidate_id(
                        candidate_kind=candidate_kind,
                        signature_fingerprint=alternate.signature_fingerprint,
                        assignment_id=alternate.assignment_id,
                        edge_id=None,
                        reason_code=pair_reason_code,
                    ),
                    candidate_kind=candidate_kind,
                    signature_fingerprint=alternate.signature_fingerprint,
                    assignment_id=alternate.assignment_id,
                    edge_id=None,
                    total_score=round(alternate.score, 3),
                    score_margin_from_best=round(
                        max(best_score - alternate.score, 0.0), 3
                    ),
                    reason_code=pair_reason_code,
                )
            )

    boundary_candidates = (candidate, *tuple(close_alternates))
    if len(boundary_candidates) > 1:
        best_score = max(item.score for item in boundary_candidates)
        for alternate in boundary_candidates:
            edge_id = _nilm_edge_id(alternate.off_edge)
            summaries.append(
                NilmAmbiguityCandidateSummary(
                    candidate_id=_nilm_ambiguity_candidate_id(
                        candidate_kind="stop_boundary",
                        signature_fingerprint=alternate.signature_fingerprint,
                        assignment_id=alternate.assignment_id,
                        edge_id=edge_id,
                        reason_code="stop_boundary_conflict",
                    ),
                    candidate_kind="stop_boundary",
                    signature_fingerprint=alternate.signature_fingerprint,
                    assignment_id=alternate.assignment_id,
                    edge_id=edge_id,
                    total_score=round(alternate.score, 3),
                    score_margin_from_best=round(
                        max(best_score - alternate.score, 0.0), 3
                    ),
                    reason_code="stop_boundary_conflict",
                )
            )

    return tuple(
        _nilm_ambiguity_candidates_to_dictless(summaries)[
            :NILM_AMBIGUITY_CANDIDATE_MAX_ITEMS
        ]
    )


def _nilm_ambiguity_candidates_to_dictless(
    candidates: Iterable[NilmAmbiguityCandidateSummary],
) -> list[NilmAmbiguityCandidateSummary]:
    """Return deterministic bounded candidate objects without serializing them."""

    def sort_key(candidate: NilmAmbiguityCandidateSummary) -> tuple[float, str]:
        score = candidate.total_score
        return (
            -(
                float(score)
                if isinstance(score, (int, float)) and isfinite(score)
                else -1.0
            ),
            candidate.candidate_id,
        )

    bounded: list[NilmAmbiguityCandidateSummary] = []
    seen_ids: set[str] = set()
    for summary in sorted(candidates, key=sort_key):
        if summary.candidate_id in seen_ids:
            continue
        seen_ids.add(summary.candidate_id)
        bounded.append(summary)
        if len(bounded) >= NILM_AMBIGUITY_CANDIDATE_MAX_ITEMS:
            break
    return bounded


def _select_nilm_session_candidates(
    candidates: Iterable[_NilmSessionCandidate],
    *,
    unmatched_penalty: float = 0.0,
) -> tuple[_NilmSessionCandidate, ...]:
    """Choose the highest-scoring edge-disjoint set of session candidates.

    Aggregate traces may contain both nested and partially overlapping runs
    from different appliances.  Ordering their ON/OFF indices would reject
    one of those valid patterns, so selection is a bounded maximum-weight
    bipartite matching instead.  Each aggregate edge remains usable at most
    once.
    """
    best_by_pair: dict[tuple[int, int], _NilmSessionCandidate] = {}
    for candidate in candidates:
        pair = (candidate.on_index, candidate.off_index)
        existing = best_by_pair.get(pair)
        if existing is None or (
            candidate.score,
            candidate.signature_fingerprint,
            candidate.assignment_id or "",
        ) > (
            existing.score,
            existing.signature_fingerprint,
            existing.assignment_id or "",
        ):
            best_by_pair[pair] = candidate
    if not best_by_pair:
        return ()

    def selection_key(
        selection: tuple[float, tuple[_NilmSessionCandidate, ...]],
    ) -> tuple[float, int, tuple[tuple[int, int, str, str], ...]]:
        score, selected = selection
        return (
            -score,
            -len(selected),
            tuple(
                (
                    item.on_index,
                    item.off_index,
                    item.signature_fingerprint,
                    item.assignment_id or "",
                )
                for item in selected
            ),
        )

    candidates_by_on: dict[int, list[_NilmSessionCandidate]] = defaultdict(list)
    candidates_by_off: dict[int, list[_NilmSessionCandidate]] = defaultdict(list)
    for candidate in best_by_pair.values():
        candidates_by_on[candidate.on_index].append(candidate)
        candidates_by_off[candidate.off_index].append(candidate)

    remaining_on = set(candidates_by_on)
    selected: list[_NilmSessionCandidate] = []
    while remaining_on:
        start_on = min(remaining_on)
        pending_on = [start_on]
        component_on: set[int] = set()
        component_off: set[int] = set()
        component_candidates: set[_NilmSessionCandidate] = set()
        while pending_on:
            on_index = pending_on.pop()
            if on_index in component_on:
                continue
            component_on.add(on_index)
            for candidate in candidates_by_on[on_index]:
                component_candidates.add(candidate)
                if candidate.off_index in component_off:
                    continue
                component_off.add(candidate.off_index)
                pending_on.extend(
                    item.on_index for item in candidates_by_off[candidate.off_index]
                )
        remaining_on.difference_update(component_on)
        ordered_candidates = sorted(
            component_candidates,
            key=lambda item: (
                item.on_index,
                item.off_index,
                item.signature_fingerprint,
                item.assignment_id or "",
            ),
        )
        if max(len(component_on), len(component_off)) > (
            NILM_SESSION_GLOBAL_MATCHING_MAX_NODES
        ):
            # Keep synchronous update work bounded.  Retaining this evidence
            # unpaired is safer than committing a greedy, non-optimal session.
            continue

        if min(len(component_on), len(component_off)) > 12:
            on_nodes = sorted(component_on)
            off_nodes = sorted(component_off)
            size = max(len(on_nodes), len(off_nodes))
            on_position = {node: position for position, node in enumerate(on_nodes)}
            off_position = {
                node: position for position, node in enumerate(off_nodes)
            }
            candidate_by_pair = {
                (candidate.on_index, candidate.off_index): candidate
                for candidate in ordered_candidates
            }
            weights = [[0.0] * size for _ in range(size)]
            for candidate in ordered_candidates:
                row = on_position[candidate.on_index]
                column = off_position[candidate.off_index]
                weights[row][column] = candidate.score - (2.0 * unmatched_penalty)
            for row, column in enumerate(_maximum_weight_assignment(weights)):
                if row >= len(on_nodes) or column >= len(off_nodes):
                    continue
                candidate = candidate_by_pair.get((on_nodes[row], off_nodes[column]))
                if candidate is not None and weights[row][column] > 0.0:
                    selected.append(candidate)
            continue

        bitmask_on = len(component_on) <= len(component_off)
        bit_nodes = sorted(component_on if bitmask_on else component_off)
        other_nodes = sorted(component_off if bitmask_on else component_on)
        bit_position = {node: position for position, node in enumerate(bit_nodes)}
        candidates_by_other: dict[
            int, list[tuple[int, _NilmSessionCandidate]]
        ] = defaultdict(list)
        for candidate in ordered_candidates:
            other = candidate.off_index if bitmask_on else candidate.on_index
            bit_node = candidate.on_index if bitmask_on else candidate.off_index
            candidates_by_other[other].append((1 << bit_position[bit_node], candidate))
        states: dict[int, tuple[float, tuple[_NilmSessionCandidate, ...]]] = {
            0: (0.0, ())
        }
        for other in other_nodes:
            next_states = dict(states)
            for mask, selection in states.items():
                for bit, candidate in candidates_by_other[other]:
                    if mask & bit:
                        continue
                    score = selection[0] + candidate.score - (2.0 * unmatched_penalty)
                    existing = next_states.get(mask | bit)
                    # Only equal scores need the deterministic secondary keys.
                    if existing is not None and score < existing[0]:
                        continue
                    proposal = (score, (*selection[1], candidate))
                    if (
                        existing is None
                        or score > existing[0]
                        or selection_key(proposal) < selection_key(existing)
                    ):
                        next_states[mask | bit] = proposal
            states = next_states
        selected.extend(min(states.values(), key=selection_key)[1])

    return tuple(
        sorted(
            selected,
            key=lambda item: (
                item.on_edge.timestamp,
                item.off_edge.timestamp,
                item.on_index,
                item.off_index,
            ),
        )
    )


def pair_nilm_sessions_for_signatures(
    edges: Iterable[NilmEdge],
    *,
    mains_circuit_id: str,
    signature_specs: Iterable[Mapping[str, Any]],
    min_duration: timedelta = timedelta(seconds=30),
    max_duration: timedelta = NILM_SESSION_MAX_DURATION,
    min_confidence: float = 0.5,
    ambiguity_margin: float = 0.08,
    power_trace: Iterable[NilmResidualPowerPoint | tuple[datetime, float]] = (),
    trace_metadata: NilmResidualTraceMetadata | None = None,
    shutoff_owners: Mapping[str, str] | None = None,
) -> list[NilmSession]:
    """Pair NILM sessions once across all competing signatures."""

    specs = [
        spec
        for spec in signature_specs
        if _nilm_session_spec_fingerprint(spec)
        and not nilm_signature_is_off_direction(spec.get("direction"))
        and not nilm_signature_is_off_direction(_nilm_session_spec_fingerprint(spec))
        and (
            _nilm_number(spec.get("median_delta_w")) is None
            or float(spec["median_delta_w"]) >= 0
        )
    ]
    if not specs:
        return []

    ordered_edges = sorted(edges, key=lambda edge: edge.timestamp)
    normalized_trace = _nilm_normalized_power_trace(power_trace)
    trace_index = _nilm_trace_index(normalized_trace)
    # Session pairing runs synchronously during a Home Assistant source
    # update.  Bound candidate extraction before any cross-product or trace
    # scan; older retained edges remain visible as open evidence instead of
    # causing an unbounded update-time calculation.
    all_on_edges = [edge for edge in ordered_edges if edge.direction == "on"]
    candidate_on_start = max(
        len(all_on_edges) - NILM_SESSION_CANDIDATE_EDGE_MAX_ITEMS,
        0,
    )
    on_edges = all_on_edges[candidate_on_start:]
    recent_stops = [
        edge for edge in ordered_edges if edge.direction == "off"
    ][-NILM_SESSION_CANDIDATE_EDGE_MAX_ITEMS:]
    stops_by_id = {_nilm_edge_id(edge): edge for edge in recent_stops}
    off_edges = list(stops_by_id.values())
    pairing_profiles: list[
        tuple[
            timedelta,
            timedelta,
            Mapping[str, Any],
            Mapping[str, Any],
            list[int],
        ]
    ] = []
    for spec_index, spec in enumerate(specs):
        min_duration_for_spec = _nilm_session_spec_duration(
            spec,
            "min_duration_seconds",
            min_duration,
        )
        max_duration_for_spec = _nilm_session_spec_duration(
            spec,
            "max_duration_seconds",
            max_duration,
        )
        duration_profile = _nilm_session_spec_duration_profile(spec)
        energy_profile = _nilm_session_spec_energy_profile(spec)
        existing_profile = next(
            (
                profile
                for profile in pairing_profiles
                if profile[:4]
                == (
                    min_duration_for_spec,
                    max_duration_for_spec,
                    duration_profile,
                    energy_profile,
                )
            ),
            None,
        )
        if existing_profile is None:
            pairing_profiles.append(
                (
                    min_duration_for_spec,
                    max_duration_for_spec,
                    duration_profile,
                    energy_profile,
                    [spec_index],
                )
            )
        else:
            existing_profile[4].append(spec_index)

    # The ON identifies the load; rank OFF edges against that observed transition.
    on_signature_scores = [
        [_nilm_signature_edge_score(edge, spec) for spec in specs]
        for edge in on_edges
    ]

    # Penalize conflicts before applying the confidence gate. Only rank
    # qualified candidates with positive agreement, once per start and spec.
    ranked_scores: dict[tuple[int, int], float] = {}

    def rank_score(i: int, j: int, base: float) -> float:
        if not on_edges[i].refinement_deltas or not specs[j].get("refinement_profile"):
            return base
        if (i, j) not in ranked_scores:
            ranked_scores[i, j] = _nilm_signature_edge_score(
                on_edges[i], specs[j], reward_agreement=True
            ) or base
        return ranked_scores[i, j]

    # A saved start can age out before its stop or lose its signature. If
    # replay cannot even reopen that start, only it may use the stop. Apply
    # this before scoring so another start can match its own alternative.
    reserved_stops: dict[int, int | None] = {}
    if shutoff_owners:
        starts = {_nilm_edge_id(edge): i for i, edge in enumerate(on_edges)}
        for off_index, edge_id in enumerate(stops_by_id):
            owner = shutoff_owners.get(edge_id)
            if owner is None:
                continue
            owner_index = starts.get(owner)
            if owner_index is None or not any(
                score is not None and score > min_confidence
                for score in on_signature_scores[owner_index]
            ):
                reserved_stops[off_index] = owner_index
    off_signature_scores = [
        [_nilm_signature_edge_score(edge, spec) for spec in specs]
        for edge in off_edges
    ]
    best_pair_scores: dict[tuple[int, int], float] = {}
    preliminary_profile_scores: dict[tuple[int, int], list[float | None]] = {}
    preliminary_off_indices_by_on: dict[int, set[int]] = defaultdict(set)
    shortest = min(profile[0] for profile in pairing_profiles)
    longest = max(profile[1] for profile in pairing_profiles)
    for on_index, on_edge in enumerate(on_edges):
        for off_index, off_edge in enumerate(off_edges):
            # Stops are chronological. Skip windows no assignment can accept.
            elapsed = off_edge.timestamp - on_edge.timestamp
            if elapsed < shortest:
                continue
            if elapsed > longest:
                break
            if reserved_stops.get(off_index, on_index) != on_index:
                continue
            profile_scores: list[float | None] = []
            pair_has_candidate = False
            for (
                spec_min_duration,
                spec_max_duration,
                duration_profile,
                energy_profile,
                spec_indices,
            ) in pairing_profiles:
                pair_score = _nilm_session_pair_score(
                    on_edge,
                    off_edge,
                    min_duration=spec_min_duration,
                    max_duration=spec_max_duration,
                    duration_profile=duration_profile,
                    energy_profile=energy_profile,
                )
                profile_scores.append(pair_score)
                if pair_score is None:
                    continue
                for spec_index in spec_indices:
                    on_signature_score = on_signature_scores[on_index][spec_index]
                    off_signature_score = off_signature_scores[off_index][spec_index]
                    if on_signature_score is None or off_signature_score is None:
                        continue
                    score = _clamp((pair_score + (2.0 * on_signature_score)) / 3.0)
                    pair_has_candidate = True
                    pair = (on_index, off_index)
                    best_pair_scores[pair] = max(
                        best_pair_scores.get(pair, 0.0), score
                    )
            if pair_has_candidate:
                preliminary_off_indices_by_on[on_index].add(off_index)
                preliminary_profile_scores[(on_index, off_index)] = profile_scores

    candidate_pairs = tuple(
        pair
        for pair, _score in sorted(
            best_pair_scores.items(),
            key=lambda item: (
                -item[1],
                (
                    off_edges[item[0][1]].timestamp
                    - on_edges[item[0][0]].timestamp
                ).total_seconds(),
                on_edges[item[0][0]].timestamp,
                off_edges[item[0][1]].timestamp,
                item[0],
            ),
        )[:NILM_SESSION_CANDIDATE_PAIR_MAX_ITEMS]
    )
    candidate_pair_budget_truncated = len(candidate_pairs) < len(best_pair_scores)
    candidate_off_indices_by_on: dict[int, set[int]] = defaultdict(set)
    for on_index, off_index in candidate_pairs:
        candidate_off_indices_by_on[on_index].add(off_index)
    trace_pairs = (
        candidate_pairs[:NILM_SESSION_TRACE_PAIR_MAX_ITEMS] if normalized_trace else ()
    )
    trace_evidence_cache: dict[
        tuple[NilmEdge, NilmEdge, NilmResidualTraceMetadata | None],
        _NilmSessionTraceEvidence | None,
    ] = {}
    trace_evidence_by_pair: dict[
        tuple[int, int], _NilmSessionTraceEvidence | None
    ] = {}
    for pair in trace_pairs:
        on_edge = on_edges[pair[0]]
        off_edge = off_edges[pair[1]]
        evidence_key = (on_edge, off_edge, trace_metadata)
        if evidence_key not in trace_evidence_cache:
            trace_evidence_cache[evidence_key] = (
                _nilm_session_trace_evidence(
                    on_edge,
                    off_edge,
                    trace_index,
                    trace_metadata=trace_metadata,
                )
                if trace_metadata is not None
                else _nilm_session_trace_evidence(on_edge, off_edge, trace_index)
            )
        trace_evidence_by_pair[pair] = trace_evidence_cache[evidence_key]
    candidates: list[_NilmSessionCandidate] = []
    for on_index, off_index in candidate_pairs:
        pair = (on_index, off_index)
        on_edge = on_edges[on_index]
        off_edge = off_edges[off_index]
        trace_evidence = trace_evidence_by_pair.get(pair)
        base_profile_scores = preliminary_profile_scores[pair]
        for profile_index, (
            spec_min_duration,
            spec_max_duration,
            duration_profile,
            energy_profile,
            spec_indices,
        ) in enumerate(pairing_profiles):
            pair_score = base_profile_scores[profile_index]
            if trace_evidence is not None and trace_evidence.matching_eligible:
                pair_score = _nilm_session_pair_score(
                    on_edge,
                    off_edge,
                    min_duration=spec_min_duration,
                    max_duration=spec_max_duration,
                    duration_profile=duration_profile,
                    trace_evidence=trace_evidence,
                    energy_profile=energy_profile,
                )
            if pair_score is None:
                continue
            for spec_index in spec_indices:
                on_signature_score = on_signature_scores[on_index][spec_index]
                off_signature_score = off_signature_scores[off_index][spec_index]
                if on_signature_score is None or off_signature_score is None:
                    continue
                score = _clamp((pair_score + (2.0 * on_signature_score)) / 3.0)
                if score <= min_confidence:
                    continue
                ranked = rank_score(on_index, spec_index, on_signature_score)
                score = _clamp((pair_score + (2.0 * ranked)) / 3.0)
                spec = specs[spec_index]
                candidates.append(
                    _NilmSessionCandidate(
                        on_index=on_index,
                        off_index=off_index,
                        on_edge=on_edge,
                        off_edge=off_edge,
                        signature_fingerprint=_nilm_session_spec_fingerprint(spec),
                        assignment_id=_nilm_session_spec_assignment_id(spec),
                        score=score,
                        trace_evidence=trace_evidence,
                        spec_index=spec_index,
                    )
                )

    candidates = _nilm_cycle_local_session_candidates(candidates)

    ambiguous_pairs: set[tuple[int, int]] = set()
    ambiguity_reason_codes_by_pair: dict[tuple[int, int], str] = {}
    preferred_candidates: dict[tuple[int, int], _NilmSessionCandidate] = {}
    by_pair: dict[tuple[int, int], list[_NilmSessionCandidate]] = {}
    for candidate in candidates:
        by_pair.setdefault((candidate.on_index, candidate.off_index), []).append(
            candidate
        )
    for pair, pair_candidates in by_pair.items():
        ranked = sorted(pair_candidates, key=lambda item: -item.score)
        assigned: dict[str, _NilmSessionCandidate] = {}
        for candidate in ranked:
            if (
                candidate.assignment_id
                and ranked[0].score - candidate.score <= ambiguity_margin
            ):
                assigned.setdefault(candidate.assignment_id, candidate)
        if len(assigned) == 1 and ranked[0].assignment_id:
            preferred_candidates[pair] = next(iter(assigned.values()))
            continue
        if len(assigned) > 1:
            ambiguous_pairs.add(pair)
            ambiguity_reason_codes_by_pair[pair] = (
                _nilm_pair_ambiguity_reason_code(
                    ranked,
                    ambiguity_margin=ambiguity_margin,
                )
                or "assignment_candidate_conflict"
            )
            preferred_candidates[pair] = ranked[0]
            continue
        if (
            len(ranked) > 1
            and ranked[0].signature_fingerprint != ranked[1].signature_fingerprint
            and ranked[0].score - ranked[1].score <= ambiguity_margin
        ):
            ambiguous_pairs.add(pair)
            ambiguity_reason_codes_by_pair[pair] = (
                _nilm_pair_ambiguity_reason_code(
                    ranked,
                    ambiguity_margin=ambiguity_margin,
                )
                or "signature_candidate_conflict"
            )
        preferred_candidates.setdefault(pair, ranked[0])

    used_on_indices: set[int] = set()
    used_off_indices: set[int] = set()
    force_open_on_indices: set[int] = set()
    sessions: list[NilmSession] = []
    eligible_candidates = list(preferred_candidates.values())
    for candidate in _select_nilm_session_candidates(
        eligible_candidates,
        unmatched_penalty=-0.05,
    ):
        if candidate.on_index in force_open_on_indices:
            continue
        if (
            candidate.on_index in used_on_indices
            or candidate.off_index in used_off_indices
        ):
            continue
        close_alternates = [
            alternate
            for alternate in eligible_candidates
            if alternate.on_index == candidate.on_index
            and alternate.off_index != candidate.off_index
            and alternate.off_index not in used_off_indices
            and candidate.score - alternate.score <= ambiguity_margin
        ]
        alternate_off_indices = {alternate.off_index for alternate in close_alternates}
        pair = (candidate.on_index, candidate.off_index)
        pair_ambiguous = pair in ambiguous_pairs
        if pair_ambiguous and not close_alternates:
            resolved = _resolve_reviewed_cycle(
                by_pair[pair],
                specs,
                on_signature_scores[candidate.on_index],
                off_signature_scores[candidate.off_index],
            )
            if resolved is not None:
                candidate = resolved
                pair_ambiguous = False
                ambiguity_reason_codes_by_pair.pop(pair, None)
        alternate_match_count = len(alternate_off_indices) + (
            len(by_pair[pair]) - 1 if pair_ambiguous else 0
        )
        assignment_ids = {None if pair_ambiguous else candidate.assignment_id}
        assignment_ids.update(
            None
            if (alternate.on_index, alternate.off_index) in ambiguous_pairs
            else alternate.assignment_id
            for alternate in close_alternates
        )
        assignment_id = next(iter(assignment_ids)) if len(assignment_ids) == 1 else None
        confidence = candidate.score * (0.85 ** len(alternate_off_indices))
        if confidence <= min_confidence:
            force_open_on_indices.add(candidate.on_index)
            continue
        used_on_indices.add(candidate.on_index)
        used_off_indices.add(candidate.off_index)
        sessions.append(
            _closed_nilm_session(
                candidate.on_edge,
                candidate.off_edge,
                mains_circuit_id=mains_circuit_id,
                signature_fingerprint=candidate.signature_fingerprint,
                confidence=confidence,
                assignment_id=assignment_id,
                ambiguous=pair_ambiguous or bool(alternate_off_indices),
                alternate_match_count=alternate_match_count,
                known_load_masked=False,
                known_load_confidence=None,
                trace_evidence=candidate.trace_evidence,
                ambiguity_candidates=_nilm_session_ambiguity_candidates(
                    candidate,
                    pair_candidates=by_pair[pair],
                    pair_reason_code=ambiguity_reason_codes_by_pair.get(pair),
                    close_alternates=close_alternates,
                    ambiguity_margin=ambiguity_margin,
                ),
            )
        )

    for original_on_index, on_edge in enumerate(all_on_edges):
        on_index = original_on_index - candidate_on_start
        candidate_on_index = on_index if on_index >= 0 else None
        if candidate_on_index is None:
            # Raw edges preserve this older evidence.  Do not reclassify it
            # as an active session after it falls outside the bounded matcher.
            continue
        if candidate_on_index is not None and on_index in used_on_indices:
            continue
        ranked_specs = sorted(
            (
                (rank_score(on_index, j, score), spec)
                for j, spec in enumerate(specs)
                if (score := on_signature_scores[on_index][j]) is not None
                and score > min_confidence
            ),
            key=lambda item: (
                -item[0],
                _nilm_session_spec_fingerprint(item[1]),
            ),
        )
        if not ranked_specs:
            continue
        assigned_specs: dict[str, tuple[float, Mapping[str, Any]]] = {}
        for match in ranked_specs:
            assignment_id = _nilm_session_spec_assignment_id(match[1])
            if assignment_id and ranked_specs[0][0] - match[0] <= ambiguity_margin:
                assigned_specs.setdefault(assignment_id, match)
        if len(assigned_specs) == 1 and _nilm_session_spec_assignment_id(
            ranked_specs[0][1]
        ):
            ranked_specs = [next(iter(assigned_specs.values()))]
        if (
            len(ranked_specs) > 1
            and ranked_specs[0][0] - ranked_specs[1][0] <= ambiguity_margin
        ):
            sessions.append(
                _open_nilm_session(
                    on_edge,
                    mains_circuit_id=mains_circuit_id,
                    signature_fingerprint=_nilm_session_spec_fingerprint(
                        ranked_specs[0][1]
                    ),
                    assignment_id=None,
                    known_load_masked=False,
                    known_load_confidence=None,
                    ambiguous=True,
                    alternate_match_count=sum(
                        1
                        for score, _spec in ranked_specs[1:]
                        if ranked_specs[0][0] - score <= ambiguity_margin
                    ),
                )
            )
            continue
        spec = ranked_specs[0][1]
        assignment_id = _nilm_session_spec_assignment_id(spec)
        fingerprint = _nilm_session_spec_fingerprint(spec)
        candidate_eligible_off = (
            (
                any(
                    off_index not in used_off_indices
                    for off_index in preliminary_off_indices_by_on.get(on_index, ())
                )
                or any(
                    candidate.on_index == on_index
                    and candidate.off_index not in used_off_indices
                    and (
                        candidate.assignment_id == assignment_id
                        if assignment_id
                        else candidate.signature_fingerprint == fingerprint
                    )
                    for candidate in candidates
                )
            )
            if candidate_on_index is not None
            else False
        )
        dropped_candidate_off = any(
            off_index not in used_off_indices
            and off_index not in candidate_off_indices_by_on.get(on_index, ())
            for off_index in preliminary_off_indices_by_on.get(on_index, ())
        )
        spec_min_duration = _nilm_session_spec_duration(
            spec,
            "min_duration_seconds",
            min_duration,
        )
        too_early_off = any(
            off_index not in used_off_indices
            and reserved_stops.get(off_index, on_index) == on_index
            and _nilm_session_pair_score(
                on_edge,
                off_edge,
                min_duration=timedelta(seconds=1),
                max_duration=spec_min_duration,
            )
            is not None
            and _nilm_signature_pair_score(on_edge, off_edge, spec) is not None
            for off_index, off_edge in enumerate(off_edges)
        ) if candidate_on_index is not None else False
        if (
            (
                (
                    on_index not in force_open_on_indices
                    or candidate_pair_budget_truncated
                )
                and candidate_eligible_off
            )
            or dropped_candidate_off
            or too_early_off
        ):
            continue
        sessions.append(
            _open_nilm_session(
                on_edge,
                mains_circuit_id=mains_circuit_id,
                signature_fingerprint=fingerprint,
                assignment_id=assignment_id,
                known_load_masked=False,
                known_load_confidence=None,
            )
        )

    ordered_sessions = sorted(sessions, key=lambda session: session.start)
    return [
        _with_nilm_session_overlap(session, ordered_sessions)
        for session in ordered_sessions
    ]


def _resolve_reviewed_cycle(
    candidates: list[_NilmSessionCandidate],
    specs: list[Mapping[str, Any]],
    on_scores: list[float | None],
    off_scores: list[float | None],
) -> _NilmSessionCandidate | None:
    """Break only electrical ties on an already selected, unambiguous time span."""
    if not 2 <= len(candidates) <= NILM_AMBIGUITY_CANDIDATE_MAX_ITEMS:
        return None
    owners: dict[str, _NilmSessionCandidate] = {}
    for item in sorted(candidates, key=lambda c: (-c.score, c.signature_fingerprint)):
        if not item.assignment_id:
            return None
        owners.setdefault(item.assignment_id, item)
    if len(owners) < 2:
        return None
    candidates = list(owners.values())
    for scores in (on_scores, off_scores):
        fits = [scores[c.spec_index] or 0.0 for c in candidates]
        if min(fits) < 0.8 or max(fits) - min(fits) > 0.02:
            return None

    first = candidates[0]
    start, stop = first.on_edge, first.off_edge
    seconds = (stop.timestamp - start.timestamp).total_seconds()
    duration_fits = []
    schedules = []
    reactive_fits = []
    for candidate in candidates:
        spec = specs[candidate.spec_index]
        duration_fits.append(
            _nilm_session_duration_likelihood(
                seconds, _nilm_session_spec_duration_profile(spec)
            )
        )
        profile = spec.get("run_profile")
        cycle = profile.get("cycle") if isinstance(profile, Mapping) else None
        if not isinstance(cycle, Mapping):
            cycle = {}
        minute = _model_number(cycle.get("start_minute_utc"))
        schedules.append(
            abs(_minute_offset(_utc_start_minute(start.timestamp), minute))
            if minute is not None and 0 <= minute < 1440
            else None
        )
        on_var = _model_number(cycle.get("start_var"))
        off_var = _model_number(cycle.get("stop_var"))
        reactive_fits.append(
            max(abs(start.delta_var / on_var - 1), abs(stop.delta_var / off_var - 1))
            if on_var
            and off_var
            and min(abs(on_var), abs(off_var)) >= 75
            and on_var * off_var < 0
            and start.delta_var is not None
            and stop.delta_var is not None
            else None
        )

    # Neither a schedule alone nor missing evidence can decide ownership.
    if None in duration_fits:
        return None
    for i, candidate in enumerate(candidates):
        if duration_fits[i] != 1.0:
            continue
        if reactive_fits[i] is not None and reactive_fits[i] > 0.25:
            continue
        trace = candidate.trace_evidence
        if trace and trace.matching_eligible and trace.measured_energy_kwh is not None:
            energy = _nilm_session_energy_likelihood(
                trace.measured_energy_kwh,
                _nilm_session_spec_energy_profile(specs[candidate.spec_index]),
            )
            if energy is not None and energy < 0.5:
                continue
        if all(
            j == i
            or duration_fits[j] == 0.0
            or (
                duration_fits[j] <= 0.5
                and schedules[i] is not None
                and schedules[i] <= 45
                and schedules[j] is not None
                and schedules[j] >= 120
            )
            or (
                reactive_fits[i] is not None
                and reactive_fits[i] <= 0.25
                and reactive_fits[j] is not None
                and reactive_fits[j] >= 1.0
            )
            for j in range(len(candidates))
        ):
            return candidate
    return None


def _nilm_cycle_local_session_candidates(
    candidates: Iterable[_NilmSessionCandidate],
) -> list[_NilmSessionCandidate]:
    """Prefer a complete cycle before the next matching ON transition."""

    grouped: dict[str, dict[int, list[_NilmSessionCandidate]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for candidate in candidates:
        grouped[candidate.signature_fingerprint][candidate.on_index].append(candidate)

    retained: list[_NilmSessionCandidate] = []
    for by_on in grouped.values():
        ordered_on_indices = sorted(by_on)
        for position, on_index in enumerate(ordered_on_indices):
            on_candidates = by_on[on_index]
            if position + 1 >= len(ordered_on_indices):
                retained.extend(on_candidates)
                continue
            next_on_time = by_on[ordered_on_indices[position + 1]][0].on_edge.timestamp
            cycle_candidates = [
                candidate
                for candidate in on_candidates
                if candidate.off_edge.timestamp < next_on_time
            ]
            retained.extend(cycle_candidates or on_candidates)
    return retained


def _nilm_session_spec_fingerprint(spec: Mapping[str, Any]) -> str:
    return str(
        spec.get("signature_fingerprint")
        or spec.get("feedback_fingerprint")
        or spec.get("signature_id")
        or ""
    ).strip()


def _nilm_session_spec_assignment_id(spec: Mapping[str, Any]) -> str | None:
    return str(spec.get("assignment_id") or "").strip() or None


def _nilm_session_spec_duration(
    spec: Mapping[str, Any],
    key: str,
    default: timedelta,
) -> timedelta:
    seconds = _nilm_number(spec.get(key))
    if seconds is None or seconds <= 0:
        return default
    return timedelta(seconds=seconds)


def _nilm_session_spec_duration_profile(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return only the learned duration profile used for session pairing."""
    profile = spec.get("duration_profile")
    if isinstance(profile, Mapping):
        return profile
    run_profile = spec.get("run_profile")
    if isinstance(run_profile, Mapping) and isinstance(
        run_profile.get("duration_s"), Mapping
    ):
        return run_profile["duration_s"]
    return {}


def _nilm_session_spec_energy_profile(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return only the learned energy profile used for session pairing."""
    profile = spec.get("energy_profile")
    if isinstance(profile, Mapping):
        return profile
    run_profile = spec.get("run_profile")
    if isinstance(run_profile, Mapping) and isinstance(
        run_profile.get("energy_kwh"), Mapping
    ):
        return run_profile["energy_kwh"]
    return {}


def _nilm_signature_pair_score(
    on_edge: NilmEdge,
    off_edge: NilmEdge,
    spec: Mapping[str, Any],
) -> float | None:
    on_score = _nilm_signature_edge_score(on_edge, spec)
    off_score = _nilm_signature_edge_score(off_edge, spec)
    if on_score is None or off_score is None:
        return None
    return (on_score + off_score) / 2.0


def _nilm_signature_edge_score(
    edge: NilmEdge,
    spec: Mapping[str, Any],
    *,
    refine: bool = True,
    reward_agreement: bool = False,
) -> float | None:
    scores: list[float] = []
    expected_watts = _nilm_number(
        spec.get("typical_watts")
        if spec.get("typical_watts") is not None
        else spec.get("median_delta_w")
    )
    if expected_watts is not None and abs(expected_watts) > 0:
        score = _nilm_magnitude_score(
            edge.delta_w,
            expected_watts,
            tolerance_ratio=0.25,
            floor=50.0,
        )
        if score is None:
            return None
        scores.append(score)

    for field, edge_value, tolerance_ratio, floor in (
        ("median_delta_var", edge.delta_var, 0.5, 75.0),
        ("median_delta_va", edge.delta_va, 0.35, 75.0),
        ("median_delta_pf", edge.delta_pf, 0.5, 0.1),
    ):
        expected = _nilm_number(spec.get(field))
        if expected is None or edge_value is None:
            continue
        score = _nilm_optional_magnitude_score(
            edge_value,
            expected,
            tolerance_ratio=tolerance_ratio,
            floor=floor,
        )
        if score is None and (
            abs(float(edge_value)) >= floor or abs(expected) >= floor
        ):
            return None
        if score is not None:
            scores.append(score)

    expected_type = str(spec.get("split_phase_type") or "").strip()
    if expected_type not in {"", "unknown", "mixed", "missing_leg_data"}:
        edge_type = str(edge.split_phase_type or "").strip()
        if edge_type not in {"", "unknown", "mixed", "missing_leg_data"}:
            if expected_type != edge_type:
                return None
            scores.append(1.0)

    expected_leg = str(spec.get("dominant_leg") or "").strip()
    if expected_leg not in {"", "unknown", "mixed"}:
        edge_leg = str(edge.dominant_leg or "").strip()
        if edge_leg not in {"", "unknown", "mixed"}:
            if expected_leg != edge_leg:
                return None
            scores.append(1.0)

    base = sum(scores) / len(scores) if scores else 1.0
    if not refine:
        return base
    profile = spec.get("refinement_profile")
    if (
        not profile
        or not edge.refinement_deltas
        or (edge.delta_w < 0) != ((expected_watts or 0) < 0)
    ):
        return base
    return refine_nilm_score(
        base,
        nilm_refinement_profile(profile),
        edge.refinement_deltas,
        reward_agreement=reward_agreement,
    )


def unmatched_load_percentage(total_events: int, unmatched_events: int) -> float:
    """Return the share of events that remain unmatched."""

    if total_events <= 0:
        return 0.0
    return (unmatched_events / total_events) * 100.0


def _signature_direction(signature_id: str) -> str:
    direction = str(signature_id).split("-", 1)[0].strip().lower()
    return direction if direction in {"on", "off"} else "unknown"


def _abs_value_bucket(value: float, step: float) -> str:
    bucket_start = (abs(float(value)) // step) * step
    bucket_end = bucket_start + step
    if step >= 1.0:
        return f"{bucket_start:.0f}-{bucket_end:.0f}"
    return f"{bucket_start:.2f}-{bucket_end:.2f}"


def _optional_value_bucket(value: float | None, step: float) -> str:
    return "unknown" if value is None else _abs_value_bucket(value, step)


def _optional_value_bucket_v2(value: float | None, step: float) -> str:
    """Return a v2 bucket without losing 0.025 PF precision."""
    if value is None:
        return "unknown"
    bucket_start = (abs(float(value)) // step) * step
    bucket_end = bucket_start + step
    if step >= 1.0:
        return f"{bucket_start:.0f}-{bucket_end:.0f}"
    precision = 3 if step < 0.05 else 2
    return f"{bucket_start:.{precision}f}-{bucket_end:.{precision}f}"


def _optional_sort_key(value: float | None) -> tuple[int, float]:
    return (value is None, float(value or 0.0))


def _optional_ratio_bucket(value: float | None) -> str:
    if value is None:
        return "unknown"
    return _abs_value_bucket(value, 0.25)


def _optional_delta(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None:
        return None
    return current - previous


def _round_optional(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 3)


def _event_power_w(event: CircuitEvent) -> float | None:
    estimate = _event_power_estimate(event)
    return estimate.magnitude_w if estimate is not None else None


def _event_power_estimate(event: CircuitEvent) -> KnownEventPowerEstimate | None:
    """Select the transition delta first, then retain legacy power precedence."""

    signed_delta_w = _finite_event_feature_number(event, "transition_delta_w")
    if event.event_type is EventType.POWER_TRANSITION:
        if signed_delta_w is None or signed_delta_w == 0.0:
            return None
        return KnownEventPowerEstimate(
            abs(signed_delta_w),
            signed_delta_w,
            "transition_delta_w",
            _optional_nonnegative_event_feature_number(event, "transition_spread_w"),
            _event_feature_datetime(event, "transition_timestamp"),
            _optional_nonnegative_event_feature_number(
                event, "transition_timing_uncertainty_s"
            ),
        )
    if signed_delta_w is not None and (
        event.event_type is EventType.START
        and signed_delta_w > 0.0
        or event.event_type is EventType.STOP
        and signed_delta_w < 0.0
    ):
        source = "transition_delta_w"
    else:
        legacy_power = _event_power_w_with_source(event)
        if legacy_power is None:
            return None
        magnitude_w, source = legacy_power
        signed_delta_w = None
        return KnownEventPowerEstimate(
            magnitude_w,
            signed_delta_w,
            source,
            _optional_nonnegative_event_feature_number(event, "transition_spread_w"),
            _event_feature_datetime(event, "transition_timestamp"),
            _optional_nonnegative_event_feature_number(
                event, "transition_timing_uncertainty_s"
            ),
        )

    return KnownEventPowerEstimate(
        abs(signed_delta_w),
        signed_delta_w,
        source,
        _optional_nonnegative_event_feature_number(event, "transition_spread_w"),
        _event_feature_datetime(event, "transition_timestamp"),
        _optional_nonnegative_event_feature_number(
            event, "transition_timing_uncertainty_s"
        ),
    )


def _finite_event_feature_number(event: CircuitEvent, key: str) -> float | None:
    try:
        value = float(event.features.get(key))
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) else None


def _optional_nonnegative_event_feature_number(
    event: CircuitEvent, key: str
) -> float | None:
    value = _finite_event_feature_number(event, key)
    return value if value is not None and value >= 0.0 else None


def _event_feature_datetime(event: CircuitEvent, key: str) -> datetime | None:
    value = event.features.get(key)
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _known_event_time_distance(
    event: CircuitEvent, edge_timestamp: datetime
) -> tuple[float, float]:
    """Return distance and signed offset using a valid transition interval."""

    window_start = _event_feature_datetime(event, "transition_window_start")
    window_end = _event_feature_datetime(event, "transition_window_end")
    if window_start is not None and window_end is not None:
        try:
            if window_end >= window_start:
                if window_start <= edge_timestamp <= window_end:
                    return 0.0, 0.0
                boundary = window_start if edge_timestamp < window_start else window_end
                time_offset_seconds = (boundary - edge_timestamp).total_seconds()
                return abs(time_offset_seconds), time_offset_seconds
        except TypeError:
            pass
    time_offset_seconds = (event.timestamp - edge_timestamp).total_seconds()
    return abs(time_offset_seconds), time_offset_seconds


def _event_power_w_with_source(event: CircuitEvent) -> tuple[float, str] | None:
    preferred_keys = (
        "startup_power_w",
        "real_power_w",
        "stop_power_w",
        "power_w",
        "startup_power",
        "real_power",
        "stop_power",
        "power",
        "delta_w",
        "steady_power_w",
    )
    for key in preferred_keys:
        value = event.features.get(key)
        if value is not None:
            try:
                watts = abs(float(value))
            except (TypeError, ValueError):
                continue
            if isfinite(watts) and watts > 0:
                return watts, key
    return None


def _split_phase_topology(
    leg_a_delta_w: float | None,
    leg_b_delta_w: float | None,
) -> dict[str, float | str | None]:
    if leg_a_delta_w is None and leg_b_delta_w is None:
        return _topology("unknown", "unknown", None)
    if leg_a_delta_w is None or leg_b_delta_w is None:
        return _topology("missing_leg_data", "unknown", None)

    abs_a = abs(float(leg_a_delta_w))
    abs_b = abs(float(leg_b_delta_w))
    balance_ratio = _leg_balance_ratio(abs_a, abs_b)
    dominant_leg = _dominant_leg(abs_a, abs_b, balance_ratio)
    leg_threshold_w = 50.0
    single_leg_ratio = 0.25

    if abs_a < leg_threshold_w and abs_b < leg_threshold_w:
        return _topology("unknown", "unknown", balance_ratio)
    if leg_a_delta_w * leg_b_delta_w < 0:
        return _topology("imbalanced_240v_or_mixed", "mixed", balance_ratio)
    if (
        abs_a >= leg_threshold_w
        and abs_b <= leg_threshold_w
        and abs_b <= abs_a * single_leg_ratio
    ):
        return _topology("single_leg_a", "a", balance_ratio)
    if (
        abs_b >= leg_threshold_w
        and abs_a <= leg_threshold_w
        and abs_a <= abs_b * single_leg_ratio
    ):
        return _topology("single_leg_b", "b", balance_ratio)
    if balance_ratio is not None and balance_ratio <= 0.25:
        return _topology("balanced_240v", "balanced", balance_ratio)
    return _topology("imbalanced_240v_or_mixed", dominant_leg, balance_ratio)


def _topology(
    split_phase_type: str,
    dominant_leg: str,
    leg_balance_ratio: float | None,
) -> dict[str, float | str | None]:
    return {
        "split_phase_type": split_phase_type,
        "dominant_leg": dominant_leg,
        "leg_balance_ratio": leg_balance_ratio,
    }


def _leg_balance_ratio(abs_a: float, abs_b: float) -> float | None:
    average = (abs_a + abs_b) / 2.0
    if average <= 0.0:
        return None
    return round(abs(abs_a - abs_b) / average, 3)


def _dominant_leg(
    abs_a: float,
    abs_b: float,
    balance_ratio: float | None,
) -> str:
    if balance_ratio is not None and balance_ratio <= 0.25:
        return "balanced"
    if abs_a > abs_b:
        return "a"
    if abs_b > abs_a:
        return "b"
    return "balanced"


def _split_phase_types_compatible(edge: NilmEdge, reference: NilmEdge) -> bool:
    edge_type = edge.split_phase_type
    reference_type = reference.split_phase_type
    if _uncertain_split_phase_type(edge_type) or _uncertain_split_phase_type(
        reference_type
    ):
        return _uncertain_split_phase_type(edge_type) and _uncertain_split_phase_type(
            reference_type
        )
    return edge_type == reference_type


def _uncertain_split_phase_type(value: str) -> bool:
    return value in {"unknown", "missing_leg_data"}


def _open_nilm_session(
    on_edge: NilmEdge,
    *,
    mains_circuit_id: str,
    signature_fingerprint: str,
    assignment_id: str | None,
    known_load_masked: bool,
    known_load_confidence: float | None,
    ambiguous: bool = False,
    alternate_match_count: int = 0,
) -> NilmSession:
    on_edge_id = _nilm_edge_id(on_edge)
    confidence = 0.35
    if known_load_masked:
        confidence *= _nilm_known_load_penalty(known_load_confidence)
    return NilmSession(
        session_id=_nilm_session_id(
            mains_circuit_id,
            signature_fingerprint,
            on_edge_id,
            None,
        ),
        mains_circuit_id=mains_circuit_id,
        signature_fingerprint=signature_fingerprint,
        on_edge_id=on_edge_id,
        off_edge_id=None,
        start=on_edge.timestamp,
        end=None,
        duration_seconds=None,
        median_power_w=round(abs(float(on_edge.delta_w)), 3),
        estimated_energy_kwh=0.0,
        confidence=round(confidence, 3),
        pairing_confidence=round(confidence, 3),
        ambiguous=ambiguous,
        alternate_match_count=alternate_match_count,
        known_load_masked=known_load_masked,
        known_load_confidence=_nilm_known_load_confidence(
            known_load_masked,
            known_load_confidence,
        ),
        assignment_id=assignment_id,
        on_delta_w=round(float(on_edge.delta_w), 3),
        on_delta_var=_round_optional(on_edge.delta_var),
    )


def _closed_nilm_session(
    on_edge: NilmEdge,
    off_edge: NilmEdge,
    *,
    mains_circuit_id: str,
    signature_fingerprint: str,
    confidence: float,
    assignment_id: str | None,
    ambiguous: bool,
    alternate_match_count: int,
    known_load_masked: bool,
    known_load_confidence: float | None,
    trace_evidence: _NilmSessionTraceEvidence | None = None,
    ambiguity_candidates: tuple[NilmAmbiguityCandidateSummary, ...] = (),
) -> NilmSession:
    on_edge_id = _nilm_edge_id(on_edge)
    off_edge_id = _nilm_edge_id(off_edge)
    duration_seconds = max(
        0.0,
        (off_edge.timestamp - on_edge.timestamp).total_seconds(),
    )
    edge_derived_power_w = round(
        (abs(float(on_edge.delta_w)) + abs(float(off_edge.delta_w))) / 2.0,
        3,
    )
    plateau_power_w = (
        round(trace_evidence.plateau_power_w, 3)
        if trace_evidence is not None and trace_evidence.plateau_power_w is not None
        else None
    )
    median_power_w = plateau_power_w or edge_derived_power_w
    measured_energy_kwh = (
        round(trace_evidence.measured_energy_kwh, 6)
        if trace_evidence is not None
        and trace_evidence.measured_energy_kwh is not None
        else None
    )
    fallback_energy_kwh = round(
        (edge_derived_power_w * duration_seconds) / 3_600_000.0,
        6,
    )
    estimated_energy_kwh = (
        measured_energy_kwh
        if measured_energy_kwh is not None
        else fallback_energy_kwh
    )
    energy_source = (
        trace_evidence.energy_source
        if trace_evidence is not None and trace_evidence.energy_source != "unavailable"
        else "transition_fallback"
    )
    energy_estimate_confidence = (
        trace_evidence.energy_estimate_confidence
        if trace_evidence is not None
        and trace_evidence.energy_estimate_confidence is not None
        else round(_clamp(confidence * 0.65), 3)
    )
    return NilmSession(
        session_id=_nilm_session_id(
            mains_circuit_id,
            signature_fingerprint,
            on_edge_id,
            off_edge_id,
        ),
        mains_circuit_id=mains_circuit_id,
        signature_fingerprint=signature_fingerprint,
        on_edge_id=on_edge_id,
        off_edge_id=off_edge_id,
        start=on_edge.timestamp,
        end=off_edge.timestamp,
        duration_seconds=duration_seconds,
        median_power_w=median_power_w,
        estimated_energy_kwh=estimated_energy_kwh,
        confidence=round(_clamp(confidence), 3),
        pairing_confidence=round(_clamp(confidence), 3),
        ambiguous=ambiguous,
        alternate_match_count=alternate_match_count,
        ambiguity_candidates=ambiguity_candidates,
        known_load_masked=known_load_masked,
        known_load_confidence=_nilm_known_load_confidence(
            known_load_masked,
            known_load_confidence,
        ),
        assignment_id=assignment_id,
        on_delta_w=round(float(on_edge.delta_w), 3),
        off_delta_w=round(float(off_edge.delta_w), 3),
        on_delta_var=_round_optional(on_edge.delta_var),
        off_delta_var=_round_optional(off_edge.delta_var),
        plateau_power_w=plateau_power_w,
        measured_energy_kwh=measured_energy_kwh,
        power_coverage=(
            round(trace_evidence.power_coverage, 3)
            if trace_evidence is not None
            else None
        ),
        intermediate_transition_count=(
            trace_evidence.intermediate_transition_count
            if trace_evidence is not None
            else 0
        ),
        partial_energy_kwh=(
            round(trace_evidence.partial_energy_kwh, 6)
            if trace_evidence is not None
            and trace_evidence.partial_energy_kwh is not None
            and measured_energy_kwh is None
            else None
        ),
        energy_source=energy_source,
        energy_estimate_confidence=energy_estimate_confidence,
        covered_duration_seconds=(
            round(trace_evidence.covered_duration_seconds, 3)
            if trace_evidence is not None
            else None
        ),
        longest_trace_gap_seconds=(
            round(trace_evidence.longest_gap_seconds, 3)
            if trace_evidence is not None
            else None
        ),
        pre_context_coverage=(
            trace_evidence.pre_context_coverage
            if trace_evidence is not None
            else None
        ),
        post_context_coverage=(
            trace_evidence.post_context_coverage
            if trace_evidence is not None
            else None
        ),
        known_source_coverage_min=(
            round(trace_evidence.known_source_coverage_min, 3)
            if trace_evidence is not None
            else None
        ),
        known_source_coverage_time_weighted=(
            round(trace_evidence.known_source_coverage_time_weighted, 3)
            if trace_evidence is not None
            else None
        ),
        trace_point_cap_truncated=(
            trace_evidence.point_cap_truncated
            if trace_evidence is not None
            else False
        ),
        trace_started_at=(
            trace_evidence.trace_started_at if trace_evidence is not None else None
        ),
        trace_ended_at=(
            trace_evidence.trace_ended_at if trace_evidence is not None else None
        ),
        stale_subtraction_prevented_count=(
            trace_evidence.stale_subtraction_prevented_count
            if trace_evidence is not None
            else 0
        ),
        partial_residual_point_count=(
            trace_evidence.partial_residual_point_count
            if trace_evidence is not None
            else 0
        ),
        negative_residual_point_count=(
            trace_evidence.negative_residual_point_count
            if trace_evidence is not None
            else 0
        ),
        trace_point_cap_truncation_count=(
            trace_evidence.trace_point_cap_truncation_count
            if trace_evidence is not None
            else 0
        ),
    )


def _nilm_session_pair_score(
    on_edge: NilmEdge,
    off_edge: NilmEdge,
    *,
    min_duration: timedelta,
    max_duration: timedelta,
    duration_profile: Mapping[str, Any] | None = None,
    trace_evidence: _NilmSessionTraceEvidence | None = None,
    energy_profile: Mapping[str, Any] | None = None,
) -> float | None:
    if on_edge.direction != "on" or off_edge.direction != "off":
        return None
    duration = off_edge.timestamp - on_edge.timestamp
    if duration < min_duration or duration > max_duration:
        return None
    if not _nilm_pair_topology_compatible(on_edge, off_edge):
        return None

    watt_score = _nilm_magnitude_score(
        off_edge.delta_w,
        on_edge.delta_w,
        tolerance_ratio=0.25,
        floor=50.0,
    )
    if watt_score is None:
        return None

    scores = [watt_score]
    for value, reference, tolerance_ratio, floor in (
        (off_edge.delta_var, on_edge.delta_var, 0.5, 75.0),
        (off_edge.delta_va, on_edge.delta_va, 0.35, 75.0),
        (off_edge.delta_pf, on_edge.delta_pf, 0.5, 0.1),
    ):
        if value is None or reference is None:
            continue
        score = _nilm_optional_magnitude_score(
            value,
            reference,
            tolerance_ratio=tolerance_ratio,
            floor=floor,
        )
        if score is None and (
            abs(float(value)) >= floor or abs(float(reference)) >= floor
        ):
            return None
        if score is not None:
            scores.append(score)

    duration_score = _nilm_session_duration_likelihood(
        duration.total_seconds(),
        duration_profile,
    )
    if duration_score is not None:
        scores.append(duration_score)

    if (
        trace_evidence is not None
        and trace_evidence.matching_eligible
        and trace_evidence.power_coverage >= 0.75
        and trace_evidence.plateau_power_w is not None
    ):
        plateau_score = _nilm_magnitude_score(
            trace_evidence.plateau_power_w,
            on_edge.delta_w,
            tolerance_ratio=0.35,
            floor=50.0,
        )
        if plateau_score is not None:
            scores.append(plateau_score)
    if (
        trace_evidence is not None
        and trace_evidence.matching_eligible
        and trace_evidence.power_coverage >= 0.75
        and trace_evidence.measured_energy_kwh is not None
        and (
            energy_score := _nilm_session_energy_likelihood(
                trace_evidence.measured_energy_kwh,
                energy_profile,
            )
        )
        is not None
    ):
        scores.append(energy_score)

    return _clamp(sum(scores) / len(scores))


def _nilm_session_duration_likelihood(
    duration_seconds: float,
    profile: Mapping[str, Any] | None,
) -> float | None:
    """Score a candidate duration only when learned evidence is sufficient."""
    if not isinstance(profile, Mapping) or duration_seconds <= 0.0:
        return None
    support = _model_number(profile.get("effective_support"))
    distinct_days = _model_number(profile.get("distinct_days"))
    p10 = _model_number(profile.get("p10_seconds", profile.get("p10")))
    p90 = _model_number(profile.get("p90_seconds", profile.get("p90")))
    median_seconds = _model_number(
        profile.get("median_seconds", profile.get("median"))
    )
    if (
        support is None
        or support < NILM_DURATION_MIN_EFFECTIVE_SUPPORT
        or distinct_days is None
        or distinct_days < NILM_DURATION_MIN_DISTINCT_DAYS
        or p10 is None
        or p90 is None
        or median_seconds is None
        or p10 <= 0.0
        or p90 < p10
        or not p10 <= median_seconds <= p90
    ):
        return None
    if p10 <= duration_seconds <= p90:
        return 1.0
    boundary = p10 if duration_seconds < p10 else p90
    taper = max(
        log(median_seconds / p10) if median_seconds > p10 else 0.0,
        log(p90 / median_seconds) if p90 > median_seconds else 0.0,
        NILM_DURATION_MIN_LOG_TAPER,
    )
    position = min(abs(log(duration_seconds / boundary)) / taper, 1.0)
    return _nilm_unit(1.0 - (3.0 * position**2 - 2.0 * position**3))


def _nilm_session_energy_likelihood(
    energy_kwh: float,
    profile: Mapping[str, Any] | None,
) -> float | None:
    """Score integrated energy against a supported learned energy envelope."""
    if not isinstance(profile, Mapping) or energy_kwh <= 0.0:
        return None
    support = _nilm_number(profile.get("effective_support"))
    distinct_days = _nilm_number(profile.get("distinct_days"))
    p10 = _nilm_number(profile.get("weighted_p10_kwh", profile.get("p10")))
    p90 = _nilm_number(profile.get("weighted_p90_kwh", profile.get("p90")))
    center = _nilm_number(profile.get("weighted_median_kwh", profile.get("median")))
    if (
        support is None
        or support < NILM_DURATION_MIN_EFFECTIVE_SUPPORT
        or distinct_days is None
        or distinct_days < NILM_DURATION_MIN_DISTINCT_DAYS
        or p10 is None
        or p90 is None
        or center is None
        or p10 <= 0.0
        or p90 < p10
        or not p10 <= center <= p90
    ):
        return None
    if p10 <= energy_kwh <= p90:
        return 1.0
    boundary = p10 if energy_kwh < p10 else p90
    taper = max(
        log(center / p10) if center > p10 else 0.0,
        log(p90 / center) if p90 > center else 0.0,
        log(2.0),
    )
    position = min(abs(log(energy_kwh / boundary)) / taper, 1.0)
    return _nilm_unit(1.0 - (3.0 * position**2 - 2.0 * position**3))


def _nilm_normalized_power_trace(
    power_trace: Iterable[NilmResidualPowerPoint | tuple[datetime, float]],
) -> tuple[NilmResidualPowerPoint, ...]:
    """Normalize typed/legacy trace points without losing signed residuals."""
    points: dict[datetime, NilmResidualPowerPoint] = {}
    for raw_point in power_trace:
        point = _nilm_residual_trace_point_from_value(raw_point)
        if point is None:
            continue
        existing = points.get(point.timestamp)
        if existing is None or nilm_residual_point_quality_key(point) > (
            nilm_residual_point_quality_key(existing)
        ):
            points[point.timestamp] = point
    return tuple(points[timestamp] for timestamp in sorted(points))


def _nilm_trace_index(
    points: tuple[NilmResidualPowerPoint, ...],
) -> _NilmTraceIndex:
    """Build one timestamp index from an already-normalized trace."""
    return _NilmTraceIndex(
        points=points,
        timestamps=tuple(point.timestamp for point in points),
    )


def _nilm_residual_trace_point_from_value(
    value: NilmResidualPowerPoint | tuple[datetime, float],
) -> NilmResidualPowerPoint | None:
    """Adapt historical tuple callers while preferring structured evidence."""
    if isinstance(value, NilmResidualPowerPoint):
        timestamp = _nilm_trace_timestamp(value.timestamp)
        mains_power_w = _nilm_number(value.mains_power_w)
        explained_power_w = _nilm_number(value.explained_known_power_w)
        residual_power_w = _nilm_number(value.residual_power_w)
        if (
            timestamp is None
            or mains_power_w is None
            or explained_power_w is None
            or residual_power_w is None
        ):
            return None
        return replace(
            value,
            timestamp=timestamp,
            mains_power_w=mains_power_w,
            explained_known_power_w=explained_power_w,
            residual_power_w=residual_power_w,
            contributing_known_circuit_ids=tuple(
                sorted(set(value.contributing_known_circuit_ids))
            ),
            stale_known_circuit_ids=tuple(sorted(set(value.stale_known_circuit_ids))),
            unavailable_known_circuit_ids=tuple(
                sorted(set(value.unavailable_known_circuit_ids))
            ),
            missing_known_circuit_ids=tuple(sorted(set(value.missing_known_circuit_ids))),
            known_source_coverage=_nilm_unit(value.known_source_coverage),
            quality_flags=tuple(sorted(set(value.quality_flags))),
        )
    try:
        timestamp, power_w = value
    except (TypeError, ValueError):
        return None
    timestamp = _nilm_trace_timestamp(timestamp)
    power_w = _nilm_number(power_w)
    if timestamp is None or power_w is None:
        return None
    # Tuples are retained only for additive compatibility with callers that
    # predate source-quality trace evidence. They remain complete so existing
    # recorded trace tests retain their historical semantics.
    return NilmResidualPowerPoint(
        timestamp=timestamp,
        mains_power_w=power_w,
        explained_known_power_w=0.0,
        residual_power_w=power_w,
        contributing_known_circuit_ids=(),
        stale_known_circuit_ids=(),
        unavailable_known_circuit_ids=(),
        missing_known_circuit_ids=(),
        expected_known_circuit_count=0,
        fresh_known_circuit_count=0,
        known_source_coverage=1.0,
        subtraction_complete=True,
        quality_flags=(),
    )


def _nilm_trace_timestamp(value: Any) -> datetime | None:
    """Return a normalized trace instant without fabricating source time."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def nilm_residual_point_quality_key(
    point: NilmResidualPowerPoint,
) -> tuple[object, ...]:
    """Choose one deterministic duplicate timestamp without favoring stale data."""
    return (
        int(point.subtraction_complete),
        point.known_source_coverage,
        point.fresh_known_circuit_count,
        -len(point.quality_flags),
        point.residual_power_w,
        point.explained_known_power_w,
        point.contributing_known_circuit_ids,
        point.stale_known_circuit_ids,
        point.unavailable_known_circuit_ids,
        point.missing_known_circuit_ids,
        point.quality_flags,
    )


def _nilm_session_trace_evidence(
    on_edge: NilmEdge,
    off_edge: NilmEdge,
    power_trace: _NilmTraceIndex | Iterable[NilmResidualPowerPoint],
    *,
    trace_metadata: NilmResidualTraceMetadata | None = None,
) -> _NilmSessionTraceEvidence | None:
    """Calculate trace energy only when coverage and subtraction are proven."""
    duration_seconds = (off_edge.timestamp - on_edge.timestamp).total_seconds()
    if duration_seconds <= 0.0:
        return None
    points = (
        power_trace.window(on_edge.timestamp, off_edge.timestamp)
        if isinstance(power_trace, _NilmTraceIndex)
        else tuple(power_trace)
    )
    if not points:
        return None
    in_session = tuple(
        point
        for point in points
        if on_edge.timestamp <= point.timestamp <= off_edge.timestamp
    )
    if not in_session:
        return None
    pre_points = tuple(point for point in points if point.timestamp < on_edge.timestamp)
    post_points = tuple(
        point for point in points if point.timestamp >= off_edge.timestamp
    )
    gaps = [
        (right.timestamp - left.timestamp).total_seconds()
        for left, right in zip(in_session, in_session[1:], strict=False)
        if right.timestamp > left.timestamp
    ]
    allowable_gap_seconds = _nilm_trace_allowable_gap_seconds(gaps)
    covered_duration_seconds = min(
        duration_seconds,
        sum(min(gap, allowable_gap_seconds) for gap in gaps),
    )
    power_coverage = _nilm_unit(covered_duration_seconds / duration_seconds)
    longest_gap_seconds = max(gaps, default=0.0)
    pre_context_points = tuple(
        point
        for point in pre_points
        if on_edge.timestamp - point.timestamp <= NILM_RESIDUAL_TRACE_PRE_CONTEXT
    )
    post_context_points = tuple(
        point
        for point in post_points
        if point.timestamp - off_edge.timestamp <= NILM_RESIDUAL_TRACE_POST_CONTEXT
    )
    raw_baseline_points = pre_context_points[-3:] or tuple(
        point
        for point in in_session
        if point.timestamp == on_edge.timestamp
    )[:1]
    baseline_points = tuple(
        point for point in raw_baseline_points if point.subtraction_complete
    )
    baseline_subtraction_complete = bool(raw_baseline_points) and len(
        baseline_points
    ) == len(raw_baseline_points)
    pre_context_coverage = bool(
        pre_context_points and pre_context_points[-1].subtraction_complete
    )
    post_context_coverage = bool(
        post_context_points and post_context_points[0].subtraction_complete
    )
    known_source_coverage_min = min(
        (point.known_source_coverage for point in in_session),
        default=0.0,
    )
    known_source_coverage_time_weighted = _nilm_trace_weighted_coverage(
        in_session,
        allowable_gap_seconds,
        covered_duration_seconds,
    )
    required_trace_start = on_edge.timestamp - NILM_RESIDUAL_TRACE_PRE_CONTEXT
    point_cap_truncated = bool(
        trace_metadata is not None
        and trace_metadata.point_cap_truncated
        and (
            trace_metadata.oldest_point_at is None
            or trace_metadata.oldest_point_at > required_trace_start
        )
    )
    relevant_points = (*raw_baseline_points, *in_session)
    provenance_points = tuple(
        point
        for point in (*pre_context_points, *in_session, *post_context_points)
        if on_edge.timestamp - NILM_RESIDUAL_TRACE_PRE_CONTEXT
        <= point.timestamp
        <= off_edge.timestamp + NILM_RESIDUAL_TRACE_POST_CONTEXT
    )
    blocking_subtraction = (
        not baseline_subtraction_complete
        or any(
            not point.subtraction_complete
            or point.stale_known_circuit_ids
            or point.unavailable_known_circuit_ids
            or point.missing_known_circuit_ids
            for point in relevant_points
        )
    )
    baseline_power_w = (
        float(median(point.residual_power_w for point in baseline_points))
        if baseline_points
        else None
    )
    plateau_values = (
        [
            point.residual_power_w - baseline_power_w
            for point in in_session
            if on_edge.timestamp < point.timestamp < off_edge.timestamp
            and point.subtraction_complete
        ]
        if baseline_power_w is not None
        else []
    )
    plateau_power_w = (
        float(median(plateau_values))
        if len(plateau_values) >= 2 and power_coverage >= 0.5
        else None
    )
    partial_energy_kwh = _nilm_trace_partial_energy_kwh(
        in_session,
        baseline_power_w,
        allowable_gap_seconds,
    )
    intermediate_threshold = max(25.0, 0.20 * abs(on_edge.delta_w))
    intermediate_transition_count = sum(
        abs(right - left) >= intermediate_threshold
        for left, right in zip(plateau_values, plateau_values[1:], strict=False)
    )
    measured = (
        partial_energy_kwh is not None
        and plateau_power_w is not None
        and plateau_power_w > 0.0
        and power_coverage >= DEFAULT_THRESHOLDS.complete_energy_coverage
        and longest_gap_seconds <= allowable_gap_seconds
        and pre_context_coverage
        and post_context_coverage
        and known_source_coverage_min >= 1.0
        and known_source_coverage_time_weighted >= 1.0
        and not point_cap_truncated
        and not blocking_subtraction
    )
    energy_source = (
        "residual_trace_measured"
        if measured
        else "residual_trace_partial"
        if partial_energy_kwh is not None
        else "unavailable"
    )
    energy_estimate_confidence = (
        _nilm_unit(power_coverage * known_source_coverage_time_weighted)
        if measured
        else _nilm_unit(
            0.5 * power_coverage * known_source_coverage_time_weighted
        )
        if partial_energy_kwh is not None
        else None
    )
    return _NilmSessionTraceEvidence(
        plateau_power_w=(
            round(plateau_power_w, 3)
            if plateau_power_w is not None and plateau_power_w > 0.0
            else None
        ),
        measured_energy_kwh=(
            round(partial_energy_kwh, 6) if measured else None
        ),
        partial_energy_kwh=(
            round(partial_energy_kwh, 6) if partial_energy_kwh is not None else None
        ),
        power_coverage=power_coverage,
        covered_duration_seconds=covered_duration_seconds,
        longest_gap_seconds=longest_gap_seconds,
        pre_context_coverage=pre_context_coverage,
        post_context_coverage=post_context_coverage,
        known_source_coverage_min=known_source_coverage_min,
        known_source_coverage_time_weighted=known_source_coverage_time_weighted,
        point_cap_truncated=point_cap_truncated,
        trace_started_at=(
            provenance_points[0].timestamp if provenance_points else None
        ),
        trace_ended_at=(
            provenance_points[-1].timestamp if provenance_points else None
        ),
        intermediate_transition_count=intermediate_transition_count,
        energy_source=energy_source,
        energy_estimate_confidence=energy_estimate_confidence,
        stale_subtraction_prevented_count=_nilm_trace_diagnostic_count(
            None,
            "stale_subtraction_prevented_count",
            sum(
                "stale_subtraction_prevented" in point.quality_flags
                for point in relevant_points
            ),
        ),
        partial_residual_point_count=_nilm_trace_diagnostic_count(
            None,
            "partial_residual_point_count",
            sum(not point.subtraction_complete for point in relevant_points),
        ),
        negative_residual_point_count=_nilm_trace_diagnostic_count(
            None,
            "negative_residual_point_count",
            sum(point.residual_power_w < 0.0 for point in relevant_points),
        ),
        trace_point_cap_truncation_count=(
            _nilm_trace_diagnostic_count(
                trace_metadata,
                "trace_point_cap_truncation_count",
                1,
            )
            if point_cap_truncated
            else 0
        ),
        matching_eligible=measured,
    )


def _nilm_trace_weighted_coverage(
    points: tuple[NilmResidualPowerPoint, ...],
    allowable_gap_seconds: float,
    covered_duration_seconds: float,
) -> float:
    """Return bounded duration-weighted known-source coverage for a session."""
    if covered_duration_seconds <= 0.0:
        return 0.0
    weighted_coverage = 0.0
    for left, right in zip(points, points[1:], strict=False):
        gap_seconds = (right.timestamp - left.timestamp).total_seconds()
        if gap_seconds <= 0.0:
            continue
        weight = min(gap_seconds, allowable_gap_seconds)
        weighted_coverage += (
            (left.known_source_coverage + right.known_source_coverage)
            / 2.0
            * weight
        )
    return _nilm_unit(weighted_coverage / covered_duration_seconds)


def _nilm_trace_allowable_gap_seconds(gaps: Iterable[float]) -> float:
    """Derive a conservative gap allowance without letting an outage set it."""
    positive_gaps = sorted(gap for gap in gaps if gap > 0.0)
    if not positive_gaps:
        return 30.0
    # The lower half is a robust nominal cadence: an isolated long outage is
    # excluded before it can inflate the allowance used to assess itself.
    lower_half = positive_gaps[: max(1, (len(positive_gaps) + 1) // 2)]
    return max(30.0, 4.0 * float(median(lower_half)))


def _nilm_trace_partial_energy_kwh(
    points: tuple[NilmResidualPowerPoint, ...],
    baseline_power_w: float | None,
    allowable_gap_seconds: float,
) -> float | None:
    """Integrate only contiguous, complete residual evidence without clipping sign."""
    if baseline_power_w is None:
        return None
    energy_watt_seconds = 0.0
    segment_count = 0
    for left, right in zip(points, points[1:], strict=False):
        gap_seconds = (right.timestamp - left.timestamp).total_seconds()
        if (
            gap_seconds <= 0.0
            or gap_seconds > allowable_gap_seconds
            or not left.subtraction_complete
            or not right.subtraction_complete
        ):
            continue
        energy_watt_seconds += (
            ((left.residual_power_w - baseline_power_w)
            + (right.residual_power_w - baseline_power_w))
            / 2.0
            * gap_seconds
        )
        segment_count += 1
    return energy_watt_seconds / 3_600_000.0 if segment_count else None


def _nilm_trace_diagnostic_count(
    metadata: NilmResidualTraceMetadata | None,
    field: str,
    fallback: int,
) -> int:
    """Keep persisted trace diagnostics finite regardless of caller input."""
    value = getattr(metadata, field, fallback) if metadata is not None else fallback
    return min(max(int(value), 0), 1_000_000)


def _nilm_pair_topology_compatible(on_edge: NilmEdge, off_edge: NilmEdge) -> bool:
    if not _split_phase_types_compatible(on_edge, off_edge):
        return False
    on_leg = on_edge.dominant_leg
    off_leg = off_edge.dominant_leg
    return (
        on_leg in {"unknown", "mixed"}
        or off_leg in {"unknown", "mixed"}
        or on_leg == off_leg
    )


def _nilm_magnitude_score(
    value: float,
    reference: float,
    *,
    tolerance_ratio: float,
    floor: float,
) -> float | None:
    tolerance = max(abs(float(reference)) * tolerance_ratio, floor)
    distance = abs(abs(float(value)) - abs(float(reference)))
    if distance > tolerance:
        return None
    return _clamp(1.0 - (distance / tolerance))


def _nilm_optional_magnitude_score(
    value: float | None,
    reference: float | None,
    *,
    tolerance_ratio: float,
    floor: float,
) -> float | None:
    if value is None or reference is None:
        return None
    if abs(float(value)) < floor and abs(float(reference)) < floor:
        return None
    return _nilm_magnitude_score(
        value,
        reference,
        tolerance_ratio=tolerance_ratio,
        floor=floor,
    )


def _with_nilm_session_overlap(
    session: NilmSession,
    sessions: list[NilmSession],
) -> NilmSession:
    latest_seen = max(candidate.end or candidate.start for candidate in sessions)
    overlap_count = sum(
        1
        for other in sessions
        if other is not session
        and _nilm_sessions_compete(session, other)
        and _nilm_sessions_overlap(session, other, latest_seen=latest_seen)
    )
    if overlap_count == 0:
        return session
    return replace(
        session,
        overlap_count=overlap_count,
        confidence=round(_clamp(session.confidence * (0.9**overlap_count)), 3),
    )


def _nilm_sessions_compete(left: NilmSession, right: NilmSession) -> bool:
    if left.assignment_id and right.assignment_id:
        return left.assignment_id == right.assignment_id
    return left.signature_fingerprint == right.signature_fingerprint


def _nilm_sessions_overlap(
    left: NilmSession,
    right: NilmSession,
    *,
    latest_seen: datetime,
) -> bool:
    left_end = left.end or latest_seen
    right_end = right.end or latest_seen
    return left.start < right_end and right.start < left_end


def _nilm_known_load_penalty(known_load_confidence: float | None) -> float:
    confidence = _nilm_known_load_confidence(True, known_load_confidence)
    if confidence is None:
        return 0.85
    return _clamp(1.0 - (0.3 * confidence))


def _nilm_known_load_confidence(
    known_load_masked: bool,
    known_load_confidence: float | None,
) -> float | None:
    if not known_load_masked or known_load_confidence is None:
        return None
    return round(_clamp(known_load_confidence), 3)


def _nilm_edge_id(edge: NilmEdge) -> str:
    fields = (
        edge.direction,
        edge.timestamp.isoformat(),
        f"w={edge.delta_w:.3f}",
        f"var={_optional_number_text(edge.delta_var)}",
        str(edge.split_phase_type or "unknown"),
        str(edge.dominant_leg or "none"),
    )
    if edge.origin != "aggregate":
        fields += (
            f"origin={edge.origin}",
            f"parent={edge.parent_edge_id or 'none'}",
            "explained=" + ",".join(edge.explained_known_circuit_ids),
        )
    if edge.transition_kind != "step":
        fields += (f"kind={edge.transition_kind}",)
    return "|".join(fields)


def _optional_number_text(value: float | None) -> str:
    return "unknown" if value is None else f"{value:.3f}"


NILM_SESSION_ID_MAX_CHARS = 256
NILM_SESSION_ID_MAX_UTF8_BYTES = 256
_NILM_SESSION_ID_INPUT_MAX_CHARS = 4_096
_NILM_SESSION_ID_INPUT_MAX_UTF8_BYTES = 4_096
_NILM_SESSION_ID_VERSION = "nilm-session:v1"


def _nilm_session_identity_text(value: Any) -> str | None:
    """Normalize one bounded ID part without coercing persisted values."""

    if (
        not isinstance(value, str)
        or len(value) > _NILM_SESSION_ID_INPUT_MAX_CHARS
    ):
        return None
    if not (normalized := value.strip()):
        return None
    if len(normalized) > _NILM_SESSION_ID_INPUT_MAX_CHARS:
        return None
    try:
        encoded = normalized.encode("utf-8")
    except UnicodeError:
        return None
    if len(encoded) > _NILM_SESSION_ID_INPUT_MAX_UTF8_BYTES:
        return None
    return normalized


def _nilm_session_identity_frame(value: str) -> bytes:
    """Frame one already-bounded UTF-8 field without delimiter ambiguity."""

    encoded = value.encode("utf-8")
    return len(encoded).to_bytes(2, "big") + encoded


def _nilm_session_identity_id(
    mains_circuit_id: Any,
    signature_fingerprint: Any,
    on_edge_id: Any,
    off_edge_id: Any,
) -> str | None:
    """Return one framed, bounded NILM session ID or no identity on bad input.

    The normal path emits a readable, length-framed v1 ID. The fixed-size v1
    SHA-256 form protects the Home Assistant source-update path when otherwise
    valid inputs would exceed either output cap.
    """

    mains = _nilm_session_identity_text(mains_circuit_id)
    fingerprint = _nilm_session_identity_text(signature_fingerprint)
    on_edge = _nilm_session_identity_text(on_edge_id)
    if mains is None or fingerprint is None or on_edge is None:
        return None
    if off_edge_id is None:
        off_edge = None
    else:
        off_edge = _nilm_session_identity_text(off_edge_id)
        if off_edge is None:
            return None

    readable_fields = (
        f"{len(mains.encode('utf-8'))}:{mains}",
        f"{len(fingerprint.encode('utf-8'))}:{fingerprint}",
        f"{len(on_edge.encode('utf-8'))}:{on_edge}",
        (
            "open"
            if off_edge is None
            else f"closed:{len(off_edge.encode('utf-8'))}:{off_edge}"
        ),
    )
    readable = f"{_NILM_SESSION_ID_VERSION}:" + "|".join(readable_fields)
    framed = b"nilm-session-id:v1\x00" + b"".join(
        (
            _nilm_session_identity_frame(mains),
            _nilm_session_identity_frame(fingerprint),
            _nilm_session_identity_frame(on_edge),
            (
                b"\x00"
                if off_edge is None
                else b"\x01" + _nilm_session_identity_frame(off_edge)
            ),
        )
    )
    if (
        len(readable) <= NILM_SESSION_ID_MAX_CHARS
        and len(readable.encode("utf-8")) <= NILM_SESSION_ID_MAX_UTF8_BYTES
    ):
        return readable
    return f"{_NILM_SESSION_ID_VERSION}:sha256:{sha256(framed).hexdigest()}"


def _nilm_session_id(
    mains_circuit_id: str,
    signature_fingerprint: str,
    on_edge_id: str,
    off_edge_id: str | None,
) -> str:
    """Compatibility wrapper for trusted new-session construction."""

    session_id = _nilm_session_identity_id(
        mains_circuit_id,
        signature_fingerprint,
        on_edge_id,
        off_edge_id,
    )
    if session_id is None:
        raise ValueError("NILM session identity inputs must be strict strings")
    return session_id


def _clamp(value: float) -> float:
    return min(max(float(value), 0.0), 1.0)
